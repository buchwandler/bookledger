from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol
from uuid import UUID, uuid4

from platformdirs import user_cache_dir

from bookledger.backends.calibre.cli import CalibreCLI, CustomColumn
from bookledger.config import Profile
from bookledger.errors import BookledgerError, ConfigError
from bookledger.models import EditionDTO, RepresentationDTO
from bookledger.storage.db import Database


class CalibreAdapter(Protocol):
    def custom_columns(self, library_path: Path) -> dict[str, CustomColumn]: ...

    def add_custom_column(self, library_path: Path, label: str, name: str, datatype: str) -> None: ...

    def set_custom(self, library_path: Path, record_id: str, label: str, value: str) -> None: ...

    def list_records(self, library_path: Path, stable_id_column: str | None = "bl_id") -> list[dict[str, Any]]: ...

    def export_format(
        self,
        library_path: Path,
        record_id: str,
        file_format: str,
        output_dir: Path,
    ) -> Path: ...


class CatalogService:
    def __init__(
        self,
        database: Database,
        profile: Profile,
        calibre: CalibreAdapter | None = None,
    ) -> None:
        self.database = database
        self.profile = profile
        self.calibre = calibre or CalibreCLI(profile.calibredb)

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
    def _strings(value: Any) -> list[str]:
        if value is None or value == "":
            return []
        if isinstance(value, str):
            return [value]
        if isinstance(value, list):
            return [str(item) for item in value if item not in (None, "")]
        return [str(value)]

    @staticmethod
    def _sha256(path: Path) -> tuple[str, int]:
        digest = hashlib.sha256()
        size = 0
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                size += len(block)
                digest.update(block)
        return digest.hexdigest(), size

    def _representation_observations(
        self, record: dict[str, Any], library_root: Path, warnings: list[str]
    ) -> dict[str, tuple[str, str | None, int | None, str, bool]]:
        raw_formats = record.get("formats", [])
        if isinstance(raw_formats, str):
            raw_formats = [raw_formats]
        if not isinstance(raw_formats, list):
            warnings.append(f"Calibre record {record.get('id')} has invalid format data.")
            return {}
        observations: dict[str, tuple[str, str | None, int | None, str, bool]] = {}
        for raw_path in raw_formats:
            path = Path(str(raw_path)).expanduser()
            file_format = path.suffix.lstrip(".").upper()
            if file_format not in {"EPUB", "PDF", "MOBI", "CBZ"}:
                warnings.append(f"Unsupported Calibre representation for record {record.get('id')}.")
                continue
            resolved = path.resolve()
            if not resolved.is_relative_to(library_root):
                warnings.append(f"Calibre record {record.get('id')} has a format path outside its library.")
                continue
            if not resolved.is_file():
                observations[file_format] = (file_format, None, None, str(resolved), False)
                warnings.append(f"Missing {file_format} file for Calibre record {record.get('id')}.")
                continue
            try:
                digest, size = self._sha256(resolved)
            except OSError as error:
                observations[file_format] = (file_format, None, None, str(resolved), False)
                warnings.append(f"Could not fingerprint {file_format} for Calibre record {record.get('id')}: {error}")
                continue
            if file_format in observations:
                warnings.append(f"Multiple {file_format} paths reported for Calibre record {record.get('id')}.")
            observations[file_format] = (file_format, digest, size, str(resolved), True)
        return observations

    def scan(self) -> dict[str, Any]:
        self._require_database()
        library_root = self.profile.library_path.resolve()
        if not (library_root / "metadata.db").is_file():
            raise BookledgerError(
                "calibre_library_missing",
                f"No Calibre metadata.db at {library_root}; scan will not initialize a library.",
            )
        records = self.calibre.list_records(library_root, self.profile.stable_id_column)
        warnings: list[str] = []
        stable_ids: list[UUID | None] = []
        for record in records:
            raw_id = record.get(f"*{self.profile.stable_id_column}")
            try:
                stable_ids.append(UUID(str(raw_id)) if raw_id else None)
            except (ValueError, TypeError, AttributeError):
                stable_ids.append(None)
                warnings.append(f"Calibre record {record.get('id')} has an invalid Bookledger UUID column value.")
        stable_counts = Counter(str(item) for item in stable_ids if item is not None)
        observed_record_ids: set[str] = set()
        representation_count = 0
        now = datetime.now(UTC).isoformat()

        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                library_id = self._library_id(connection)
                existing_rows = connection.execute(
                    "SELECT id, calibre_record_id, title, authors_json, languages_json, publisher, "
                    "identifiers_json, series, series_index, tags_json, revision, status "
                    "FROM editions WHERE library_id = ? AND calibre_record_id IS NOT NULL",
                    (library_id,),
                ).fetchall()
                existing_by_record = {str(row["calibre_record_id"]): row for row in existing_rows}
                for record, stable_id in zip(records, stable_ids, strict=True):
                    if "id" not in record:
                        raise BookledgerError("calibre_invalid_json", "Calibre record is missing its numeric id.")
                    calibre_id = str(record["id"])
                    observed_record_ids.add(calibre_id)
                    existing = existing_by_record.get(calibre_id)
                    duplicate_stable_id = stable_id is not None and stable_counts[str(stable_id)] > 1
                    if duplicate_stable_id:
                        warnings.append(f"Duplicate Bookledger UUID {stable_id} in Calibre; enrollment needs review.")
                    if existing is not None:
                        edition_id = str(existing["id"])
                        if stable_id is not None and not duplicate_stable_id and str(stable_id) != edition_id:
                            warnings.append(
                                f"Calibre record {calibre_id} UUID differs from its cached edition ID; retained local identity."
                            )
                    elif stable_id is not None and not duplicate_stable_id:
                        edition_id = str(stable_id)
                    else:
                        edition_id = str(uuid4())
                    if existing is None and stable_id is not None and not duplicate_stable_id:
                        owner = connection.execute(
                            "SELECT calibre_record_id FROM editions WHERE id=?", (edition_id,)
                        ).fetchone()
                        if owner is not None:
                            warnings.append(f"Bookledger UUID {edition_id} is already bound to another edition.")
                            edition_id = str(uuid4())

                    title = str(record.get("title") or "")
                    authors = self._strings(record.get("authors"))
                    languages = self._strings(record.get("languages"))
                    publisher = str(record["publisher"]) if record.get("publisher") else None
                    identifiers_raw = record.get("identifiers")
                    identifiers = (
                        {str(key): str(value) for key, value in identifiers_raw.items()}
                        if isinstance(identifiers_raw, dict)
                        else {}
                    )
                    series = str(record["series"]) if record.get("series") else None
                    series_index = float(record["series_index"]) if record.get("series_index") is not None else None
                    tags = self._strings(record.get("tags"))
                    serialized = {
                        "authors_json": json.dumps(authors, ensure_ascii=False),
                        "languages_json": json.dumps(languages, ensure_ascii=False),
                        "identifiers_json": json.dumps(identifiers, ensure_ascii=False, sort_keys=True),
                        "tags_json": json.dumps(tags, ensure_ascii=False),
                    }
                    if existing is None:
                        revision = 0
                        connection.execute(
                            "INSERT INTO editions(id, library_id, calibre_record_id, title, authors_json, "
                            "languages_json, publisher, identifiers_json, series, series_index, tags_json, "
                            "revision, status, observed_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?)",
                            (
                                edition_id,
                                library_id,
                                calibre_id,
                                title,
                                serialized["authors_json"],
                                serialized["languages_json"],
                                publisher,
                                serialized["identifiers_json"],
                                series,
                                series_index,
                                serialized["tags_json"],
                                revision,
                                now,
                            ),
                        )
                    else:
                        fields_changed = any(
                            existing[key] != value
                            for key, value in (
                                ("title", title),
                                ("authors_json", serialized["authors_json"]),
                                ("languages_json", serialized["languages_json"]),
                                ("publisher", publisher),
                                ("identifiers_json", serialized["identifiers_json"]),
                                ("series", series),
                                ("series_index", series_index),
                                ("tags_json", serialized["tags_json"]),
                            )
                        )
                        revision = int(existing["revision"]) + int(fields_changed or existing["status"] != "active")
                        connection.execute(
                            "UPDATE editions SET title=?, authors_json=?, languages_json=?, publisher=?, "
                            "identifiers_json=?, series=?, series_index=?, tags_json=?, revision=?, status='active', "
                            "observed_at=?, deleted_at=NULL WHERE id=?",
                            (
                                title,
                                serialized["authors_json"],
                                serialized["languages_json"],
                                publisher,
                                serialized["identifiers_json"],
                                series,
                                series_index,
                                serialized["tags_json"],
                                revision,
                                now,
                                edition_id,
                            ),
                        )

                    observations = self._representation_observations(record, library_root, warnings)
                    current_formats = set(observations)
                    old_representations = connection.execute(
                        "SELECT id, format, sha256, available FROM representations WHERE edition_id = ?",
                        (edition_id,),
                    ).fetchall()
                    for old in old_representations:
                        if old["available"] and old["format"] not in current_formats:
                            connection.execute("UPDATE representations SET available=0 WHERE id=?", (old["id"],))
                    for file_format, digest, size, locator, available in observations.values():
                        latest = connection.execute(
                            "SELECT id, sha256 FROM representations WHERE edition_id=? AND format=? "
                            "ORDER BY observed_at DESC, id DESC LIMIT 1",
                            (edition_id, file_format),
                        ).fetchone()
                        if latest is not None and latest["sha256"] == digest:
                            connection.execute(
                                "UPDATE representations SET locator=?, size=?, available=?, observed_at=? WHERE id=?",
                                (locator, size, int(available), now, latest["id"]),
                            )
                        else:
                            connection.execute(
                                "UPDATE representations SET available=0 WHERE edition_id=? AND format=? AND available=1",
                                (edition_id, file_format),
                            )
                            connection.execute(
                                "INSERT INTO representations(id, edition_id, format, sha256, size, locator, observed_at, available) "
                                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                                (str(uuid4()), edition_id, file_format, digest, size, locator, now, int(available)),
                            )
                        representation_count += 1

                for old in existing_rows:
                    old_id = str(old["calibre_record_id"])
                    if old_id not in observed_record_ids and old["status"] != "missing":
                        connection.execute(
                            "UPDATE editions SET status='missing', deleted_at=?, revision=revision+1, observed_at=? WHERE id=?",
                            (now, now, old["id"]),
                        )
                        connection.execute("UPDATE representations SET available=0 WHERE edition_id=?", (old["id"],))
                connection.execute("UPDATE libraries SET last_scan_at=? WHERE id=?", (now, library_id))
                connection.commit()
            except BaseException:
                connection.rollback()
                raise

        return {
            "library_id": str(self.profile.id),
            "records_seen": len(records),
            "representations_seen": representation_count,
            "missing_records": len(existing_by_record.keys() - observed_record_ids),
            "warnings": warnings,
        }

    def _edition_dict(self, connection: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
        representations = connection.execute(
            "SELECT id, edition_id, format, sha256, size, available, observed_at "
            "FROM representations WHERE edition_id=? ORDER BY format, observed_at, id",
            (row["id"],),
        ).fetchall()
        representation_dtos = tuple(
            RepresentationDTO(
                id=UUID(rep["id"]),
                edition_id=UUID(rep["edition_id"]),
                format=rep["format"],
                sha256=rep["sha256"],
                size=rep["size"],
                available=bool(rep["available"]),
                observed_at=datetime.fromisoformat(rep["observed_at"]),
            )
            for rep in representations
        )
        dto = EditionDTO(
            id=UUID(row["id"]),
            library_id=UUID(row["library_id"]),
            calibre_record_id=row["calibre_record_id"],
            title=row["title"],
            authors=tuple(json.loads(row["authors_json"])),
            languages=tuple(json.loads(row["languages_json"])),
            publisher=row["publisher"],
            identifiers=json.loads(row["identifiers_json"]),
            series=row["series"],
            series_index=row["series_index"],
            tags=tuple(json.loads(row["tags_json"])),
            kind=row["kind"],
            representations=representation_dtos,
            revision=row["revision"],
            status=row["status"],
        )
        result = dto.model_dump(mode="json")
        result["acquisitions"] = self._acquisitions(connection, str(row["id"]))
        result["review_items"] = [
            dict(item)
            for item in connection.execute(
                "SELECT id, kind, evidence_json, proposed_change_json, expected_revision, status, decided_at "
                "FROM review_items WHERE edition_id=? ORDER BY id",
                (row["id"],),
            ).fetchall()
        ]
        return result

    @staticmethod
    def _acquisitions(connection: sqlite3.Connection, edition_id: str) -> list[dict[str, Any]]:
        rows = connection.execute(
            "SELECT a.id, s.canonical_slug AS source, s.display_name AS source_name, c.name AS collection, "
            "a.ownership_kind, a.acquired_at, a.expires_at, a.external_reference, a.original_filename, a.notes "
            "FROM acquisitions a JOIN sources s ON s.id=a.source_id "
            "LEFT JOIN collections c ON c.id=a.collection_id WHERE a.edition_id=? ORDER BY a.acquired_at, a.id",
            (edition_id,),
        ).fetchall()
        return [dict(row) for row in rows]

    def _edition_row(self, connection: sqlite3.Connection, identifier: str) -> sqlite3.Row:
        if len(identifier) < 8 or any(character not in "0123456789abcdef-" for character in identifier.casefold()):
            raise ConfigError("Edition ID must be a UUID or an unambiguous prefix of at least 8 characters.")
        rows = connection.execute(
            "SELECT e.* FROM editions e JOIN libraries l ON l.id=e.library_id "
            "WHERE l.profile_name=? AND lower(e.id) LIKE ? ORDER BY e.id LIMIT 2",
            (self.profile.name, f"{identifier.casefold()}%"),
        ).fetchall()
        if not rows:
            raise BookledgerError("not_found", f"No edition matches {identifier!r}.", 5)
        if len(rows) > 1:
            raise BookledgerError("ambiguous_id", f"Edition prefix {identifier!r} is ambiguous.", 3)
        return rows[0]

    def show(self, identifier: str) -> dict[str, Any]:
        self._require_database()
        with self.database.connect() as connection:
            row = self._edition_row(connection, identifier)
            return self._edition_dict(connection, row)

    def search(
        self,
        query: str | None = None,
        language: str | None = None,
        file_format: str | None = None,
        kind: str | None = None,
        source: str | None = None,
        collection: str | None = None,
        ownership: str | None = None,
        tag: str | None = None,
        status: str | None = None,
        artifact_available: bool | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        self._require_database()
        if not 1 <= limit <= 1000 or offset < 0:
            raise ConfigError("Search limit must be 1..1000 and offset must be non-negative.")
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT e.* FROM editions e JOIN libraries l ON l.id=e.library_id "
                "WHERE l.profile_name=? ORDER BY lower(e.title), e.id",
                (self.profile.name,),
            ).fetchall()
            matched: list[dict[str, Any]] = []
            for row in rows:
                item = self._edition_dict(connection, row)
                if status and status.casefold() != str(item["status"]).casefold():
                    reading_statuses = {
                        state[0]
                        for state in connection.execute(
                            "SELECT DISTINCT rs.status FROM reading_states rs "
                            "JOIN representations r ON r.id=rs.representation_id WHERE r.edition_id=?",
                            (row["id"],),
                        )
                    }
                    if status.casefold() not in {value.casefold() for value in reading_statuses}:
                        continue
                if query:
                    haystack = " ".join([item["title"], *item["authors"]]).casefold()
                    if query.casefold() not in haystack:
                        continue
                if language and language.casefold() not in {value.casefold() for value in item["languages"]}:
                    continue
                if file_format and not any(
                    rep["format"].casefold() == file_format.casefold() and rep["available"]
                    for rep in item["representations"]
                ):
                    continue
                if kind and (item["kind"] or "").casefold() != kind.casefold():
                    continue
                if tag and tag.casefold() not in {value.casefold() for value in item["tags"]}:
                    continue
                acquisitions = item["acquisitions"]
                if source and not any(
                    source.casefold() in {str(acq["source"]).casefold(), str(acq["source_name"]).casefold()}
                    for acq in acquisitions
                ):
                    continue
                if collection and not any(
                    (acq["collection"] or "").casefold() == collection.casefold() for acq in acquisitions
                ):
                    continue
                if ownership and not any(
                    acq["ownership_kind"].casefold() == ownership.casefold() for acq in acquisitions
                ):
                    continue
                available_artifact = connection.execute(
                    "SELECT 1 FROM artifacts WHERE edition_id=? AND status='available' LIMIT 1", (row["id"],)
                ).fetchone() is not None
                if artifact_available is not None and available_artifact != artifact_available:
                    continue
                item["artifact_available"] = available_artifact
                matched.append(item)
        total = len(matched)
        return {"total": total, "limit": limit, "offset": offset, "items": matched[offset : offset + limit]}

    def resolve(
        self,
        identifier: str,
        file_format: str,
        output_dir: Path | None = None,
        allow_fallback: bool = False,
    ) -> dict[str, Any]:
        self._require_database()
        requested = file_format.casefold()
        if requested not in {"epub", "pdf", "mobi", "cbz"}:
            raise ConfigError(f"Unsupported resolve format {file_format!r}.")
        with self.database.connect() as connection:
            row = self._edition_row(connection, identifier)
            if row["status"] != "active" or not row["calibre_record_id"]:
                raise BookledgerError("not_found", "Edition is not available in the configured Calibre library.", 5)
            self._check_access(connection, str(row["id"]))
            reps = connection.execute(
                "SELECT * FROM representations WHERE edition_id=? AND available=1 ORDER BY observed_at DESC, id DESC",
                (row["id"],),
            ).fetchall()
            representation = next((rep for rep in reps if rep["format"].casefold() == requested), None)
            selected_format = requested
            if representation is None and allow_fallback:
                for candidate in self.profile.preferred_formats:
                    representation = next((rep for rep in reps if rep["format"].casefold() == candidate.casefold()), None)
                    if representation is not None:
                        selected_format = candidate.casefold()
                        break
            if representation is None:
                raise BookledgerError("format_unavailable", f"Edition has no available {requested.upper()} format.", 5)
            source = Path(representation["locator"]).resolve()
            root = self.profile.library_path.resolve()
            if not source.is_relative_to(root) or not source.is_file():
                raise BookledgerError("representation_unavailable", "Recorded Calibre format path is missing or unsafe.", 5)
            expected_hash = representation["sha256"]
            current_hash, _ = self._sha256(source)
            if not expected_hash or current_hash != expected_hash:
                raise BookledgerError(
                    "representation_changed",
                    "Calibre format bytes changed since the last scan. Run bookledger scan before resolving.",
                    3,
                )
            calibre_id = str(row["calibre_record_id"])
            edition_id = str(row["id"])

        destination = (output_dir or Path(user_cache_dir("bookledger")) / "resolved").expanduser().resolve()
        destination.mkdir(parents=True, exist_ok=True, mode=0o700)
        with tempfile.TemporaryDirectory(prefix="bookledger-export-") as temporary:
            exported = self.calibre.export_format(
                self.profile.library_path,
                calibre_id,
                selected_format,
                Path(temporary),
            )
            exported_hash, exported_size = self._sha256(exported)
            if exported_hash != expected_hash:
                raise BookledgerError(
                    "export_hash_mismatch",
                    "Calibre export did not match the scanned representation hash; refusing to return it.",
                    4,
                )
            target = destination / f"{edition_id}.{selected_format}"
            if target.exists():
                if self._sha256(target)[0] == expected_hash:
                    return {
                        "edition_id": edition_id,
                        "representation_id": str(representation["id"]),
                        "format": selected_format,
                        "sha256": expected_hash,
                        "path": str(target),
                        "cached": True,
                    }
                raise BookledgerError("output_conflict", f"Resolve output already exists with different bytes: {target}", 3)
            fd, temporary_target = tempfile.mkstemp(prefix=f".{edition_id}.", dir=destination)
            os.close(fd)
            try:
                shutil.copyfile(exported, temporary_target)
                if os.name != "nt":
                    os.chmod(temporary_target, 0o600)
                os.replace(temporary_target, target)
            except BaseException:
                try:
                    os.unlink(temporary_target)
                except FileNotFoundError:
                    pass
                raise
        if self._sha256(target)[0] != expected_hash:
            raise BookledgerError("export_hash_mismatch", "Resolved export failed final hash verification.", 4)
        return {
            "edition_id": edition_id,
            "representation_id": str(representation["id"]),
            "format": selected_format,
            "sha256": expected_hash,
            "size": exported_size,
            "path": str(target),
            "cached": False,
        }

    @staticmethod
    def _check_access(connection: sqlite3.Connection, edition_id: str) -> None:
        acquisitions = connection.execute(
            "SELECT ownership_kind, expires_at FROM acquisitions WHERE edition_id=?", (edition_id,)
        ).fetchall()
        if not acquisitions:
            return
        borrowed = [row for row in acquisitions if row["ownership_kind"].casefold() in {"borrowed", "loan", "loaned"}]
        if len(borrowed) != len(acquisitions):
            return
        now = datetime.now(UTC)
        active = False
        for row in borrowed:
            if not row["expires_at"]:
                active = True
                continue
            try:
                expires = datetime.fromisoformat(row["expires_at"])
            except ValueError:
                active = True
                continue
            if expires.tzinfo is None:
                expires = expires.replace(tzinfo=UTC)
            if expires > now:
                active = True
        if not active:
            raise BookledgerError("access_expired", "All recorded borrowed access periods have expired.", 5)
