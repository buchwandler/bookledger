from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Literal
from urllib.parse import unquote, urlparse
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from bookledger.backends.calibre.cli import CalibreCLI
from bookledger.config import Profile, normalize_classification_kind
from bookledger.errors import BookledgerError, ConfigError
from bookledger.storage.db import Database


class ExternalProposal(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    edition_id: UUID
    kind: str = Field(min_length=1, max_length=128)
    reason: str = Field(min_length=1, max_length=2000)
    expected_revision: int | None = Field(default=None, ge=0)
    source: Literal["verified_metadata", "embedded_metadata", "filename_hint", "external_suggestion"] = "external_suggestion"


class ProposalDocument(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1]
    proposals: list[ExternalProposal] = Field(max_length=1000)


class CurationService:
    def __init__(self, database: Database, profile: Profile) -> None:
        self.database = database
        self.profile = profile
        self.calibre = CalibreCLI(profile.calibredb)

    def _require_database(self) -> None:
        health = self.database.health()
        if not health["exists"]:
            raise ConfigError("Local database is not initialized. Run bookledger init first.")
        if health["integrity"] != "ok" or not health["schema_current"]:
            raise BookledgerError("database_unhealthy", "Local catalog database failed integrity or schema checks.")

    def _library_id(self, connection: sqlite3.Connection) -> str:
        row = connection.execute(
            "SELECT id FROM libraries WHERE profile_name=?", (self.profile.name,)
        ).fetchone()
        if row is None:
            raise ConfigError(f"Profile {self.profile.name!r} has no local catalog binding.")
        return str(row["id"])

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

    def _normalize_kind(self, value: str) -> str:
        return normalize_classification_kind(value, self.profile.classification)

    def _normalize_language(self, value: str) -> str | None:
        normalized = " ".join(value.casefold().split())
        aliases = {key.casefold(): target.casefold() for key, target in self.profile.classification.language_aliases.items()}
        normalized = aliases.get(normalized, normalized)
        builtins = {
            "en": "eng",
            "english": "eng",
            "de": "deu",
            "ger": "deu",
            "german": "deu",
        }
        normalized = builtins.get(normalized, normalized)
        configured = {item.casefold(): item for item in self.profile.classification.languages}
        return configured.get(normalized)

    @staticmethod
    def _normalized_text(value: str) -> str:
        return " ".join(re.findall(r"[^\W_]+", value.casefold(), flags=re.UNICODE))

    def _text_kind(self, text: str) -> str | None:
        normalized = f" {self._normalized_text(text)} "
        candidates = [*self.profile.classification.kinds, *self.profile.classification.kind_aliases]
        for candidate in sorted(candidates, key=lambda item: (-len(item), item.casefold())):
            phrase = f" {self._normalized_text(candidate)} "
            if phrase.strip() and phrase in normalized:
                return self._normalize_kind(candidate)
        return None

    def _external_proposals(self, path: Path) -> list[ExternalProposal]:
        try:
            with path.open("rb") as stream:
                content = stream.read((1024 * 1024) + 1)
        except OSError as error:
            raise ConfigError(f"Cannot read classification proposal file {path}: {error}") from error
        if len(content) > 1024 * 1024:
            raise ConfigError("Classification proposal file exceeds the 1 MiB limit.")
        try:
            document = ProposalDocument.model_validate_json(content)
        except ValidationError as error:
            raise ConfigError(f"Invalid classification proposal document: {error}") from error
        return document.proposals

    def classify(self, identifier: str | None = None, proposals_path: Path | None = None) -> dict[str, Any]:
        self._require_database()
        external = [
            (proposal, self._normalize_kind(proposal.kind))
            for proposal in self._external_proposals(proposals_path)
        ] if proposals_path is not None else []
        created: list[dict[str, Any]] = []
        skipped: list[dict[str, str]] = []
        ranks = {"verified_metadata": 4, "embedded_metadata": 3, "filename_hint": 2, "external_suggestion": 1}
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            library_id = self._library_id(connection)
            if identifier is not None:
                rows = [self._edition_row(connection, identifier)]
            else:
                rows = connection.execute(
                    "SELECT * FROM editions WHERE library_id=? AND status='active' ORDER BY id", (library_id,)
                ).fetchall()
            by_id = {str(row["id"]): row for row in rows}
            if identifier is None:
                for proposal, _ in external:
                    if str(proposal.edition_id) not in by_id:
                        raise ConfigError(f"External proposal references edition {proposal.edition_id} outside this profile.")
            candidates: dict[str, list[tuple[int, str, dict[str, Any]]]] = defaultdict(list)
            for row in rows:
                edition_id = str(row["id"])
                if row["kind"]:
                    skipped.append({"edition_id": edition_id, "reason": "existing explicit classification has precedence"})
                    continue
                for tag in json.loads(row["tags_json"]):
                    for hint in (tag, *str(tag).split(".")):
                        try:
                            kind = self._normalize_kind(hint)
                        except ConfigError:
                            continue
                        candidates[edition_id].append(
                            (
                                ranks["embedded_metadata"],
                                kind,
                                {"source": "embedded_metadata", "tag": tag, "matched_hint": hint},
                            )
                        )
                        break
                acquisitions = connection.execute(
                    "SELECT original_filename FROM acquisitions WHERE edition_id=? AND original_filename IS NOT NULL",
                    (edition_id,),
                ).fetchall()
                for acquisition in acquisitions:
                    kind = self._text_kind(str(acquisition["original_filename"]))
                    if kind:
                        candidates[edition_id].append(
                            (
                                ranks["filename_hint"],
                                kind,
                                {"source": "filename_hint", "filename": acquisition["original_filename"]},
                            )
                        )
            for proposal, kind in external:
                edition_id = str(proposal.edition_id)
                row = by_id.get(edition_id)
                if row is None:
                    if identifier is not None and edition_id != str(rows[0]["id"]):
                        raise ConfigError("External proposal references a different edition than the selected ID.")
                    continue
                if proposal.expected_revision is not None and proposal.expected_revision != row["revision"]:
                    raise BookledgerError("stale_proposal", f"Proposal for edition {edition_id} has a stale revision.", 3)
                if row["kind"]:
                    continue
                candidates[edition_id].append(
                    (
                        ranks[proposal.source],
                        kind,
                        {
                            "source": proposal.source,
                            "source_claimed": True,
                            "reason": proposal.reason,
                            "input_value": proposal.kind,
                        },
                    )
                )
            for edition_id, choices in sorted(candidates.items()):
                highest = max(choice[0] for choice in choices)
                selected = sorted({(kind, json.dumps(evidence, sort_keys=True)) for rank, kind, evidence in choices if rank == highest})
                row = by_id[edition_id]
                for kind, evidence_json in selected:
                    proposed = json.dumps({"field": "kind", "value": kind}, sort_keys=True)
                    existing = connection.execute(
                        "SELECT id FROM review_items WHERE edition_id=? AND kind='classification' AND status='pending' "
                        "AND expected_revision=? AND proposed_change_json=?",
                        (edition_id, row["revision"], proposed),
                    ).fetchone()
                    if existing is not None:
                        continue
                    review_id = str(uuid4())
                    connection.execute(
                        "INSERT INTO review_items(id, edition_id, kind, evidence_json, proposed_change_json, expected_revision) "
                        "VALUES (?, ?, 'classification', ?, ?, ?)",
                        (review_id, edition_id, evidence_json, proposed, row["revision"]),
                    )
                    created.append({"review_id": review_id, "edition_id": edition_id, "kind": kind})
            connection.commit()
            return {"created": created, "created_count": len(created), "skipped": skipped}

    @staticmethod
    def _review_dict(row: sqlite3.Row) -> dict[str, Any]:
        result = dict(row)
        for field in ("evidence_json", "proposed_change_json"):
            result[field.removesuffix("_json")] = json.loads(result.pop(field))
        return result

    def review_list(self, status: str = "pending", limit: int = 100, offset: int = 0) -> dict[str, Any]:
        self._require_database()
        if status not in {"pending", "accepted", "rejected", "all"}:
            raise ConfigError("Review status must be pending, accepted, rejected, or all.")
        if not 1 <= limit <= 1000 or offset < 0:
            raise ConfigError("Review limit must be 1..1000 and offset must be non-negative.")
        with self.database.connect() as connection:
            self._library_id(connection)
            where = "l.profile_name=?" + ("" if status == "all" else " AND r.status=?")
            values: tuple[Any, ...] = (self.profile.name,) if status == "all" else (self.profile.name, status)
            rows = connection.execute(
                "SELECT r.id, r.edition_id, r.kind, r.evidence_json, r.proposed_change_json, r.expected_revision, "
                "r.status, r.decided_at FROM review_items r LEFT JOIN editions e ON e.id=r.edition_id "
                "JOIN libraries l ON l.id=e.library_id WHERE " + where + " ORDER BY r.id LIMIT ? OFFSET ?",
                (*values, limit, offset),
            ).fetchall()
            total = connection.execute(
                "SELECT COUNT(*) FROM review_items r LEFT JOIN editions e ON e.id=r.edition_id "
                "JOIN libraries l ON l.id=e.library_id WHERE " + where,
                values,
            ).fetchone()[0]
        return {"total": total, "limit": limit, "offset": offset, "items": [self._review_dict(row) for row in rows]}

    def review_show(self, identifier: str) -> dict[str, Any]:
        self._require_database()
        with self.database.connect() as connection:
            self._library_id(connection)
            rows = connection.execute(
                "SELECT r.id, r.edition_id, r.kind, r.evidence_json, r.proposed_change_json, r.expected_revision, "
                "r.status, r.decided_at FROM review_items r JOIN editions e ON e.id=r.edition_id "
                "JOIN libraries l ON l.id=e.library_id WHERE l.profile_name=? AND lower(r.id) LIKE ? ORDER BY r.id LIMIT 2",
                (self.profile.name, f"{identifier.casefold()}%"),
            ).fetchall()
            if not rows:
                raise BookledgerError("not_found", f"No review item matches {identifier!r}.", 5)
            if len(rows) > 1:
                raise BookledgerError("ambiguous_id", f"Review ID prefix {identifier!r} is ambiguous.", 3)
            return self._review_dict(rows[0])

    def decide_review(self, identifier: str, decision: Literal["accept", "reject"]) -> dict[str, Any]:
        self._require_database()
        now = datetime.now(UTC).isoformat()
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                self._library_id(connection)
                rows = connection.execute(
                    "SELECT r.*, e.revision, e.kind AS current_kind FROM review_items r "
                    "JOIN editions e ON e.id=r.edition_id JOIN libraries l ON l.id=e.library_id "
                    "WHERE l.profile_name=? AND lower(r.id) LIKE ? ORDER BY r.id LIMIT 2",
                    (self.profile.name, f"{identifier.casefold()}%"),
                ).fetchall()
                if not rows:
                    raise BookledgerError("not_found", f"No review item matches {identifier!r}.", 5)
                if len(rows) > 1:
                    raise BookledgerError("ambiguous_id", f"Review ID prefix {identifier!r} is ambiguous.", 3)
                row = rows[0]
                if row["status"] != "pending":
                    raise BookledgerError("review_decided", "Review item is no longer pending.", 3)
                if decision == "accept":
                    if int(row["revision"]) != int(row["expected_revision"]):
                        raise BookledgerError("stale_review", "Review suggestion is stale; classify the edition again.", 3)
                    proposal = json.loads(row["proposed_change_json"])
                    if proposal.get("field") != "kind":
                        raise BookledgerError("invalid_review", "Review item contains an unsupported field proposal.")
                    kind = self._normalize_kind(str(proposal.get("value", "")))
                    if row["current_kind"] not in (None, kind):
                        raise BookledgerError("stale_review", "Edition already has a different classification.", 3)
                    if row["current_kind"] is None:
                        connection.execute(
                            "UPDATE editions SET kind=?, revision=revision+1 WHERE id=? AND revision=?",
                            (kind, row["edition_id"], row["expected_revision"]),
                        )
                connection.execute(
                    "UPDATE review_items SET status=?, decided_at=? WHERE id=? AND status='pending'",
                    ("accepted" if decision == "accept" else "rejected", now, row["id"]),
                )
                connection.commit()
            except BaseException:
                connection.rollback()
                raise
        return {"review_id": row["id"], "decision": decision, "edition_id": row["edition_id"]}

    def duplicates(self, limit: int = 1000) -> dict[str, Any]:
        self._require_database()
        if not 1 <= limit <= 5000:
            raise ConfigError("Duplicate report limit must be 1..5000.")
        with self.database.connect() as connection:
            library_id = self._library_id(connection)
            exact_rows = connection.execute(
                "SELECT e1.id AS edition_a, e2.id AS edition_b, r1.id AS representation_a, "
                "r2.id AS representation_b, r1.format AS format_a, r2.format AS format_b, r1.sha256, "
                "r1.locator AS path_a, r2.locator AS path_b FROM representations r1 "
                "JOIN representations r2 ON r1.sha256=r2.sha256 AND r1.id<r2.id "
                "JOIN editions e1 ON e1.id=r1.edition_id JOIN editions e2 ON e2.id=r2.edition_id "
                "WHERE e1.library_id=? AND e2.library_id=? AND r1.available=1 AND r2.available=1 "
                "AND r1.sha256 IS NOT NULL ORDER BY r1.sha256, e1.id, e2.id LIMIT ?",
                (library_id, library_id, limit),
            ).fetchall()
            edition_rows = connection.execute(
                "SELECT id, title, authors_json, languages_json, identifiers_json FROM editions "
                "WHERE library_id=? AND status='active' ORDER BY id LIMIT 10000",
                (library_id,),
            ).fetchall()
            format_rows = connection.execute(
                "SELECT edition_id, format, sha256 FROM representations WHERE available=1 AND edition_id IN "
                "(SELECT id FROM editions WHERE library_id=? AND status='active')",
                (library_id,),
            ).fetchall()
        formats: dict[str, dict[str, set[str | None]]] = defaultdict(lambda: defaultdict(set))
        for row in format_rows:
            formats[str(row["edition_id"])][str(row["format"]).casefold()].add(row["sha256"])
        editions = {str(row["id"]): dict(row) for row in edition_rows}
        pair_keys: set[tuple[str, str]] = set()
        comparison_limit = 250_000
        comparisons = 0
        identifier_groups: dict[tuple[str, str], list[str]] = defaultdict(list)
        title_groups: dict[str, list[str]] = defaultdict(list)
        author_groups: dict[str, list[str]] = defaultdict(list)
        for edition_id, row in editions.items():
            for key, value in json.loads(row["identifiers_json"]).items():
                if value:
                    identifier_groups[(str(key).casefold(), str(value).casefold())].append(edition_id)
            title = self._normalized_text(row["title"])
            if title:
                title_groups[title[:3]].append(edition_id)
            for author in json.loads(row["authors_json"]):
                normalized_author = self._normalized_text(author)
                if normalized_author:
                    author_groups[normalized_author].append(edition_id)
        for group in (*identifier_groups.values(), *title_groups.values(), *author_groups.values()):
            for index, first_id in enumerate(group):
                for second_id in group[index + 1 :]:
                    comparisons += 1
                    if comparisons > comparison_limit:
                        break
                    pair_keys.add((first_id, second_id) if first_id < second_id else (second_id, first_id))
                if comparisons > comparison_limit:
                    break
            if comparisons > comparison_limit:
                break
        candidates: list[dict[str, Any]] = []
        for id_a, id_b in sorted(pair_keys):
            first, second = editions[id_a], editions[id_b]
            title_a = self._normalized_text(first["title"])
            title_b = self._normalized_text(second["title"])
            identifiers_a = {str(key).casefold(): str(value) for key, value in json.loads(first["identifiers_json"]).items()}
            identifiers_b = {str(key).casefold(): str(value) for key, value in json.loads(second["identifiers_json"]).items()}
            shared_identifiers = sorted(
                key for key, value in identifiers_a.items() if value and str(identifiers_b.get(key, "")).casefold() == str(value).casefold()
            )
            languages_a = {item.casefold() for item in json.loads(first["languages_json"])}
            languages_b = {item.casefold() for item in json.loads(second["languages_json"])}
            compatible_languages = not languages_a or not languages_b or bool(languages_a & languages_b)
            authors_a = {self._normalized_text(item) for item in json.loads(first["authors_json"])}
            authors_b = {self._normalized_text(item) for item in json.loads(second["authors_json"])}
            common_authors = sorted(authors_a & authors_b)
            title_ratio = SequenceMatcher(None, title_a, title_b).ratio()
            if shared_identifiers and compatible_languages:
                tier = "same_edition_candidate"
                reasons = [f"shared identifiers: {', '.join(shared_identifiers)}"]
            elif title_ratio >= 0.88 and common_authors and compatible_languages:
                tier = "fuzzy_title_author_candidate"
                reasons = [f"title similarity {title_ratio:.3f}", "shared author"]
            else:
                continue
            conflicting_formats = sorted(
                file_format
                for file_format in formats[id_a].keys() & formats[id_b].keys()
                if formats[id_a][file_format] != formats[id_b][file_format]
            )
            candidates.append(
                {
                    "tier": tier,
                    "edition_a": id_a,
                    "edition_b": id_b,
                    "title_a": first["title"],
                    "title_b": second["title"],
                    "reasons": reasons,
                    "conflicting_formats": conflicting_formats,
                }
            )
            if conflicting_formats:
                candidates.append(
                    {
                        "tier": "conflicting_same_format_bytes",
                        "edition_a": id_a,
                        "edition_b": id_b,
                        "formats": conflicting_formats,
                        "reason": "candidate editions contain different bytes in the same format slot",
                    }
                )
            if len(candidates) >= limit:
                break
        exact = [
            {
                "tier": "exact_sha256",
                "edition_a": row["edition_a"],
                "edition_b": row["edition_b"],
                "representation_a": row["representation_a"],
                "representation_b": row["representation_b"],
                "format_a": row["format_a"],
                "format_b": row["format_b"],
                "sha256": row["sha256"],
                "path_a": row["path_a"],
                "path_b": row["path_b"],
            }
            for row in exact_rows
        ]
        items = (exact + candidates)[:limit]
        warnings = []
        if comparisons > comparison_limit or len(edition_rows) == 10000:
            warnings.append("Candidate comparison was bounded; refine the catalog or increase coverage in a later run.")
        return {"total": len(items), "limit": limit, "items": items, "warnings": warnings}

    def audit(self) -> dict[str, Any]:
        self._require_database()
        findings: list[dict[str, Any]] = []
        with self.database.connect() as connection:
            library_id = self._library_id(connection)
            library = connection.execute("SELECT location, last_scan_at FROM libraries WHERE id=?", (library_id,)).fetchone()
            editions = connection.execute(
                "SELECT id, calibre_record_id, title, authors_json, languages_json, kind, status FROM editions "
                "WHERE library_id=? ORDER BY id",
                (library_id,),
            ).fetchall()
            for row in editions:
                edition_id = str(row["id"])
                try:
                    UUID(edition_id)
                except ValueError:
                    findings.append({"code": "invalid_edition_id", "edition_id": edition_id})
                if row["status"] == "active" and not str(row["title"]).strip():
                    findings.append({"code": "missing_title", "edition_id": edition_id})
                if row["status"] == "active" and not json.loads(row["authors_json"]):
                    findings.append({"code": "missing_authors", "edition_id": edition_id})
                languages = json.loads(row["languages_json"])
                if row["status"] == "active" and not languages:
                    findings.append({"code": "missing_language", "edition_id": edition_id})
                for language in languages:
                    if self._normalize_language(str(language)) is None:
                        findings.append({"code": "unknown_language", "edition_id": edition_id, "value": language})
            changed = connection.execute(
                "SELECT edition_id, format, COUNT(DISTINCT sha256) AS hashes FROM representations "
                "WHERE edition_id IN (SELECT id FROM editions WHERE library_id=?) AND sha256 IS NOT NULL "
                "GROUP BY edition_id, format HAVING COUNT(DISTINCT sha256)>1",
                (library_id,),
            ).fetchall()
            findings.extend(
                {"code": "changed_representation", "edition_id": row["edition_id"], "format": row["format"]}
                for row in changed
            )
            acquisitions = connection.execute(
                "SELECT id, edition_id, ownership_kind, expires_at FROM acquisitions "
                "WHERE edition_id IN (SELECT id FROM editions WHERE library_id=?)",
                (library_id,),
            ).fetchall()
            now = datetime.now(UTC)
            for row in acquisitions:
                if str(row["ownership_kind"]).casefold() == "unknown":
                    findings.append({"code": "unknown_ownership", "edition_id": row["edition_id"], "acquisition_id": row["id"]})
                if row["expires_at"]:
                    expiry = datetime.fromisoformat(row["expires_at"])
                    if expiry <= now:
                        findings.append({"code": "expired_loan", "edition_id": row["edition_id"], "acquisition_id": row["id"]})
            artifacts = connection.execute(
                "SELECT id, edition_id, source_representation_id, source_sha256, uri, status FROM artifacts "
                "WHERE edition_id IN (SELECT id FROM editions WHERE library_id=?)",
                (library_id,),
            ).fetchall()
            for artifact in artifacts:
                source = connection.execute(
                    "SELECT sha256, available FROM representations WHERE id=?", (artifact["source_representation_id"],)
                ).fetchone()
                if (
                    source is None
                    or source["sha256"] != artifact["source_sha256"]
                    or not source["available"]
                    or artifact["status"] == "stale"
                ):
                    findings.append({"code": "stale_artifact", "edition_id": artifact["edition_id"], "artifact_id": artifact["id"]})
                parsed = urlparse(str(artifact["uri"]))
                if artifact["status"] == "changed":
                    findings.append({"code": "changed_artifact", "edition_id": artifact["edition_id"], "artifact_id": artifact["id"]})
                artifact_path = Path(unquote(parsed.path)) if parsed.scheme == "file" else Path(str(artifact["uri"])) if not parsed.scheme else None
                if artifact["status"] == "missing" or (
                    artifact_path is not None and not artifact_path.is_file()
                ):
                    findings.append({"code": "missing_artifact", "edition_id": artifact["edition_id"], "artifact_id": artifact["id"]})
            last_scan = library["last_scan_at"]
            if not last_scan:
                findings.append({"code": "stale_cache", "message": "No catalog scan has been recorded."})
            else:
                scanned_at = datetime.fromisoformat(str(last_scan))
                if now - scanned_at > timedelta(days=30):
                    findings.append({"code": "stale_cache", "last_scan_at": last_scan})
            location = Path(str(library["location"]))
            if not (location / "metadata.db").is_file():
                findings.append({"code": "orphan_bindings", "message": "Configured Calibre metadata.db is unavailable."})
        if (self.profile.library_path / "metadata.db").is_file():
            records = self.calibre.list_records(self.profile.library_path, self.profile.stable_id_column, ("kind",))
            stable_counts: Counter[str] = Counter()
            for record in records:
                value = record.get(f"*{self.profile.stable_id_column}")
                if not value:
                    continue
                try:
                    stable_id = str(UUID(str(value)))
                except ValueError:
                    findings.append({"code": "invalid_calibre_uuid", "value": str(value)})
                else:
                    stable_counts[stable_id] += 1
            findings.extend(
                {"code": "duplicate_calibre_uuid", "uuid": stable_id, "count": count}
                for stable_id, count in sorted(stable_counts.items())
                if count > 1
            )
            record_by_id = {str(record.get("id")): record for record in records}
            with self.database.connect() as connection:
                bound_editions = connection.execute(
                    "SELECT id, calibre_record_id, kind FROM editions WHERE library_id=? AND status='active' "
                    "AND calibre_record_id IS NOT NULL",
                    (library_id,),
                ).fetchall()
            for row in bound_editions:
                record = record_by_id.get(str(row["calibre_record_id"]))
                if record is None:
                    findings.append(
                        {"code": "orphan_binding", "edition_id": row["id"], "calibre_record_id": row["calibre_record_id"]}
                    )
                elif "*kind" in record:
                    raw_kind = record["*kind"]
                    calibre_kind = str(raw_kind).strip() if raw_kind not in (None, "") else None
                    if calibre_kind != row["kind"]:
                        findings.append(
                            {
                                "code": "inconsistent_summary",
                                "edition_id": row["id"],
                                "field": "kind",
                                "local_value": row["kind"],
                                "calibre_value": calibre_kind,
                            }
                        )
        counts = dict(sorted(Counter(item["code"] for item in findings).items()))
        return {"finding_count": len(findings), "counts": counts, "findings": findings}

    def stats(self) -> dict[str, Any]:
        self._require_database()
        with self.database.connect() as connection:
            library_id = self._library_id(connection)
            editions = connection.execute(
                "SELECT id, languages_json, kind FROM editions WHERE library_id=? AND status='active'",
                (library_id,),
            ).fetchall()
            representations = connection.execute(
                "SELECT r.format FROM representations r JOIN editions e ON e.id=r.edition_id "
                "WHERE e.library_id=? AND e.status='active' AND r.available=1",
                (library_id,),
            ).fetchall()
            acquisitions = connection.execute(
                "SELECT a.edition_id, a.ownership_kind, s.canonical_slug FROM acquisitions a "
                "JOIN editions e ON e.id=a.edition_id JOIN sources s ON s.id=a.source_id "
                "WHERE e.library_id=? AND e.status='active'",
                (library_id,),
            ).fetchall()
        languages: Counter[str] = Counter()
        kinds: Counter[str] = Counter()
        for edition in editions:
            normalized_languages = {
                self._normalize_language(str(raw_language)) or "unknown"
                for raw_language in json.loads(edition["languages_json"])
            }
            for language in normalized_languages:
                languages[language] += 1
            if edition["kind"]:
                kinds[str(edition["kind"])] += 1
            else:
                kinds["unclassified"] += 1
        formats = Counter(str(row["format"]).casefold() for row in representations)
        sources: Counter[str] = Counter()
        source_editions: Counter[str] = Counter()
        ownership: Counter[str] = Counter()
        source_memberships: set[tuple[str, str]] = set()
        for acquisition in acquisitions:
            source = str(acquisition["canonical_slug"])
            membership = (str(acquisition["edition_id"]), source)
            if membership not in source_memberships:
                source_memberships.add(membership)
                source_editions[source] += 1
            sources[source] += 1
            ownership[str(acquisition["ownership_kind"])] += 1
        return {
            "edition_count": len(editions),
            "available_representation_count": len(representations),
            "acquisition_count": len(acquisitions),
            "distinct_source_membership_count": len(source_memberships),
            "by_language": dict(sorted(languages.items())),
            "by_kind": dict(sorted(kinds.items())),
            "by_format": dict(sorted(formats.items())),
            "by_source_acquisition": dict(sorted(sources.items())),
            "by_source_edition_membership": dict(sorted(source_editions.items())),
            "by_ownership_acquisition": dict(sorted(ownership.items())),
            "count_semantics": {
                "language": "distinct editions per language; an edition can count in multiple languages",
                "kind": "one classification per active edition, including unclassified",
                "format": "available representation records, not distinct editions",
                "source": "acquisition records per canonical source; an edition can count for multiple sources",
                "source_edition_membership": "distinct editions per source, counted once for each source",
                "ownership": "acquisition records, not distinct editions",
            },
        }
