from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from urllib.parse import unquote, urlsplit
from uuid import UUID, uuid4

from bookledger.config import Profile
from bookledger.errors import ConfigError, NotFoundError, ReviewRequiredError
from bookledger.models import ArtifactDTO, ArtifactStatus, ArtifactVerificationDTO
from bookledger.storage.db import Database

_SHA256 = re.compile(r"[0-9a-f]{64}")
_UUID_PREFIX = re.compile(r"[0-9a-f-]{8,36}", re.IGNORECASE)
_WINDOWS_DRIVE = re.compile(r"^[a-zA-Z]:[\\/]")


class ArtifactService:
    def __init__(self, database: Database, profile: Profile) -> None:
        self.database = database
        self.profile = profile

    def _require_database(self) -> None:
        health = self.database.health()
        if not health["exists"] or health["integrity"] != "ok" or not health["schema_current"]:
            raise ConfigError("A healthy initialized Bookledger database is required for artifact operations.")

    @staticmethod
    def _uuid(value: str, label: str) -> str:
        try:
            return str(UUID(value))
        except (ValueError, AttributeError) as error:
            raise ConfigError(f"{label} must be a full UUID.") from error

    @staticmethod
    def _path_from_uri(uri: str | Path) -> Path:
        value = str(uri).strip()
        if not value:
            raise ConfigError("Artifact URI cannot be empty.")
        try:
            parsed = urlsplit(value)
        except ValueError as error:
            raise ConfigError(f"Invalid artifact URI {value!r}.") from error
        if parsed.scheme.casefold() == "file":
            if parsed.netloc.casefold() not in {"", "localhost"}:
                raise ConfigError("Artifact file URI must refer to this local machine.")
            path_text = unquote(parsed.path)
            if os.name == "nt" and re.match(r"^/[a-zA-Z]:/", path_text):
                path_text = path_text[1:]
        elif parsed.scheme and not _WINDOWS_DRIVE.match(value):
            raise ConfigError("Only local filesystem paths and file: URIs are supported for artifacts.")
        else:
            path_text = value
        try:
            return Path(path_text).expanduser().resolve()
        except (OSError, RuntimeError, ValueError) as error:
            raise ConfigError(f"Cannot resolve local artifact path {value!r}: {error}") from error

    @classmethod
    def _existing_file(cls, uri: str | Path, label: str) -> tuple[Path, str, int]:
        path = cls._path_from_uri(uri)
        if not path.is_file():
            raise ConfigError(f"{label} is not an existing regular file: {path}")
        try:
            digest, size = cls._sha256(path)
        except OSError as error:
            raise ConfigError(f"Cannot read {label} {path}: {error}") from error
        return path, digest, size

    @staticmethod
    def _sha256(path: Path) -> tuple[str, int]:
        digest = hashlib.sha256()
        size = 0
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
                size += len(block)
        return digest.hexdigest(), size

    @staticmethod
    def _text(value: str | None, label: str, *, required: bool = False, limit: int = 200) -> str | None:
        if value is None:
            if required:
                raise ConfigError(f"{label} is required.")
            return None
        result = value.strip()
        if not result and required:
            raise ConfigError(f"{label} cannot be empty.")
        if len(result) > limit:
            raise ConfigError(f"{label} cannot exceed {limit} characters.")
        return result or None

    def _artifact_dto(self, row: sqlite3.Row) -> ArtifactDTO:
        return ArtifactDTO(
            id=UUID(str(row["id"])),
            edition_id=UUID(str(row["edition_id"])),
            source_representation_id=UUID(str(row["source_representation_id"])),
            source_sha256=str(row["source_sha256"]),
            kind=str(row["kind"]),
            producer=str(row["producer"]),
            producer_version=row["producer_version"],
            format=row["format"],
            uri=str(row["uri"]),
            sha256=str(row["sha256"]),
            size=int(row["size"]),
            language=row["language"],
            metadata_json=json.loads(str(row["metadata_json"])),
            status=cast(ArtifactStatus, str(row["status"])),
            created_at=datetime.fromisoformat(str(row["created_at"])),
        )

    def register(
        self,
        edition_id: str,
        source_representation_id: str,
        source_sha256: str,
        kind: str,
        producer: str,
        uri: str | Path,
        *,
        producer_version: str | None = None,
        file_format: str | None = None,
        language: str | None = None,
        voice: str | None = None,
        alignment_manifest: str | Path | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> ArtifactDTO:
        self._require_database()
        normalized_edition = self._uuid(edition_id, "Edition ID")
        normalized_representation = self._uuid(source_representation_id, "Source representation ID")
        source_digest = source_sha256.strip().casefold()
        if not _SHA256.fullmatch(source_digest):
            raise ConfigError("Source SHA-256 must contain exactly 64 hexadecimal characters.")
        artifact_kind = self._text(kind, "Artifact type", required=True, limit=80)
        artifact_producer = self._text(producer, "Artifact producer", required=True, limit=80)
        version = self._text(producer_version, "Producer version", limit=100)
        normalized_format = self._text(file_format, "Artifact format", limit=32)
        if normalized_format is not None:
            normalized_format = normalized_format.upper()
        normalized_language = self._text(language, "Artifact language", limit=32)
        normalized_voice = self._text(voice, "Artifact voice", limit=200)
        artifact_path, artifact_digest, artifact_size = self._existing_file(uri, "Artifact")

        metadata_values = dict(metadata or {})
        if normalized_voice is not None:
            metadata_values["voice"] = normalized_voice
        if alignment_manifest is not None:
            manifest_path, manifest_digest, manifest_size = self._existing_file(
                alignment_manifest, "Alignment manifest"
            )
            metadata_values["alignment_manifest"] = {
                "uri": manifest_path.as_uri(),
                "sha256": manifest_digest,
                "size": manifest_size,
            }
        try:
            metadata_json = json.dumps(metadata_values, ensure_ascii=False, sort_keys=True)
        except (TypeError, ValueError) as error:
            raise ConfigError(f"Artifact metadata must contain JSON-compatible values: {error}") from error
        if len(metadata_json.encode("utf-8")) > 1024 * 1024:
            raise ConfigError("Artifact metadata cannot exceed 1 MiB.")

        library_root = self.profile.library_path.resolve()
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                source = connection.execute(
                    "SELECT e.id, e.library_id, e.status, r.format, r.sha256, r.locator, r.available "
                    "FROM representations r JOIN editions e ON e.id=r.edition_id "
                    "WHERE e.id=? AND r.id=? AND e.library_id=?",
                    (normalized_edition, normalized_representation, str(self.profile.id)),
                ).fetchone()
                if source is None or source["status"] != "active":
                    raise NotFoundError("Active source representation was not found in this profile.")
                if not source["available"] or source["sha256"] != source_digest:
                    raise ReviewRequiredError("Source representation is unavailable or its recorded hash differs.")
                source_path = Path(str(source["locator"])).expanduser().resolve()
                if not source_path.is_relative_to(library_root) or not source_path.is_file():
                    raise ReviewRequiredError("Source representation is missing or outside the configured library.")
                try:
                    current_source_digest, _ = self._sha256(source_path)
                except OSError as error:
                    raise ReviewRequiredError(f"Source representation cannot be read: {error}") from error
                if current_source_digest != source_digest:
                    raise ReviewRequiredError("Source bytes changed since the representation was scanned.")

                artifact_id = str(uuid4())
                created_at = datetime.now(UTC).isoformat()
                connection.execute(
                    "INSERT INTO artifacts(id, edition_id, source_representation_id, source_sha256, kind, producer, "
                    "producer_version, format, uri, sha256, size, language, metadata_json, status, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'available', ?)",
                    (
                        artifact_id,
                        normalized_edition,
                        normalized_representation,
                        source_digest,
                        artifact_kind,
                        artifact_producer,
                        version,
                        normalized_format,
                        artifact_path.as_uri(),
                        artifact_digest,
                        artifact_size,
                        normalized_language,
                        metadata_json,
                        created_at,
                    ),
                )
                row = connection.execute("SELECT * FROM artifacts WHERE id=?", (artifact_id,)).fetchone()
                connection.commit()
            except BaseException:
                connection.rollback()
                raise
        if row is None:
            raise RuntimeError("Inserted artifact could not be read back.")
        return self._artifact_dto(row)

    def list(self, edition_id: str | None = None) -> tuple[ArtifactDTO, ...]:
        self._require_database()
        parameters: tuple[object, ...] = (str(self.profile.id),)
        where = "WHERE e.library_id=?"
        if edition_id is not None:
            where += " AND a.edition_id=?"
            parameters = (str(self.profile.id), self._uuid(edition_id, "Edition ID"))
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT a.* FROM artifacts a JOIN editions e ON e.id=a.edition_id "
                f"{where} ORDER BY a.created_at, a.id",
                parameters,
            ).fetchall()
        return tuple(self._artifact_dto(row) for row in rows)

    def _artifact_row(self, connection: sqlite3.Connection, identifier: str) -> sqlite3.Row:
        if not _UUID_PREFIX.fullmatch(identifier):
            raise ConfigError("Artifact ID must be a UUID or an unambiguous prefix of at least 8 characters.")
        rows = connection.execute(
            "SELECT a.* FROM artifacts a JOIN editions e ON e.id=a.edition_id "
            "WHERE e.library_id=? AND lower(a.id) LIKE ? ORDER BY a.id LIMIT 2",
            (str(self.profile.id), f"{identifier.casefold()}%"),
        ).fetchall()
        if not rows:
            raise NotFoundError(f"Artifact not found: {identifier}")
        if len(rows) > 1:
            raise ConfigError(f"Artifact identifier is ambiguous: {identifier}")
        return rows[0]

    def verify(self, identifier: str) -> ArtifactVerificationDTO:
        self._require_database()
        library_root = self.profile.library_path.resolve()
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                artifact = self._artifact_row(connection, identifier)
                source_representation = connection.execute(
                    "SELECT format FROM representations WHERE id=? AND edition_id=?",
                    (artifact["source_representation_id"], artifact["edition_id"]),
                ).fetchone()
                source_digest: str | None = None
                source_current = False
                if source_representation is not None:
                    current_source = connection.execute(
                        "SELECT sha256, locator FROM representations WHERE edition_id=? AND format=? AND available=1 "
                        "ORDER BY observed_at DESC, id DESC LIMIT 1",
                        (artifact["edition_id"], source_representation["format"]),
                    ).fetchone()
                    if current_source is not None and current_source["sha256"] == artifact["source_sha256"]:
                        source_path = Path(str(current_source["locator"])).expanduser().resolve()
                        if source_path.is_relative_to(library_root) and source_path.is_file():
                            try:
                                source_digest, _ = self._sha256(source_path)
                            except OSError:
                                source_digest = None
                            source_current = source_digest == artifact["source_sha256"]

                output_digest: str | None = None
                try:
                    output_path = self._path_from_uri(str(artifact["uri"]))
                except ConfigError:
                    output_path = None
                if output_path is not None and output_path.is_file():
                    try:
                        output_digest, _ = self._sha256(output_path)
                    except OSError:
                        output_digest = None
                output_current = output_digest == artifact["sha256"]
                if not source_current:
                    status: ArtifactStatus = "stale"
                elif output_path is None or output_digest is None:
                    status = "missing"
                elif not output_current:
                    status = "changed"
                else:
                    status = "available"
                connection.execute("UPDATE artifacts SET status=? WHERE id=?", (status, artifact["id"]))
                updated = connection.execute("SELECT * FROM artifacts WHERE id=?", (artifact["id"],)).fetchone()
                connection.commit()
            except BaseException:
                connection.rollback()
                raise
        if updated is None:
            raise RuntimeError("Verified artifact could not be read back.")
        return ArtifactVerificationDTO(
            artifact=self._artifact_dto(updated),
            source_current=source_current,
            output_current=output_current,
            observed_source_sha256=source_digest,
            observed_output_sha256=output_digest,
        )
