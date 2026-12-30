from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import unicodedata
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol
from uuid import UUID, uuid4

from bookledger.backends.calibre.cli import CalibreCLI
from bookledger.catalog.enrollment import LibraryMutationLock
from bookledger.catalog.service import CalibreAdapter, CatalogService
from bookledger.config import Profile, normalize_classification_kind
from bookledger.errors import BookledgerError, ConfigError, NotFoundError, ReviewRequiredError
from bookledger.imports import FileEvidence, FileScanner
from bookledger.storage.db import Database

_LANGUAGE_ALIASES = {
    "en": "eng",
    "english": "eng",
    "de": "deu",
    "ger": "deu",
    "german": "deu",
    "fr": "fra",
    "fre": "fra",
    "french": "fra",
    "es": "spa",
    "spanish": "spa",
    "it": "ita",
    "italian": "ita",
    "pt": "por",
    "portuguese": "por",
    "ja": "jpn",
    "japanese": "jpn",
    "zh": "zho",
    "chinese": "zho",
    "ru": "rus",
    "russian": "rus",
    "nl": "nld",
    "dutch": "nld",
}


class ImportCalibreAdapter(CalibreAdapter, Protocol):
    def read_metadata(self, path: Path) -> dict[str, Any]: ...

    def add_book(self, library_path: Path, path: Path, metadata: dict[str, Any]) -> str: ...

    def add_format(self, library_path: Path, record_id: str, path: Path) -> None: ...


def _normalize(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def _strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, list):
        return [item.strip() for item in value if isinstance(item, str) and item.strip()]
    return []



def _author_values(value: Any) -> list[str]:
    return [part.strip() for author in _strings(value) for part in author.split(" & ") if part.strip()]

def _languages(values: list[str]) -> tuple[str, ...]:
    normalized: set[str] = set()
    for value in values:
        language = _normalize(value).replace("_", "-").split("-", 1)[0]
        normalized.add(_LANGUAGE_ALIASES.get(language, language))
    return tuple(sorted(normalized))


def _identifiers(value: Any) -> dict[str, str]:
    if not isinstance(value, dict):
        return {}
    result: dict[str, str] = {}
    for key, raw in value.items():
        if isinstance(key, str) and isinstance(raw, str) and raw.strip():
            normalized_key = _normalize(key)
            identifier = re.sub(r"[\s-]", "", raw).casefold() if normalized_key == "isbn" else _normalize(raw)
            result[normalized_key] = identifier
    return result


def _json_list(value: str) -> list[str]:
    decoded = json.loads(value)
    return [str(item) for item in decoded] if isinstance(decoded, list) else []


def _json_dict(value: str) -> dict[str, Any]:
    decoded = json.loads(value)
    return decoded if isinstance(decoded, dict) else {}


