from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import stat
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from bookledger import __version__
from bookledger.config import Config, load_config
from bookledger.errors import BookledgerError, ConfigError
from bookledger.storage.db import LATEST_SCHEMA_VERSION, Database

BUNDLE_FORMAT = "bookledger-backup"
BUNDLE_FORMAT_VERSION = 1
MAX_MANIFEST_BYTES = 1024 * 1024
MAX_ARTIFACT_MANIFEST_BYTES = 64 * 1024 * 1024


class BackupService:
    def __init__(self, database: Database, config: Config) -> None:
        if config.profile is None:
            raise ConfigError("A selected library profile is required for backup operations.")
        self.database = database
        self.config = config
        self.profile = config.profile

    @staticmethod
    def _sha256(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
        return digest.hexdigest()

    @staticmethod
    def _write_bytes(path: Path, content: bytes) -> None:
        with path.open("xb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        if os.name != "nt":
            path.chmod(0o600)

    @classmethod
    def _write_json(cls, path: Path, value: dict[str, Any]) -> None:
        cls._write_bytes(path, (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8"))

    @staticmethod
    def _regular_file(path: Path, label: str) -> None:
        try:
            mode = path.lstat().st_mode
        except OSError as error:
            raise BookledgerError("backup_invalid", f"Cannot inspect {label} {path}: {error}", 4) from error
        if not stat.S_ISREG(mode):
            raise BookledgerError("backup_invalid", f"{label} must be a regular file: {path}", 4)

    @staticmethod
    def _schema_version(connection: sqlite3.Connection) -> int:
        tables = {
            str(row[0]) for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if "schema_migrations" not in tables:
            raise BookledgerError("backup_invalid", "Database does not contain Bookledger migration records.", 4)
        row = connection.execute("SELECT COALESCE(MAX(version), 0) FROM schema_migrations").fetchone()
        if row is None:
            raise BookledgerError("backup_invalid", "Cannot read Bookledger schema version.", 4)
        return int(row[0])

    @staticmethod
    def _profile_manifest(config: Config) -> list[dict[str, str]]:
        return [
            {
                "name": profile.name,
                "id": str(profile.id),
                "backend": profile.backend,
                "library_path": str(profile.library_path),
            }
            for profile in sorted(config.profiles.values(), key=lambda item: item.name)
        ]

    @staticmethod
    def _artifact_manifest(connection: sqlite3.Connection, created_at: str) -> dict[str, Any]:
        rows = connection.execute(
            "SELECT l.profile_name, e.library_id, a.* FROM artifacts a "
            "JOIN editions e ON e.id=a.edition_id JOIN libraries l ON l.id=e.library_id "
            "ORDER BY l.profile_name, a.created_at, a.id"
        ).fetchall()
        artifacts: list[dict[str, Any]] = []
        for row in rows:
            try:
                metadata = json.loads(str(row["metadata_json"]))
            except (TypeError, ValueError) as error:
                raise BookledgerError("backup_invalid", f"Artifact {row['id']} has invalid metadata JSON.", 4) from error
            artifacts.append(
                {
                    "profile": str(row["profile_name"]),
                    "library_id": str(row["library_id"]),
                    "id": str(row["id"]),
                    "edition_id": str(row["edition_id"]),
                    "source_representation_id": str(row["source_representation_id"]),
                    "source_sha256": str(row["source_sha256"]),
                    "kind": str(row["kind"]),
                    "producer": str(row["producer"]),
                    "producer_version": row["producer_version"],
                    "format": row["format"],
                    "uri": str(row["uri"]),
                    "sha256": row["sha256"],
                    "size": row["size"],
                    "language": row["language"],
                    "metadata_json": metadata,
                    "status": str(row["status"]),
                    "created_at": str(row["created_at"]),
                }
            )
        return {"schema_version": 1, "created_at": created_at, "artifacts": artifacts}

    def backup(self, target: Path) -> dict[str, Any]:
        if not self.database.path.is_file():
            raise ConfigError("A local Bookledger database must be initialized before it can be backed up.")
        config_path = self.config.path.resolve()
        if not config_path.is_file():
            raise ConfigError(f"Bookledger config file is unavailable: {config_path}")
        try:
            config_bytes = config_path.read_bytes()
        except OSError as error:
            raise ConfigError(f"Cannot read Bookledger config {config_path}: {error}") from error

        target_input = target.expanduser()
        if target_input.is_symlink():
            raise ConfigError("Backup target cannot be a symbolic link.")
        target_path = target_input.resolve()
        if os.path.lexists(target_path):
            raise ConfigError(f"Backup target already exists: {target_path}")
        try:
            target_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            temporary_path = Path(
                tempfile.mkdtemp(prefix=f".{target_path.name}.", dir=target_path.parent)
            )
        except OSError as error:
            raise ConfigError(f"Cannot prepare backup target {target_path}: {error}") from error

        try:
            database_path = temporary_path / "bookledger.sqlite3"
            source_connection = self.database.connect()
            destination_connection = sqlite3.connect(database_path)
            try:
                source_connection.backup(destination_connection)
                destination_connection.commit()
            finally:
                destination_connection.close()
                source_connection.close()

            snapshot_connection = sqlite3.connect(database_path)
            snapshot_connection.row_factory = sqlite3.Row
            try:
                integrity = snapshot_connection.execute("PRAGMA integrity_check").fetchone()[0]
                if integrity != "ok":
                    raise BookledgerError("backup_invalid", f"Database snapshot failed integrity check: {integrity}", 4)
                schema_version = self._schema_version(snapshot_connection)
                if not 1 <= schema_version <= LATEST_SCHEMA_VERSION:
                    raise BookledgerError(
                        "backup_incompatible",
                        f"Database schema {schema_version} is not supported by this Bookledger version.",
                        4,
                    )
                library_row = snapshot_connection.execute(
                    "SELECT id, profile_name, backend, location FROM libraries WHERE profile_name=?",
                    (self.profile.name,),
                ).fetchone()
                if (
                    library_row is None
                    or str(library_row["id"]) != str(self.profile.id)
                    or str(library_row["backend"]) != self.profile.backend
                ):
                    raise BookledgerError(
                        "backup_binding_mismatch",
                        "The selected profile does not match its stored library binding.",
                        4,
                    )
                if self.profile.name not in self.config.profiles:
                    raise ConfigError("Selected profile is missing from the Bookledger configuration.")
                backup_config = temporary_path / "config.toml"
                self._write_bytes(backup_config, config_bytes)
                verified_config = load_config(backup_config, self.profile.name, environ={})
                if verified_config.profile is None or verified_config.profile.id != self.profile.id:
                    raise BookledgerError(
                        "backup_binding_mismatch",
                        "The copied config does not match the selected profile identity.",
                        4,
                    )
                created_at = datetime.now(UTC).isoformat()
                artifact_manifest = self._artifact_manifest(snapshot_connection, created_at)
                artifact_manifest_path = temporary_path / "artifacts.json"
                self._write_json(artifact_manifest_path, artifact_manifest)
                if artifact_manifest_path.stat().st_size > MAX_ARTIFACT_MANIFEST_BYTES:
                    raise BookledgerError("backup_invalid", "Artifact manifest exceeds 64 MiB.", 4)
            finally:
                snapshot_connection.close()

            if os.name != "nt":
                database_path.chmod(0o600)
            manifest = {
                "format": BUNDLE_FORMAT,
                "format_version": BUNDLE_FORMAT_VERSION,
                "created_at": created_at,
                "bookledger_version": __version__,
                "selected_profile": {"name": self.profile.name, "id": str(self.profile.id)},
                "profiles": self._profile_manifest(verified_config),
                "database": {
                    "file": "bookledger.sqlite3",
                    "schema_version": schema_version,
                    "sha256": self._sha256(database_path),
                },
                "config": {"file": "config.toml", "sha256": self._sha256(backup_config)},
                "artifacts": {
                    "file": "artifacts.json",
                    "count": len(artifact_manifest["artifacts"]),
                    "sha256": self._sha256(artifact_manifest_path),
                },
            }
            self._write_json(temporary_path / "manifest.json", manifest)
            if os.name != "nt":
                temporary_path.chmod(0o700)
            if os.path.lexists(target_path):
                raise ConfigError(f"Backup target appeared during creation: {target_path}")
            os.rename(temporary_path, target_path)
        except BaseException:
            shutil.rmtree(temporary_path, ignore_errors=True)
            raise
        return {
            "path": str(target_path),
            "created_at": manifest["created_at"],
            "schema_version": schema_version,
            "profile_id": str(self.profile.id),
            "artifact_count": len(artifact_manifest["artifacts"]),
            "database_sha256": manifest["database"]["sha256"],
        }

    def restore_check(self, target: Path) -> dict[str, Any]:
        if target.is_symlink():
            raise BookledgerError("backup_invalid", "Backup bundle directory cannot be a symbolic link.", 4)
        bundle = target.expanduser().resolve()
        if not bundle.is_dir():
            raise BookledgerError("backup_invalid", f"Backup bundle directory not found: {bundle}", 4)
        paths = {
            "manifest": bundle / "manifest.json",
            "database": bundle / "bookledger.sqlite3",
            "config": bundle / "config.toml",
            "artifacts": bundle / "artifacts.json",
        }
        for label, path in paths.items():
            self._regular_file(path, label)
        if paths["manifest"].stat().st_size > MAX_MANIFEST_BYTES:
            raise BookledgerError("backup_invalid", "Backup manifest exceeds 1 MiB.", 4)
        if paths["artifacts"].stat().st_size > MAX_ARTIFACT_MANIFEST_BYTES:
            raise BookledgerError("backup_invalid", "Artifact manifest exceeds 64 MiB.", 4)
        try:
            manifest = json.loads(paths["manifest"].read_text(encoding="utf-8"))
            artifact_manifest = json.loads(paths["artifacts"].read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
            raise BookledgerError("backup_invalid", f"Backup metadata is invalid: {error}", 4) from error
        if not isinstance(manifest, dict) or not isinstance(artifact_manifest, dict):
            raise BookledgerError("backup_invalid", "Backup metadata must contain JSON objects.", 4)
        if manifest.get("format") != BUNDLE_FORMAT or manifest.get("format_version") != BUNDLE_FORMAT_VERSION:
            raise BookledgerError("backup_incompatible", "Backup bundle format is not supported.", 4)
        expected_files = {
            "database": "bookledger.sqlite3",
            "config": "config.toml",
            "artifacts": "artifacts.json",
        }
        for label, expected_name in expected_files.items():
            entry = manifest.get(label)
            if not isinstance(entry, dict) or entry.get("file") != expected_name:
                raise BookledgerError("backup_invalid", f"Backup manifest has invalid {label} file metadata.", 4)
            if entry.get("sha256") != self._sha256(paths[label]):
                raise BookledgerError("backup_corrupt", f"Backup {label} checksum does not match its manifest.", 4)

        try:
            backup_config = load_config(paths["config"], self.profile.name, environ={})
        except BookledgerError as error:
            raise BookledgerError("backup_invalid", f"Backed-up config is invalid: {error.message}", 4) from error
        profiles = manifest.get("profiles")
        if not isinstance(profiles, list):
            raise BookledgerError("backup_invalid", "Backup manifest does not contain a profile list.", 4)
        manifest_profiles = {
            str(item.get("name")): item
            for item in profiles
            if isinstance(item, dict) and isinstance(item.get("name"), str)
        }
        for name, profile in backup_config.profiles.items():
            recorded = manifest_profiles.get(name)
            if (
                not isinstance(recorded, dict)
                or recorded.get("id") != str(profile.id)
                or recorded.get("backend") != profile.backend
                or recorded.get("library_path") != str(profile.library_path)
            ):
                raise BookledgerError("backup_corrupt", f"Profile manifest does not match backed-up config for {name!r}.", 4)

        database_path = paths["database"]
        read_uri = database_path.resolve().as_uri() + "?mode=ro"
        try:
            source_connection = sqlite3.connect(read_uri, uri=True)
            source_connection.row_factory = sqlite3.Row
            integrity = source_connection.execute("PRAGMA integrity_check").fetchone()[0]
            if integrity != "ok":
                raise BookledgerError("backup_corrupt", f"Database integrity check failed: {integrity}", 4)
            schema_version = self._schema_version(source_connection)
            if not 1 <= schema_version <= LATEST_SCHEMA_VERSION:
                raise BookledgerError(
                    "backup_incompatible",
                    f"Database schema {schema_version} is not supported by this Bookledger version.",
                    4,
                )
            db_manifest = manifest["database"]
            if db_manifest.get("schema_version") != schema_version:
                raise BookledgerError("backup_corrupt", "Database schema version does not match the bundle manifest.", 4)
            expected_artifacts = self._artifact_manifest(source_connection, str(manifest["created_at"]))
            if manifest["artifacts"].get("count") != len(expected_artifacts["artifacts"]):
                raise BookledgerError("backup_corrupt", "Artifact count does not match the bundle manifest.", 4)
            if artifact_manifest != expected_artifacts:
                raise BookledgerError("backup_corrupt", "Artifact manifest does not match the database snapshot.", 4)
            library_rows = source_connection.execute(
                "SELECT id, profile_name, backend, location FROM libraries ORDER BY profile_name"
            ).fetchall()
            selected_binding = source_connection.execute(
                "SELECT id, profile_name, backend, location FROM libraries WHERE profile_name=?",
                (self.profile.name,),
            ).fetchone()
            with tempfile.TemporaryDirectory(prefix="bookledger-restore-check-") as temporary:
                migrated_path = Path(temporary) / "bookledger.sqlite3"
                migrated_connection = sqlite3.connect(migrated_path)
                try:
                    source_connection.backup(migrated_connection)
                    migrated_connection.commit()
                finally:
                    migrated_connection.close()
                migrated = Database(migrated_path)
                try:
                    migrated.initialize()
                except sqlite3.DatabaseError as error:
                    raise BookledgerError(
                        "backup_incompatible",
                        f"Database schema {schema_version} cannot be migrated: {error}",
                        4,
                    ) from error
                migrated_health = migrated.health()
                if not migrated_health["integrity"] == "ok" or not migrated_health["schema_current"]:
                    raise BookledgerError("backup_incompatible", "Backup could not be migrated in isolation.", 4)
        except BookledgerError:
            raise
        except sqlite3.DatabaseError as error:
            raise BookledgerError("backup_corrupt", f"Cannot inspect backup database: {error}", 4) from error
        finally:
            if "source_connection" in locals():
                source_connection.close()

        checks: list[dict[str, str]] = [
            {"name": "manifest", "status": "ok", "message": "Bundle files and checksums are valid."},
            {"name": "database", "status": "ok", "message": "SQLite integrity check passed."},
            {"name": "migration", "status": "ok", "message": "Database migrated successfully in temporary isolation."},
        ]
        warnings: list[str] = []
        errors: list[str] = []
        recorded_profile = manifest_profiles.get(self.profile.name)
        if (
            not isinstance(recorded_profile, dict)
            or recorded_profile.get("id") != str(self.profile.id)
            or recorded_profile.get("backend") != self.profile.backend
        ):
            errors.append("Selected profile UUID or backend does not match the backup.")
        if (
            selected_binding is None
            or str(selected_binding["id"]) != str(self.profile.id)
            or str(selected_binding["backend"]) != self.profile.backend
        ):
            errors.append("Database profile binding does not match the current profile.")
        if selected_binding is not None and Path(str(selected_binding["location"])).resolve() != self.profile.library_path.resolve():
            warnings.append("Configured Calibre library path differs from the path stored in the backup.")
        for row in library_rows:
            recorded = manifest_profiles.get(str(row["profile_name"]))
            if (
                not isinstance(recorded, dict)
                or recorded.get("id") != str(row["id"])
                or recorded.get("backend") != str(row["backend"])
            ):
                errors.append(f"Stored library binding for profile {row['profile_name']!r} does not match the bundle manifest.")
        checks.append(
            {
                "name": "profile_binding",
                "status": "error" if errors else "ok",
                "message": "; ".join(errors) if errors else "Profile UUID and backend bindings match.",
            }
        )
        return {
            "path": str(bundle),
            "status": "incompatible" if errors else "compatible",
            "schema_version": schema_version,
            "artifact_count": len(artifact_manifest["artifacts"]),
            "checks": checks,
            "warnings": warnings,
        }
