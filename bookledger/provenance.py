from __future__ import annotations

import hashlib
import re
from datetime import UTC, datetime
from urllib.parse import urlparse
from uuid import UUID, uuid4

from bookledger.config import Profile
from bookledger.errors import ConfigError, NotFoundError, ReviewRequiredError
from bookledger.storage.db import Database


class ProvenanceService:
    def __init__(self, database: Database, profile: Profile) -> None:
        self.database = database
        self.profile = profile

    def _require_database(self) -> None:
        health = self.database.health()
        if not health["exists"] or health["integrity"] != "ok" or not health["schema_current"]:
            raise ConfigError("A healthy initialized Bookledger database is required for provenance operations.")

    @staticmethod
    def _slug(value: str) -> str:
        slug = value.strip().casefold()
        if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,99}", slug):
            raise ConfigError("Source slug must use letters, numbers, '.', '_' or '-'.")
        return slug

    @staticmethod
    def _timestamp(value: str | None, label: str) -> str | None:
        if value is None:
            return None
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError as error:
            raise ConfigError(f"{label} must be an ISO-8601 timestamp.") from error
        if parsed.tzinfo is None:
            raise ConfigError(f"{label} must include a timezone offset.")
        return parsed.astimezone(UTC).isoformat()

    def add_source(self, slug: str, display_name: str, url: str | None = None) -> dict[str, object]:
        self._require_database()
        canonical_slug = self._slug(slug)
        name = display_name.strip()
        if not name:
            raise ConfigError("Source display name cannot be empty.")
        normalized_url = url.strip() if url else None
        if normalized_url:
            parsed = urlparse(normalized_url)
            if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                raise ConfigError("Source URL must be an absolute HTTP or HTTPS URL.")
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                row = connection.execute(
                    "SELECT id, canonical_slug, display_name, url FROM sources WHERE canonical_slug=?",
                    (canonical_slug,),
                ).fetchone()
                if row is not None:
                    if row["display_name"] != name or row["url"] != normalized_url:
                        if row["display_name"] != name or row["url"] != normalized_url:
                            if row["display_name"] == canonical_slug and row["url"] is None:
                                connection.execute(
                                    "UPDATE sources SET display_name=?, url=? WHERE id=?",
                                    (name, normalized_url, row["id"]),
                                )
                            else:
                                raise ReviewRequiredError(f"Source {canonical_slug!r} already exists with different details.")
                    result = dict(row)
                    result["display_name"] = name
                    result["url"] = normalized_url
                    result["created"] = False
                    connection.commit()
                    return result
                source_id = str(uuid4())
                connection.execute(
                    "INSERT INTO sources(id, canonical_slug, display_name, url) VALUES (?, ?, ?, ?)",
                    (source_id, canonical_slug, name, normalized_url),
                )
                connection.commit()
                return {
                    "id": source_id,
                    "canonical_slug": canonical_slug,
                    "display_name": name,
                    "url": normalized_url,
                    "created": True,
                }
            except BaseException:
                connection.rollback()
                raise

    def list_sources(self) -> list[dict[str, object]]:
        self._require_database()
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT id, canonical_slug, display_name, url FROM sources ORDER BY canonical_slug"
            ).fetchall()
        return [dict(row) for row in rows]

    def add_collection(
        self,
        source_slug: str,
        name: str,
        external_reference: str | None = None,
        acquired_at: str | None = None,
    ) -> dict[str, object]:
        self._require_database()
        canonical_slug = self._slug(source_slug)
        collection_name = name.strip()
        if not collection_name:
            raise ConfigError("Collection name cannot be empty.")
        reference = external_reference.strip() if external_reference else None
        if external_reference is not None and not reference:
            raise ConfigError("Collection external reference cannot be empty.")
        timestamp = self._timestamp(acquired_at, "Collection acquired-at")
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                source = connection.execute("SELECT id FROM sources WHERE canonical_slug=?", (canonical_slug,)).fetchone()
                if source is None:
                    raise NotFoundError(f"Source not found: {canonical_slug}")
                row = connection.execute(
                    "SELECT id, source_id, name, external_reference, acquired_at FROM collections WHERE source_id=? AND name=?",
                    (source["id"], collection_name),
                ).fetchone()
                if row is not None:
                    existing_reference = row["external_reference"]
                    existing_acquired_at = row["acquired_at"]
                    if reference and existing_reference and reference != existing_reference:
                        raise ReviewRequiredError(f"Collection {collection_name!r} already has a different external reference.")
                    if timestamp and existing_acquired_at and timestamp != existing_acquired_at:
                        raise ReviewRequiredError(f"Collection {collection_name!r} already has a different acquired-at value.")
                    reference = existing_reference or reference
                    timestamp = existing_acquired_at or timestamp
                    connection.execute(
                        "UPDATE collections SET external_reference=?, acquired_at=? WHERE id=?",
                        (reference, timestamp, row["id"]),
                    )
                    result = dict(row)
                    result["external_reference"] = reference
                    result["acquired_at"] = timestamp
                    result["created"] = False
                    connection.commit()
                    return result
                collection_id = str(uuid4())
                connection.execute(
                    "INSERT INTO collections(id, source_id, name, external_reference, acquired_at) VALUES (?, ?, ?, ?, ?)",
                    (collection_id, source["id"], collection_name, reference, timestamp),
                )
                connection.commit()
                return {
                    "id": collection_id,
                    "source_id": str(source["id"]),
                    "name": collection_name,
                    "external_reference": reference,
                    "acquired_at": timestamp,
                    "created": True,
                }
            except BaseException:
                connection.rollback()
                raise

    def list_collections(self, source_slug: str | None = None) -> list[dict[str, object]]:
        self._require_database()
        parameters: tuple[object, ...] = ()
        where = ""
        if source_slug is not None:
            canonical_slug = self._slug(source_slug)
            where = "WHERE s.canonical_slug=?"
            parameters = (canonical_slug,)
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT c.id, s.canonical_slug AS source_slug, c.name, c.external_reference, c.acquired_at "
                "FROM collections c JOIN sources s ON s.id=c.source_id "
                f"{where} ORDER BY s.canonical_slug, c.name",
                parameters,
            ).fetchall()
        return [dict(row) for row in rows]

    def show_collection(self, identifier: str) -> dict[str, object]:
        self._require_database()
        if not re.fullmatch(r"[0-9a-fA-F-]{1,36}", identifier):
            raise ConfigError("Collection ID must be a UUID or UUID prefix.")
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT c.id, s.canonical_slug AS source_slug, c.name, c.external_reference, c.acquired_at "
                "FROM collections c JOIN sources s ON s.id=c.source_id WHERE c.id LIKE ?",
                (f"{identifier.lower()}%",),
            ).fetchall()
        if not rows:
            raise NotFoundError(f"Collection not found: {identifier}")
        if len(rows) > 1:
            raise ConfigError(f"Collection identifier is ambiguous: {identifier}")
        return dict(rows[0])

    def add_acquisition(
        self,
        edition_id: str,
        source_slug: str,
        ownership_kind: str,
        collection_name: str | None = None,
        acquired_at: str | None = None,
        expires_at: str | None = None,
        external_reference: str | None = None,
        original_filename: str | None = None,
        notes: str | None = None,
        formats: list[str] | None = None,
    ) -> dict[str, object]:
        self._require_database()
        try:
            normalized_edition_id = str(UUID(edition_id))
        except ValueError as error:
            raise ConfigError(f"Invalid edition UUID: {edition_id!r}.") from error
        source_slug = self._slug(source_slug)
        ownership = ownership_kind.strip().casefold()
        if not ownership:
            raise ConfigError("Ownership kind cannot be empty.")
        collection = collection_name.strip() if collection_name else None
        if collection_name is not None and not collection:
            raise ConfigError("Collection name cannot be empty.")
        acquired = self._timestamp(acquired_at, "Acquired-at")
        expires = self._timestamp(expires_at, "Expires-at")
        if acquired and expires and datetime.fromisoformat(expires) < datetime.fromisoformat(acquired):
            raise ConfigError("Expires-at cannot precede acquired-at.")
        reference = external_reference.strip() if external_reference else None
        if external_reference is not None and not reference:
            raise ConfigError("Acquisition external reference cannot be empty.")
        normalized_formats = sorted({value.strip().upper() for value in (formats or []) if value.strip()})
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                edition = connection.execute(
                    "SELECT id FROM editions WHERE id=? AND library_id=? AND status='active'",
                    (normalized_edition_id, str(self.profile.id)),
                ).fetchone()
                if edition is None:
                    raise NotFoundError(f"Active edition not found in this profile: {normalized_edition_id}")
                source = connection.execute("SELECT id FROM sources WHERE canonical_slug=?", (source_slug,)).fetchone()
                if source is None:
                    raise NotFoundError(f"Source not found: {source_slug}")
                collection_id: str | None = None
                if collection:
                    row = connection.execute(
                        "SELECT id FROM collections WHERE source_id=? AND name=?", (source["id"], collection)
                    ).fetchone()
                    if row is None:
                        collection_id = str(uuid4())
                        connection.execute(
                            "INSERT INTO collections(id, source_id, name) VALUES (?, ?, ?)",
                            (collection_id, source["id"], collection),
                        )
                    else:
                        collection_id = str(row["id"])
                query = "SELECT id, format FROM representations WHERE edition_id=? AND available=1"
                values: list[object] = [normalized_edition_id]
                if normalized_formats:
                    placeholders = ",".join("?" for _ in normalized_formats)
                    query += f" AND format IN ({placeholders})"
                    values.extend(normalized_formats)
                query += " ORDER BY format, observed_at DESC"
                representations = connection.execute(query, values).fetchall()
                representation_ids: list[str] = []
                seen_formats: set[str] = set()
                for row in representations:
                    file_format = str(row["format"])
                    if file_format not in seen_formats:
                        representation_ids.append(str(row["id"]))
                        seen_formats.add(file_format)
                if not representation_ids:
                    raise ReviewRequiredError("No available representations match this acquisition.")
                if normalized_formats and seen_formats != set(normalized_formats):
                    missing = sorted(set(normalized_formats) - seen_formats)
                    raise NotFoundError(f"No available representations for formats: {', '.join(missing)}")
                if reference:
                    event_material = "\0".join(
                        [str(self.profile.id), source_slug, normalized_edition_id, reference]
                    )
                    event_key = hashlib.sha256(event_material.encode("utf-8")).hexdigest()
                else:
                    event_key = str(uuid4())
                existing = connection.execute(
                    "SELECT id, edition_id, source_id, collection_id, ownership_kind, acquired_at, expires_at, external_reference, original_filename, notes FROM acquisitions WHERE event_key=?",
                    (event_key,),
                ).fetchone()
                if existing is None:
                    acquisition_id = str(uuid4())
                    connection.execute(
                        "INSERT INTO acquisitions(id, edition_id, source_id, collection_id, ownership_kind, acquired_at, expires_at, external_reference, original_filename, notes, event_key) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            acquisition_id,
                            normalized_edition_id,
                            source["id"],
                            collection_id,
                            ownership,
                            acquired,
                            expires,
                            reference,
                            original_filename,
                            notes,
                            event_key,
                        ),
                    )
                else:
                    if (
                        str(existing["edition_id"]) != normalized_edition_id
                        or str(existing["source_id"]) != str(source["id"])
                        or (str(existing["collection_id"]) if existing["collection_id"] else None) != collection_id
                        or str(existing["ownership_kind"]) != ownership
                        or existing["external_reference"] != reference
                    ):
                        raise ReviewRequiredError("Acquisition reference already identifies conflicting provenance.")
                    for field, supplied in (
                        ("acquired_at", acquired),
                        ("expires_at", expires),
                        ("original_filename", original_filename),
                        ("notes", notes),
                    ):
                        if supplied and existing[field] and supplied != existing[field]:
                            raise ReviewRequiredError(f"Acquisition reference already has a different {field} value.")
                    connection.execute(
                        "UPDATE acquisitions SET acquired_at=COALESCE(acquired_at, ?), expires_at=COALESCE(expires_at, ?), "
                        "original_filename=COALESCE(original_filename, ?), notes=COALESCE(notes, ?) WHERE id=?",
                        (acquired, expires, original_filename, notes, existing["id"]),
                    )
                    acquisition_id = str(existing["id"])
                for representation_id in representation_ids:
                    connection.execute(
                        "INSERT OR IGNORE INTO acquisition_representations(acquisition_id, representation_id) VALUES (?, ?)",
                        (acquisition_id, representation_id),
                    )
                connection.commit()
                return {
                    "id": acquisition_id,
                    "edition_id": normalized_edition_id,
                    "source_slug": source_slug,
                    "collection": collection,
                    "ownership_kind": ownership,
                    "acquired_at": acquired,
                    "expires_at": expires,
                    "external_reference": reference,
                    "representation_count": len(representation_ids),
                    "created": existing is None,
                }
            except BaseException:
                connection.rollback()
                raise

    def list_acquisitions(self, edition_id: str | None = None) -> list[dict[str, object]]:
        self._require_database()
        parameters: list[object] = [str(self.profile.id)]
        where = "WHERE e.library_id=?"
        if edition_id is not None:
            try:
                normalized_edition_id = str(UUID(edition_id))
            except ValueError as error:
                raise ConfigError(f"Invalid edition UUID: {edition_id!r}.") from error
            where += " AND a.edition_id=?"
            parameters.append(normalized_edition_id)
        result: list[dict[str, object]] = []
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT a.id, a.edition_id, s.canonical_slug AS source_slug, c.name AS collection, "
                "a.ownership_kind, a.acquired_at, a.expires_at, a.external_reference, a.original_filename, a.notes, "
                "(SELECT COUNT(*) FROM acquisition_representations ar WHERE ar.acquisition_id=a.id) AS representation_count "
                "FROM acquisitions a JOIN editions e ON e.id=a.edition_id "
                "JOIN sources s ON s.id=a.source_id LEFT JOIN collections c ON c.id=a.collection_id "
                f"{where} ORDER BY a.acquired_at, a.id",
                parameters,
            ).fetchall()
            for row in rows:
                item = dict(row)
                representations = connection.execute(
                    "SELECT r.id, r.format, r.sha256, r.available FROM acquisition_representations ar "
                    "JOIN representations r ON r.id=ar.representation_id WHERE ar.acquisition_id=? ORDER BY r.format, r.id",
                    (row["id"],),
                ).fetchall()
                item["representations"] = [dict(representation) for representation in representations]
                result.append(item)
        return result