class ImportPlanService:
    def __init__(
        self,
        database: Database,
        profile: Profile,
        scanner: FileScanner | None = None,
        calibre: ImportCalibreAdapter | None = None,
    ) -> None:
        self.database = database
        self.profile = profile
        self.calibre = calibre or CalibreCLI(profile.calibredb)
        self.scanner = scanner or FileScanner(self.calibre)

    def _require_database(self) -> None:
        health = self.database.health()
        if not health["exists"]:
            raise ConfigError("Local database is not initialized. Run bookledger init first.")
        if health["integrity"] != "ok" or not health["schema_current"]:
            raise BookledgerError("database_unhealthy", "Local catalog database failed integrity or schema checks.")

    def _library_id(self, connection: sqlite3.Connection) -> str:
        profile_id = str(self.profile.id)
        row = connection.execute(
            "SELECT id FROM libraries WHERE profile_name = ?", (self.profile.name,)
        ).fetchone()
        if row is not None and row["id"] != profile_id:
            raise ConfigError(
                f"Profile {self.profile.name!r} has a different stored library UUID; explicit rebind is required."
            )
        connection.execute(
            "INSERT INTO libraries(id, profile_name, backend, location) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(profile_name) DO UPDATE SET location=excluded.location",
            (profile_id, self.profile.name, self.profile.backend, str(self.profile.library_path)),
        )
        return profile_id

    @staticmethod
    def _validate_options(
        source: str | None,
        collection: str | None,
        ownership_kind: str | None,
    ) -> tuple[str | None, str | None, str | None]:
        source_slug = source.strip().casefold() if source is not None else None
        if source is not None and not source_slug:
            raise ConfigError("--source cannot be empty.")
        if source_slug and not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,99}", source_slug):
            raise ConfigError("--source must be a stable slug using letters, numbers, '.', '_' or '-'.")
        collection_name = collection.strip() if collection else None
        if collection_name == "":
            raise ConfigError("--collection cannot be empty.")
        if collection_name and not source_slug:
            raise ConfigError("--collection requires --source.")
        ownership = ownership_kind.strip().casefold() if ownership_kind else None
        if ownership == "":
            raise ConfigError("--ownership cannot be empty.")
        if ownership and not source_slug:
            raise ConfigError("--ownership requires --source.")
        if source_slug and ownership is None:
            raise ConfigError("--source requires --ownership; use 'unknown' if it is not known.")
        return source_slug, collection_name, ownership

    @staticmethod
    def _group_metadata(file: FileEvidence) -> tuple[dict[str, Any], tuple[Any, ...], bool]:
        raw = file.metadata
        title_values = _strings(raw.get("title"))
        title_is_filename = not title_values
        title = title_values[0] if title_values else Path(file.relative_path).stem
        authors = sorted({_normalize(value) for value in _strings(raw.get("authors"))})
        languages = _languages(_strings(raw.get("languages")))
        series = _normalize(str(raw.get("series", ""))) if raw.get("series") else ""
        index = raw.get("series_index")
        metadata = {
            "title": title,
            "authors": _strings(raw.get("authors")),
            "languages": _strings(raw.get("languages")),
            "publisher": raw.get("publisher"),
            "identifiers": raw.get("identifiers", {}),
            "series": raw.get("series"),
            "series_index": index,
        }
        key = (_normalize(title), tuple(authors), languages, series, index)
        return metadata, key, title_is_filename

    @staticmethod
    def _load_editions(connection: sqlite3.Connection, library_id: str) -> dict[str, dict[str, Any]]:
        rows = connection.execute(
            "SELECT e.id, e.title, e.authors_json, e.languages_json, e.identifiers_json, e.series, "
            "e.series_index, e.revision, r.format, r.sha256, r.available "
            "FROM editions e LEFT JOIN representations r ON r.edition_id = e.id "
            "WHERE e.library_id = ? AND e.status = 'active'",
            (library_id,),
        ).fetchall()
        editions: dict[str, dict[str, Any]] = {}
        for row in rows:
            edition_id = str(row["id"])
            edition = editions.setdefault(
                edition_id,
                {
                    "id": edition_id,
                    "title": str(row["title"] or ""),
                    "authors": _json_list(row["authors_json"]),
                    "languages": _json_list(row["languages_json"]),
                    "identifiers": _json_dict(row["identifiers_json"]),
                    "series": row["series"],
                    "series_index": row["series_index"],
                    "revision": int(row["revision"]),
                    "representations": [],
                },
            )
            if row["format"] is not None:
                edition["representations"].append(
                    {
                        "format": str(row["format"]).upper(),
                        "sha256": row["sha256"],
                        "available": bool(row["available"]),
                    }
                )
        return editions

    @staticmethod
    def _candidate_editions(metadata: dict[str, Any], editions: dict[str, dict[str, Any]]) -> list[str]:
        title = _normalize(str(metadata.get("title", "")))
        if not title:
            return []
        authors = {_normalize(value) for value in _strings(metadata.get("authors"))}
        languages = set(_languages(_strings(metadata.get("languages"))))
        identifiers = _identifiers(metadata.get("identifiers"))
        candidates: list[str] = []
        for edition_id, edition in editions.items():
            existing_languages = set(_languages(edition["languages"]))
            if languages and existing_languages and languages.isdisjoint(existing_languages):
                continue
            existing_identifiers = _identifiers(edition["identifiers"])
            identifier_match = any(
                key in existing_identifiers and existing_identifiers[key] == value
                for key, value in identifiers.items()
            )
            title_match = title == _normalize(edition["title"])
            existing_authors = {_normalize(value) for value in edition["authors"]}
            author_compatible = not authors or not existing_authors or authors == existing_authors
            if identifier_match or (title_match and author_compatible):
                candidates.append(edition_id)
        return sorted(candidates)

    @staticmethod
    @staticmethod
    def _available_exact_matches(
        file: FileEvidence | dict[str, Any], editions: dict[str, dict[str, Any]]
    ) -> list[str]:
        file_format = (file.format or "").upper() if isinstance(file, FileEvidence) else str(file.get("format") or "").upper()
        file_hash = file.sha256 if isinstance(file, FileEvidence) else file.get("sha256")
        return sorted(
            edition_id
            for edition_id, edition in editions.items()
            if any(
                representation["available"]
                and representation["format"] == file_format
                and representation["sha256"] == file_hash
                for representation in edition["representations"]
            )
        )

    @staticmethod
    def _has_format_conflict(
        file: FileEvidence, candidate_ids: list[str], editions: dict[str, dict[str, Any]]
    ) -> bool:
        return any(
            representation["available"]
            and representation["format"] == (file.format or "").upper()
            and representation["sha256"] != file.sha256
            for edition_id in candidate_ids
            for representation in editions[edition_id]["representations"]
        )

    def _make_items(
        self,
        evidence: list[FileEvidence],
        editions: dict[str, dict[str, Any]],
        has_acquisition: bool,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        items = [
            {
                "ordinal": ordinal,
                **file.as_dict(),
                "scanner_action": file.action,
                "target_edition_id": None,
                "expected_revision": None,
                "candidate_edition_ids": [],
                "candidate_group": None,
                "candidate_revisions": {},
                "duplicate_of": None,
                "reason": file.error,
            }
            for ordinal, file in enumerate(evidence)
        ]
        candidate_files = [file for file in evidence if file.action == "candidate"]
        groups: dict[str, list[FileEvidence]] = defaultdict(list)
        metadata_by_key: dict[str, dict[str, Any]] = {}
        filename_title_by_key: dict[str, bool] = {}
        for file in candidate_files:
            metadata, key, title_is_filename = self._group_metadata(file)
            encoded_key = json.dumps(key, ensure_ascii=False, separators=(",", ":"))
            groups[encoded_key].append(file)
            metadata_by_key[encoded_key] = metadata
            filename_title_by_key[encoded_key] = filename_title_by_key.get(encoded_key, False) or title_is_filename

        by_path = {item["path"]: item for item in items}
        planned_groups: list[dict[str, Any]] = []
        for group_number, encoded_key in enumerate(sorted(groups), start=1):
            group_files = sorted(groups[encoded_key], key=lambda file: (file.relative_path.casefold(), file.relative_path))
            metadata = metadata_by_key[encoded_key]
            group_id = f"candidate-{group_number:04d}"
            proposed_edition_id = str(uuid4())
            candidate_ids = self._candidate_editions(metadata, editions)
            candidate_revisions = {candidate_id: editions[candidate_id]["revision"] for candidate_id in candidate_ids}
            identifiers = [_identifiers(file.metadata.get("identifiers")) for file in group_files]
            conflicts = {
                key
                for identifier_set in identifiers
                for key in identifier_set
                if len({item[key] for item in identifiers if key in item}) > 1
            }
            unique_representation_keys = {
                ((file.format or "").upper(), file.sha256 or "") for file in group_files
            }
            item_keys: dict[tuple[str, str], FileEvidence] = {}
            for file in group_files:
                key = ((file.format or "").upper(), file.sha256 or "")
                item = by_path[file.path]
                if key in item_keys:
                    item["action"] = "skip_exact_repeat"
                    item["duplicate_of"] = item_keys[key].path
                    item["reason"] = "byte-identical representation already appears in this plan"
                    item["candidate_group"] = group_id
                    continue
                item_keys[key] = file
                item["candidate_edition_ids"] = candidate_ids
                item["candidate_revisions"] = candidate_revisions
                exact_ids = self._available_exact_matches(file, editions)
                if len(exact_ids) == 1:
                    target_id = exact_ids[0]
                    item["action"] = "record_acquisition_only" if has_acquisition else "skip_exact_repeat"
                    item["target_edition_id"] = target_id
                    item["expected_revision"] = editions[target_id]["revision"]
                    item["reason"] = "exact format and SHA-256 representation is already bound to this edition"
                    continue
                if len(exact_ids) > 1:
                    item["action"] = "conflict_review"
                    item["candidate_edition_ids"] = exact_ids
                    item["candidate_revisions"] = {candidate_id: editions[candidate_id]["revision"] for candidate_id in exact_ids}
                    item["reason"] = "identical representation is bound to multiple editions"
                    item["candidate_group"] = group_id
                    continue
                item["candidate_edition_ids"] = candidate_ids
                item["candidate_group"] = group_id if len(group_files) > 1 else None
                if conflicts:
                    item["action"] = "conflict_review"
                    item["reason"] = f"incoming files have conflicting identifier values for: {', '.join(sorted(conflicts))}"
                elif self._has_format_conflict(file, candidate_ids, editions):
                    item["action"] = "conflict_review"
                    item["reason"] = "a metadata candidate already has different bytes in this format"
                elif candidate_ids:
                    item["action"] = "review"
                    item["reason"] = "metadata suggests an existing edition; identity requires explicit review"
                elif len(unique_representation_keys) > 1:
                    item["action"] = "review"
                    item["reason"] = "multiple files have similar bibliographic metadata; format grouping requires explicit review"
                elif filename_title_by_key[encoded_key]:
                    item["action"] = "review"
                    item["reason"] = "filename is the only title evidence"
                else:
                    edition_id = str(uuid4())
                    item["action"] = "add_edition"
                    item["target_edition_id"] = edition_id
                    item["expected_revision"] = 0
                    item["reason"] = "new edition proposal from embedded file metadata"
            planned_groups.append(
                {
                    "id": group_id,
                    "proposed_edition_id": proposed_edition_id,
                    "relative_paths": [file.relative_path for file in group_files],
                    "metadata": metadata,
                    "candidate_edition_ids": candidate_ids,
                    "candidate_revisions": candidate_revisions,
                    "conflicting_identifiers": sorted(conflicts),
                    "requires_review": any(by_path[file.path]["action"] in {"review", "conflict_review"} for file in group_files),
                }
            )
        return items, planned_groups

    def create(
        self,
        path: Path,
        source: str | None = None,
        collection: str | None = None,
        ownership_kind: str | None = None,
        kind: str | None = None,
        external_reference: str | None = None,
    ) -> dict[str, Any]:
        self._require_database()
        if kind is not None:
            kind = normalize_classification_kind(kind, self.profile.classification)
        source_slug, collection_name, ownership = self._validate_options(source, collection, ownership_kind)
        reference = external_reference.strip() if external_reference is not None else None
        if external_reference is not None and not reference:
            raise ConfigError("--reference cannot be empty.")
        evidence = self.scanner.scan(path)
        if not evidence:
            raise ConfigError(f"No files were found at {path}.")
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                library_id = self._library_id(connection)
                editions = self._load_editions(connection, library_id)
                items, groups = self._make_items(evidence, editions, source_slug is not None)
                digest_input = {
                    "profile_id": library_id,
                    "input_path": str(path.expanduser().absolute()),
                    "library_path": str(self.profile.library_path.resolve()),
                    "source_slug": source_slug,
                    "collection_name": collection_name,
                    "ownership_kind": ownership,
                    "kind": kind.strip() if kind else None,
                    "external_reference": reference,
                    "items": items,
                    "groups": groups,
                }
                canonical = json.dumps(digest_input, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
                digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
                plan_id = str(uuid4())
                created_at = datetime.now(UTC).isoformat()
                plan = {
                    "schema_version": 1,
                    "plan_id": plan_id,
                    "library_id": library_id,
                    "profile": self.profile.name,
                    "input_path": str(path.expanduser().absolute()),
                    "library_path": str(self.profile.library_path.resolve()),
                    "source_slug": source_slug,
                    "collection_name": collection_name,
                    "ownership_kind": ownership,
                    "kind": kind.strip() if kind else None,
                    "external_reference": reference,
                    "created_at": created_at,
                    "status": "planned",
                    "digest": digest,
                    "groups": groups,
                    "items": items,
                }
                connection.execute(
                    "INSERT INTO import_plans(id, library_id, schema_version, digest, source_slug, collection_name, ownership_kind, kind, created_at, status, plan_json) "
                    "VALUES (?, ?, 1, ?, ?, ?, ?, ?, ?, 'planned', ?)",
                    (
                        plan_id,
                        library_id,
                        digest,
                        source_slug,
                        collection_name,
                        ownership,
                        plan["kind"],
                        created_at,
                        json.dumps(plan, ensure_ascii=False, separators=(",", ":")),
                    ),
                )
                for item in items:
                    connection.execute(
                        "INSERT INTO import_plan_items(plan_id, ordinal, path, format, sha256, size, action, target_edition_id, expected_revision, evidence_json, reason) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            plan_id,
                            item["ordinal"],
                            item["path"],
                            item["format"],
                            item["sha256"],
                            item["size"],
                            item["action"],
                            item["target_edition_id"],
                            item["expected_revision"],
                            json.dumps(item, ensure_ascii=False, separators=(",", ":")),
                            item["reason"],
                        ),
                    )
                connection.commit()
                return plan
            except BaseException:
                connection.rollback()
                raise

    def show(self, identifier: str) -> dict[str, Any]:
        if not re.fullmatch(r"[0-9a-fA-F-]{1,36}", identifier):
            raise ConfigError("Import plan ID must be a UUID or UUID prefix.")
        identifier = identifier.lower()
        self._require_database()
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT id, plan_json, status FROM import_plans WHERE id LIKE ? ORDER BY created_at DESC",
                (f"{identifier}%",),
            ).fetchall()
        if not rows:
            raise NotFoundError(f"Import plan not found: {identifier}")
        if len(rows) > 1:
            raise ConfigError(f"Import plan identifier is ambiguous: {identifier}")
        plan = json.loads(rows[0]["plan_json"])
        plan["status"] = str(rows[0]["status"])
        return plan


    def _resolve_items(self, plan: dict[str, Any], confirm_groups: list[str] | tuple[str, ...]) -> list[dict[str, Any]]:
        groups = {str(group["id"]): group for group in plan["groups"]}
        confirmed = set(confirm_groups)
        unknown = confirmed - groups.keys()
        if unknown:
            raise ConfigError(f"Unknown import candidate group: {', '.join(sorted(unknown))}.")
        replacements: dict[int, dict[str, Any]] = {}
        for group_id in sorted(confirmed):
            group = groups[group_id]
            if not group["requires_review"]:
                raise ConfigError(f"Import candidate group {group_id} does not require confirmation.")
            if group["candidate_edition_ids"] or group["conflicting_identifiers"]:
                raise ReviewRequiredError(
                    f"Import candidate group {group_id} has existing candidates or conflicting identifiers; it cannot be applied as a new edition."
                )
            members = [
                dict(item)
                for item in plan["items"]
                if item["relative_path"] in group["relative_paths"] and item["action"] not in {"unsupported", "error"}
            ]
            if not members or any(item["action"] not in {"review", "skip_exact_repeat"} for item in members):
                raise ReviewRequiredError(f"Import candidate group {group_id} includes evidence that cannot be confirmed as one new edition.")
            if any(item["target_edition_id"] is not None for item in members):
                raise ReviewRequiredError(f"Import candidate group {group_id} already contains a bound representation.")
            format_hashes: dict[str, set[str]] = defaultdict(set)
            for item in members:
                format_hashes[str(item["format"]).upper()].add(str(item["sha256"]))
            if any(len(hashes) > 1 for hashes in format_hashes.values()):
                raise ReviewRequiredError(f"Import candidate group {group_id} contains conflicting bytes for one format.")
            edition_id = str(group["proposed_edition_id"])
            seen: set[tuple[str, str]] = set()
            added = False
            for item in sorted(members, key=lambda value: int(value["ordinal"])):
                key = (str(item["format"]).upper(), str(item["sha256"]))
                item["target_edition_id"] = edition_id
                item["expected_revision"] = 0
                item["operation_metadata"] = group["metadata"]
                if key in seen:
                    item["action"] = "skip_exact_repeat"
                elif not added:
                    item["action"] = "add_edition"
                    added = True
                    seen.add(key)
                else:
                    item["action"] = "add_format"
                    seen.add(key)
                replacements[int(item["ordinal"])] = item
        resolved: list[dict[str, Any]] = []
        for source_item in plan["items"]:
            item = replacements.get(int(source_item["ordinal"]), dict(source_item))
            action = item["action"]
            if action in {"review", "conflict_review"}:
                raise ReviewRequiredError(
                    f"Import item {item['relative_path']} requires review; no applicable decision was supplied."
                )
            if action == "error":
                raise ReviewRequiredError(f"Import item {item['relative_path']} has an extraction error and cannot be applied.")
            if action not in {
                "add_edition",
                "add_format",
                "record_acquisition_only",
                "skip_exact_repeat",
                "unsupported",
                "skipped_symlink",
            }:
                raise BookledgerError("invalid_import_plan", f"Unknown import action {action!r}.")
            resolved.append(item)
        by_path = {str(item["path"]): item for item in resolved}
        for item in resolved:
            if item["action"] == "skip_exact_repeat" and item["duplicate_of"]:
                duplicate = by_path.get(str(item["duplicate_of"]))
                if duplicate is not None:
                    item["target_edition_id"] = duplicate["target_edition_id"]
        return resolved

    def _source_unchanged(self, item: dict[str, Any]) -> None:
        path = Path(str(item["path"]))
        if path.is_symlink() or not path.is_file():
            raise ReviewRequiredError(f"Import source is no longer a regular file: {path}.")
        digest, size = self.scanner._hash(path, self.scanner.max_input_bytes)
        if digest != item["sha256"] or size != item["size"]:
            raise ReviewRequiredError(f"Import source changed after planning: {path}.")

    @staticmethod
    def _record_by_id(records: list[dict[str, Any]], record_id: str) -> dict[str, Any] | None:
        return next((record for record in records if str(record.get("id")) == record_id), None)

    def _record_formats(self, record: dict[str, Any]) -> set[str]:
        value = record.get("formats", [])
        values = value.split(",") if isinstance(value, str) else value if isinstance(value, list) else []
        formats: set[str] = set()
        for part in values:
            text = str(part).strip()
            if text:
                formats.add(Path(text).suffix.lstrip(".").upper() or text.upper())
        return formats

    def _exported_format_hash(self, record: dict[str, Any], file_format: str) -> tuple[str, int] | None:
        if file_format.upper() not in self._record_formats(record):
            return None
        import tempfile

        with tempfile.TemporaryDirectory(prefix="bookledger-import-check-") as temporary:
            exported = self.calibre.export_format(
                self.profile.library_path.resolve(),
                str(record["id"]),
                file_format,
                Path(temporary),
            )
            return self.scanner._hash(exported, self.scanner.max_input_bytes)

    def _stable_record(self, records: list[dict[str, Any]], edition_id: str) -> dict[str, Any] | None:
        label = self.profile.stable_id_column
        matches = [record for record in records if str(record.get(f"*{label}") or "") == edition_id]
        if len(matches) > 1:
            raise ReviewRequiredError(f"Multiple Calibre records mirror Bookledger edition UUID {edition_id}.")
        return matches[0] if matches else None

    def _refresh_catalog(self) -> list[dict[str, Any]]:
        library_path = self.profile.library_path.resolve()
        if not (library_path / "metadata.db").is_file():
            raise BookledgerError("calibre_library_missing", f"No Calibre metadata.db at {library_path}; refusing to initialize it.")
        columns = self.calibre.custom_columns(library_path)
        column = columns.get(self.profile.stable_id_column)
        if column is None or column.datatype.casefold() != "text" or column.is_multiple:
            raise ReviewRequiredError(
                f"Calibre requires an existing single-value text column #{self.profile.stable_id_column}; run enroll --apply first."
            )
        CatalogService(self.database, self.profile, self.calibre).scan()
        return self.calibre.list_records(library_path, self.profile.stable_id_column)

    def _preflight(self, plan: dict[str, Any], items: list[dict[str, Any]], records: list[dict[str, Any]] | None) -> None:
        if str(plan["library_path"]) != str(self.profile.library_path.resolve()):
            raise ReviewRequiredError("Configured Calibre library path changed after this import plan was created.")
        for item in items:
            if item["action"] in {"add_edition", "add_format", "record_acquisition_only"} or (
                item["action"] == "skip_exact_repeat" and item.get("duplicate_of")
            ):
                self._source_unchanged(item)
        new_targets = {
            str(item["target_edition_id"])
            for item in items
            if item["action"] == "add_edition"
        }
        with self.database.connect() as connection:
            editions = self._load_editions(connection, str(plan["library_id"]))
            for item in items:
                action = item["action"]
                edition_id = item.get("target_edition_id")
                if action == "add_edition":
                    if edition_id in editions:
                        raise ReviewRequiredError(f"Proposed edition UUID {edition_id} is already present in the local catalog.")
                    exact = self._available_exact_matches(item, editions)
                    if exact:
                        raise ReviewRequiredError(
                            f"Import catalog changed after planning; {item['relative_path']} now exists as an exact representation."
                        )
                    candidates = self._candidate_editions(item.get("operation_metadata", item["metadata"]), editions)
                    if candidates:
                        raise ReviewRequiredError(
                            f"Import catalog changed after planning; {item['relative_path']} now has edition candidates."
                        )
                elif action == "record_acquisition_only":
                    edition = editions.get(str(edition_id))
                    if edition is None or int(edition["revision"]) != int(item["expected_revision"]):
                        raise ReviewRequiredError(f"Target edition {edition_id} changed after import planning.")
                    exact = self._available_exact_matches(item, editions)
                    if str(edition_id) not in exact:
                        raise ReviewRequiredError(f"Exact representation for {item['relative_path']} is no longer available.")
                elif action == "add_format" and str(edition_id) not in new_targets:
                    raise ReviewRequiredError("Import plan cannot add a format to an edition that was not explicitly created by this plan.")
        if records is not None:
            for edition_id in new_targets:
                if self._stable_record(records, edition_id) is not None:
                    raise ReviewRequiredError(f"Proposed edition UUID {edition_id} is already bound in Calibre.")

    def _operation_steps(self, plan: dict[str, Any], items: list[dict[str, Any]], confirmed_groups: list[str]) -> list[dict[str, Any]]:
        library_path = str(self.profile.library_path.resolve())
        prefix = f"library:{self.profile.id}/plan:{plan['plan_id']}"
        steps: list[dict[str, Any]] = [
            {
                "target": f"{prefix}/resolution",
                "preconditions": {"library_path": library_path},
                "intended_change": {"action": "resolve_plan", "confirmed_groups": confirmed_groups},
            }
        ]
        for item in items:
            action = item["action"]
            if action not in {"add_edition", "add_format"}:
                continue
            edition_id = str(item["target_edition_id"])
            file_intent = {
                "edition_id": edition_id,
                "file_path": str(item["path"]),
                "file_sha256": str(item["sha256"]),
                "file_size": int(item["size"]),
                "file_format": str(item["format"]).upper(),
                "item_ordinal": int(item["ordinal"]),
                "metadata": item.get("operation_metadata", item["metadata"]),
                "library_path": library_path,
            }
            steps.append(
                {
                    "target": f"{prefix}/item:{item['ordinal']}/{action}",
                    "preconditions": {
                        "library_path": library_path,
                        "edition_id": edition_id,
                        "input_path": str(item["path"]),
                        "input_sha256": str(item["sha256"]),
                    },
                    "intended_change": {"action": action, **file_intent},
                }
            )
            if action == "add_edition":
                steps.append(
                    {
                        "target": f"{prefix}/edition:{edition_id}/stable_id",
                        "preconditions": {"library_path": library_path, "edition_id": edition_id},
                        "intended_change": {
                            "action": "bind_stable_id",
                            "edition_id": edition_id,
                            "label": self.profile.stable_id_column,
                        },
                    }
                )
        return steps

    def apply(self, identifier: str, confirm_groups: list[str] | tuple[str, ...] = ()) -> dict[str, Any]:
        plan = self.show(identifier)
        if plan["status"] == "completed":
            return {"plan_id": plan["plan_id"], "operation_id": None, "status": "already_applied"}
        self._require_database()
        lock_path = self.database.path.with_name(f".bookledger-{self.profile.id}.lock")
        with LibraryMutationLock(lock_path):
            plan = self.show(str(plan["plan_id"]))
            if plan["status"] == "completed":
                return {"plan_id": plan["plan_id"], "operation_id": None, "status": "already_applied"}
            with self.database.connect() as connection:
                existing = connection.execute(
                    "SELECT id, state FROM operations WHERE kind='import' AND plan_digest=? ORDER BY created_at DESC LIMIT 1",
                    (plan["digest"],),
                ).fetchone()
                pending = connection.execute(
                    "SELECT DISTINCT o.id, o.kind FROM operations o JOIN operation_steps s ON s.operation_id=o.id "
                    "WHERE o.state NOT IN ('completed', 'cancelled') AND o.kind IN ('import', 'enroll') "
                    "AND s.target LIKE ? ORDER BY o.created_at LIMIT 1",
                    (f"library:{self.profile.id}/%",),
                ).fetchone()
            if existing is not None and existing["state"] != "completed":
                raise BookledgerError(
                    "recovery_required",
                    f"Import operation {existing['id']} is unfinished; run bookledger operations recover {existing['id']} first.",
                    4,
                )
            if pending is not None:
                raise BookledgerError(
                    "recovery_required",
                    f"Operation {pending['id']} is unfinished; run bookledger operations recover {pending['id']} first.",
                    4,
                )
            if plan["status"] != "planned":
                raise ReviewRequiredError(f"Import plan {plan['plan_id']} has status {plan['status']}; it cannot be applied again.")
            items = self._resolve_items(plan, confirm_groups)
            external_write = any(item["action"] in {"add_edition", "add_format"} for item in items)
            records = self._refresh_catalog() if external_write else None
            self._preflight(plan, items, records)
            if not external_write:
                operation_id = str(uuid4())
                self._finalize_local(operation_id, plan, items, completed_without_steps=True)
                return {"plan_id": plan["plan_id"], "operation_id": operation_id, "applied": 0, "status": "completed"}
            steps = self._operation_steps(plan, items, list(confirm_groups))
            operation_id = str(uuid4())
            now = datetime.now(UTC).isoformat()
            with self.database.connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                try:
                    connection.execute(
                        "INSERT INTO operations(id, kind, plan_digest, state, created_at, updated_at) "
                        "VALUES (?, 'import', ?, 'applying', ?, ?)",
                        (operation_id, plan["digest"], now, now),
                    )
                    for ordinal, step in enumerate(steps):
                        connection.execute(
                            "INSERT INTO operation_steps(operation_id, ordinal, target, preconditions_json, intended_change_json, state) "
                            "VALUES (?, ?, ?, ?, ?, 'pending')",
                            (
                                operation_id,
                                ordinal,
                                step["target"],
                                json.dumps(step["preconditions"], ensure_ascii=False, sort_keys=True),
                                json.dumps(step["intended_change"], ensure_ascii=False, sort_keys=True),
                            ),
                        )
                    cursor = connection.execute("UPDATE import_plans SET status='applying' WHERE id=? AND status='planned'", (plan["plan_id"],))
                    if cursor.rowcount != 1:
                        raise ReviewRequiredError("Import plan status changed while creating the operation journal.")
                    connection.commit()
                except BaseException:
                    connection.rollback()
                    raise
            return self._resume_import_operation(operation_id)

    def _set_operation_state(self, operation_id: str, state: str, error: str | None = None) -> None:
        with self.database.connect() as connection:
            connection.execute(
                "UPDATE operations SET state=?, updated_at=?, error_summary=? WHERE id=?",
                (state, datetime.now(UTC).isoformat(), error[:2000] if error else None, operation_id),
            )
            if state == "needs_review":
                connection.execute("UPDATE import_plans SET status='needs_review' WHERE digest=(SELECT plan_digest FROM operations WHERE id=?)", (operation_id,))
            elif state == "recovery_required":
                connection.execute("UPDATE import_plans SET status='applying' WHERE digest=(SELECT plan_digest FROM operations WHERE id=?)", (operation_id,))

    def _start_operation_step(self, operation_id: str, ordinal: int) -> None:
        with self.database.connect() as connection:
            connection.execute(
                "UPDATE operation_steps SET state='started' WHERE operation_id=? AND ordinal=? AND state='pending'",
                (operation_id, ordinal),
            )
            connection.execute("UPDATE operations SET updated_at=? WHERE id=?", (datetime.now(UTC).isoformat(), operation_id))

    def _complete_operation_step(self, operation_id: str, ordinal: int, observed: dict[str, Any]) -> None:
        with self.database.connect() as connection:
            connection.execute(
                "UPDATE operation_steps SET state='completed', observed_result_json=? WHERE operation_id=? AND ordinal=?",
                (json.dumps(observed, ensure_ascii=False, sort_keys=True), operation_id, ordinal),
            )
            connection.execute("UPDATE operations SET updated_at=? WHERE id=?", (datetime.now(UTC).isoformat(), operation_id))

    def _find_exact_added_record(
        self,
        records: list[dict[str, Any]],
        file_format: str,
        expected_hash: str,
        metadata: dict[str, Any],
    ) -> dict[str, Any] | None:
        title = _normalize(str(metadata.get("title") or ""))
        authors = sorted(_normalize(author) for author in _author_values(metadata.get("authors")))
        matches: list[dict[str, Any]] = []
        for record in records:
            if _normalize(str(record.get("title") or "")) != title:
                continue
            record_authors = sorted(_normalize(author) for author in _author_values(record.get("authors")))
            if record_authors != authors:
                continue
            observed = self._exported_format_hash(record, file_format)
            if observed is not None and observed[0] == expected_hash:
                matches.append(record)
        if len(matches) > 1:
            raise ReviewRequiredError("Several Calibre records match the interrupted import by metadata and representation hash.")
        return matches[0] if matches else None

    def _resume_import_operation(self, operation_id: str) -> dict[str, Any]:
        with self.database.connect() as connection:
            operation = connection.execute(
                "SELECT kind, state, plan_digest FROM operations WHERE id=?", (operation_id,)
            ).fetchone()
            steps = connection.execute(
                "SELECT ordinal, target, preconditions_json, intended_change_json, observed_result_json, state "
                "FROM operation_steps WHERE operation_id=? ORDER BY ordinal",
                (operation_id,),
            ).fetchall()
            plan_row = connection.execute(
                "SELECT plan_json FROM import_plans WHERE digest=?", (operation["plan_digest"],)
            ).fetchone() if operation is not None else None
        if operation is None or operation["kind"] != "import" or plan_row is None or not steps:
            raise NotFoundError(f"Import operation {operation_id!r} was not found.")
        plan = json.loads(plan_row["plan_json"])
        library_path = str(self.profile.library_path.resolve())
        if any(json.loads(step["preconditions_json"]).get("library_path") != library_path for step in steps):
            raise ReviewRequiredError("Configured Calibre library path changed since this import operation was planned.")
        resolution = json.loads(steps[0]["intended_change_json"])
        confirmed_groups = list(resolution.get("confirmed_groups", []))
        items = self._resolve_items(plan, confirmed_groups)
        completed = 0
        try:
            for step in steps:
                ordinal = int(step["ordinal"])
                intended = json.loads(step["intended_change_json"])
                action = intended["action"]
                if step["state"] == "completed":
                    if action != "resolve_plan":
                        completed += 1
                    continue
                if action == "resolve_plan":
                    self._complete_operation_step(operation_id, ordinal, {"confirmed_groups": confirmed_groups})
                    continue
                if action == "add_edition":
                    path = Path(intended["file_path"])
                    if step["state"] == "pending":
                        self._source_unchanged({"path": str(path), "sha256": intended["file_sha256"], "size": intended["file_size"]})
                        self._start_operation_step(operation_id, ordinal)
                    records = self.calibre.list_records(self.profile.library_path.resolve(), self.profile.stable_id_column)
                    bound = self._stable_record(records, intended["edition_id"])
                    observed_hash: str | None = None
                    if bound is not None:
                        exported = self._exported_format_hash(bound, intended["file_format"])
                        observed_hash = exported[0] if exported else None
                        if observed_hash != intended["file_sha256"]:
                            raise ReviewRequiredError(
                                f"Calibre record {bound['id']} already has the planned UUID but not the planned representation bytes."
                            )
                        record = bound
                    else:
                        record = self._find_exact_added_record(
                            records, intended["file_format"], intended["file_sha256"], intended["metadata"]
                        )
                        if record is None:
                            if step["state"] != "pending":
                                raise ReviewRequiredError(
                                    "An interrupted Calibre add has no observable matching record; refusing to repeat the add."
                                )
                            record_id = self.calibre.add_book(
                                self.profile.library_path.resolve(), path, intended["metadata"]
                            )
                            records = self.calibre.list_records(self.profile.library_path.resolve(), self.profile.stable_id_column)
                            record = self._record_by_id(records, record_id)
                            if record is None:
                                raise ReviewRequiredError(f"Calibre did not expose newly added record {record_id} after the add command.")
                        exported = self._exported_format_hash(record, intended["file_format"])
                        if exported is None:
                            raise ReviewRequiredError(f"New Calibre record {record['id']} does not contain {intended['file_format']}.")
                        observed_hash = exported[0]
                    self._complete_operation_step(
                        operation_id,
                        ordinal,
                        {
                            "record_id": str(record["id"]),
                            "format": intended["file_format"],
                            "source_sha256": intended["file_sha256"],
                            "observed_sha256": observed_hash,
                            "transformed": observed_hash != intended["file_sha256"],
                        },
                    )
                elif action == "bind_stable_id":
                    records = self.calibre.list_records(self.profile.library_path.resolve(), intended["label"])
                    record = self._stable_record(records, intended["edition_id"])
                    if record is None:
                        add_step = next(
                            (
                                previous
                                for previous in steps
                                if json.loads(previous["intended_change_json"]).get("action") == "add_edition"
                                and json.loads(previous["intended_change_json"]).get("edition_id") == intended["edition_id"]
                            ),
                            None,
                        )
                        if add_step is None:
                            raise ReviewRequiredError(f"No observed Calibre record is available for edition {intended['edition_id']}.")
                        with self.database.connect() as connection:
                            add_result = connection.execute(
                                "SELECT observed_result_json FROM operation_steps WHERE operation_id=? AND ordinal=?",
                                (operation_id, int(add_step["ordinal"])),
                            ).fetchone()
                        if add_result is None or add_result["observed_result_json"] is None:
                            raise ReviewRequiredError(f"No observed Calibre record is available for edition {intended['edition_id']}.")
                        record_id = str(json.loads(add_result["observed_result_json"])["record_id"])
                        record = self._record_by_id(records, record_id)
                        if record is None:
                            raise ReviewRequiredError(f"Calibre record {record_id} disappeared before stable ID binding.")
                        current = record.get(f"*{intended['label']}")
                        if current not in (None, "") and str(current) != intended["edition_id"]:
                            raise ReviewRequiredError(f"Calibre record {record_id} has a conflicting stable ID.")
                        if current in (None, ""):
                            self._start_operation_step(operation_id, ordinal)
                            self.calibre.set_custom(
                                self.profile.library_path.resolve(), record_id, intended["label"], intended["edition_id"]
                            )
                            records = self.calibre.list_records(self.profile.library_path.resolve(), intended["label"])
                            record = self._record_by_id(records, record_id)
                            if record is None or str(record.get(f"*{intended['label']}") or "") != intended["edition_id"]:
                                raise ReviewRequiredError(f"Calibre record {record_id} did not retain the intended stable ID.")
                    self._complete_operation_step(
                        operation_id, ordinal, {"record_id": str(record["id"]), "edition_id": intended["edition_id"]}
                    )
                elif action == "add_format":
                    path = Path(intended["file_path"])
                    if step["state"] == "pending":
                        self._source_unchanged({"path": str(path), "sha256": intended["file_sha256"], "size": intended["file_size"]})
                    records = self.calibre.list_records(self.profile.library_path.resolve(), self.profile.stable_id_column)
                    record = self._stable_record(records, intended["edition_id"])
                    if record is None:
                        raise ReviewRequiredError(f"No Calibre record is bound to edition {intended['edition_id']}.")
                    exported = self._exported_format_hash(record, intended["file_format"])
                    if exported is not None:
                        if step["state"] == "started" and exported[0] != intended["file_sha256"]:
                            raise ReviewRequiredError(
                                f"Interrupted format add left different {intended['file_format']} bytes; refusing to overwrite or infer identity."
                            )
                        if step["state"] == "pending":
                            raise ReviewRequiredError(
                                f"Calibre already contains different {intended['file_format']} bytes for edition {intended['edition_id']}."
                            )
                        observed_hash = exported[0]
                    else:
                        if step["state"] != "pending":
                            raise ReviewRequiredError(
                                "An interrupted Calibre format add is not observable; refusing to repeat the add."
                            )
                        self._start_operation_step(operation_id, ordinal)
                        self.calibre.add_format(self.profile.library_path.resolve(), str(record["id"]), path)
                        records = self.calibre.list_records(self.profile.library_path.resolve(), self.profile.stable_id_column)
                        record = self._record_by_id(records, str(record["id"]))
                        if record is None:
                            raise ReviewRequiredError(f"Calibre record {record_id} disappeared after adding {intended['file_format']}.")
                        exported = self._exported_format_hash(record, intended["file_format"])
                        if exported is None:
                            raise ReviewRequiredError(f"Calibre did not retain the added {intended['file_format']} format.")
                        observed_hash = exported[0]
                    self._complete_operation_step(
                        operation_id,
                        ordinal,
                        {
                            "record_id": str(record["id"]),
                            "format": intended["file_format"],
                            "source_sha256": intended["file_sha256"],
                            "observed_sha256": observed_hash,
                            "transformed": observed_hash != intended["file_sha256"],
                        },
                    )
                else:
                    raise BookledgerError("invalid_operation", f"Unknown import journal action {action!r}.", 4)
                completed += 1
            CatalogService(self.database, self.profile, self.calibre).scan()
            records = self.calibre.list_records(self.profile.library_path.resolve(), self.profile.stable_id_column)
            for edition_id in {
                str(item["target_edition_id"]) for item in items if item["action"] == "add_edition"
            }:
                if self._stable_record(records, edition_id) is None:
                    raise ReviewRequiredError(f"Calibre no longer mirrors new edition {edition_id} after the final scan.")
            self._finalize_local(operation_id, plan, items, completed_without_steps=False)
        except ReviewRequiredError as error:
            self._set_operation_state(operation_id, "needs_review", error.message)
            raise
        except BookledgerError as error:
            self._set_operation_state(operation_id, "recovery_required", error.message)
            raise BookledgerError(
                "recovery_required", f"Import operation {operation_id} needs reconciliation: {error.message}", 4
            ) from error
        return {"plan_id": plan["plan_id"], "operation_id": operation_id, "applied": completed, "status": "completed"}

    def _finalize_local(
        self,
        operation_id: str,
        plan: dict[str, Any],
        items: list[dict[str, Any]],
        completed_without_steps: bool,
    ) -> None:
        now = datetime.now(UTC).isoformat()
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                for item in items:
                    if item["action"] == "record_acquisition_only":
                        self._source_unchanged(item)
                if plan.get("source_slug"):
                    source = connection.execute(
                        "SELECT id FROM sources WHERE canonical_slug=?", (plan["source_slug"],)
                    ).fetchone()
                    if source is None:
                        source_id = str(uuid4())
                        connection.execute(
                            "INSERT INTO sources(id, canonical_slug, display_name) VALUES (?, ?, ?)",
                            (source_id, plan["source_slug"], plan["source_slug"]),
                        )
                    else:
                        source_id = str(source["id"])
                    collection_id: str | None = None
                    if plan.get("collection_name"):
                        collection = connection.execute(
                            "SELECT id FROM collections WHERE source_id=? AND name=?",
                            (source_id, plan["collection_name"]),
                        ).fetchone()
                        if collection is None:
                            collection_id = str(uuid4())
                            connection.execute(
                                "INSERT INTO collections(id, source_id, name) VALUES (?, ?, ?)",
                                (collection_id, source_id, plan["collection_name"]),
                            )
                        else:
                            collection_id = str(collection["id"])
                    linked: dict[str, list[dict[str, Any]]] = defaultdict(list)
                    new_targets = {
                        str(item["target_edition_id"])
                        for item in items
                        if item["action"] == "add_edition"
                    }
                    for item in items:
                        edition_id = item.get("target_edition_id")
                        if edition_id and item["action"] in {
                            "add_edition", "add_format", "record_acquisition_only", "skip_exact_repeat"
                        }:
                            linked[str(edition_id)].append(item)
                    if plan.get("kind"):
                        for edition_id in new_targets:
                            connection.execute(
                                "UPDATE editions SET kind=?, revision=revision+1 WHERE id=? AND library_id=?",
                                (plan["kind"], edition_id, str(plan["library_id"])),
                            )
                    batch_files = sorted(
                        (str(item["relative_path"]), str(item["sha256"]))
                        for item in plan["items"]
                        if item.get("sha256")
                    )
                    batch_fingerprint = hashlib.sha256(
                        json.dumps(batch_files, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                    ).hexdigest()
                    for edition_id, edition_items in linked.items():
                        acquisition_items = [
                            item
                            for item in edition_items
                            if item["action"] != "skip_exact_repeat" or item.get("duplicate_of")
                        ]
                        if not acquisition_items:
                            continue
                        if plan.get("external_reference"):
                            event_material = "\0".join(
                                [
                                    str(plan["library_id"]),
                                    str(plan["source_slug"]),
                                    "reference",
                                    str(plan["external_reference"]),
                                    edition_id,
                                ]
                            )
                        else:
                            event_material = "\0".join(
                                [
                                    str(plan["library_id"]),
                                    str(plan["source_slug"]),
                                    str(plan.get("collection_name") or ""),
                                    str(plan["ownership_kind"]),
                                    batch_fingerprint,
                                    edition_id,
                                ]
                            )
                        event_key = hashlib.sha256(event_material.encode("utf-8")).hexdigest()
                        existing = connection.execute(
                            "SELECT id, edition_id, source_id, collection_id, ownership_kind FROM acquisitions WHERE event_key=?",
                            (event_key,),
                        ).fetchone()
                        if existing is None:
                            acquisition_id = str(uuid4())
                            connection.execute(
                                "INSERT INTO acquisitions(id, edition_id, source_id, collection_id, ownership_kind, external_reference, original_filename, event_key) "
                                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                                (
                                    acquisition_id,
                                    edition_id,
                                    source_id,
                                    collection_id,
                                    plan["ownership_kind"],
                                    plan.get("external_reference"),
                                    Path(str(sorted(acquisition_items, key=lambda value: str(value["relative_path"]))[0]["path"])).name,
                                    event_key,
                                ),
                            )
                        else:
                            if (
                                str(existing["edition_id"]) != edition_id
                                or str(existing["source_id"]) != source_id
                                or (str(existing["collection_id"]) if existing["collection_id"] else None) != collection_id
                                or str(existing["ownership_kind"]) != str(plan["ownership_kind"])
                            ):
                                raise ReviewRequiredError("A stable acquisition event key is already bound to conflicting provenance.")
                            acquisition_id = str(existing["id"])
                        for item in acquisition_items:
                            if item["action"] == "record_acquisition_only":
                                representation = connection.execute(
                                    "SELECT id FROM representations WHERE edition_id=? AND format=? AND sha256=? AND available=1 "
                                    "ORDER BY observed_at DESC LIMIT 1",
                                    (edition_id, str(item["format"]).upper(), item["sha256"]),
                                ).fetchone()
                            else:
                                representation = connection.execute(
                                    "SELECT id FROM representations WHERE edition_id=? AND format=? AND available=1 "
                                    "ORDER BY observed_at DESC LIMIT 1",
                                    (edition_id, str(item["format"]).upper()),
                                ).fetchone()
                            if representation is None:
                                raise ReviewRequiredError(
                                    f"No available {item['format']} representation is recorded for edition {edition_id}."
                                )
                            connection.execute(
                                "INSERT OR IGNORE INTO acquisition_representations(acquisition_id, representation_id) VALUES (?, ?)",
                                (acquisition_id, representation["id"]),
                            )
                if completed_without_steps:
                    connection.execute(
                        "INSERT INTO operations(id, kind, plan_digest, state, created_at, updated_at) "
                        "VALUES (?, 'import', ?, 'completed', ?, ?)",
                        (operation_id, plan["digest"], now, now),
                    )
                else:
                    connection.execute(
                        "UPDATE operations SET state='completed', updated_at=?, error_summary=NULL WHERE id=?",
                        (now, operation_id),
                    )
                connection.execute("UPDATE import_plans SET status='completed' WHERE id=?", (plan["plan_id"],))
                connection.commit()
            except BaseException:
                connection.rollback()
                raise

    def recover(self, operation_id: str) -> dict[str, Any]:
        self._require_database()
        try:
            normalized_id = str(UUID(operation_id))
        except ValueError as error:
            raise ConfigError(f"Invalid operation UUID: {operation_id!r}.") from error
        lock_path = self.database.path.with_name(f".bookledger-{self.profile.id}.lock")
        with LibraryMutationLock(lock_path):
            with self.database.connect() as connection:
                row = connection.execute(
                    "SELECT kind, state FROM operations WHERE id=?", (normalized_id,)
                ).fetchone()
                steps = connection.execute(
                    "SELECT target FROM operation_steps WHERE operation_id=?", (normalized_id,)
                ).fetchall()
            if row is None or row["kind"] != "import" or not any(
                str(step["target"]).startswith(f"library:{self.profile.id}/") for step in steps
            ):
                raise NotFoundError(f"Import operation {normalized_id!r} was not found for this profile.")
            if row["state"] == "completed":
                return {"operation_id": normalized_id, "applied": 0, "status": "already_completed"}
            return self._resume_import_operation(normalized_id)
