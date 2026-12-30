from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path
from uuid import uuid4

import pytest
from typer.testing import CliRunner

from bookledger.artifacts import ArtifactService
from bookledger.backups import BackupService
from bookledger.cli import app
from bookledger.config import Config, Profile, write_config
from bookledger.errors import BookledgerError, ConfigError
from bookledger.reading import ReadingService
from bookledger.storage.db import LATEST_SCHEMA_VERSION, Database


def make_backup_service(tmp_path: Path) -> tuple[BackupService, Database, Profile, Path, dict[str, str]]:
    library_path = tmp_path / "calibre"
    library_path.mkdir()
    profile = Profile("personal", uuid4(), "calibre", library_path)
    config_path = tmp_path / "config.toml"
    config = Config(config_path, "personal", {"personal": profile}, "personal")
    write_config(config)
    database = Database(tmp_path / "bookledger.sqlite3")
    database.initialize()

    edition_id = str(uuid4())
    representation_id = str(uuid4())
    acquisition_id = str(uuid4())
    source_id = str(uuid4())
    source_path = library_path / "book.epub"
    source_path.write_bytes(b"backup source EPUB")
    source_sha256 = hashlib.sha256(source_path.read_bytes()).hexdigest()
    output_path = tmp_path / "book.m4b"
    output_path.write_bytes(b"backup audiobook bytes")
    artifact_id: str
    with database.connect() as connection:
        connection.execute(
            "INSERT INTO libraries(id, profile_name, backend, location) VALUES (?, ?, ?, ?)",
            (str(profile.id), profile.name, profile.backend, str(library_path)),
        )
        connection.execute(
            "INSERT INTO editions(id, library_id, calibre_record_id, title, authors_json, languages_json, "
            "identifiers_json, tags_json, observed_at) VALUES (?, ?, '1', 'Backup Book', '[\"Author\"]', "
            "'[\"eng\"]', '{}', '[]', '2026-03-01T00:00:00+00:00')",
            (edition_id, str(profile.id)),
        )
        connection.execute(
            "INSERT INTO representations(id, edition_id, format, sha256, size, locator, observed_at) "
            "VALUES (?, ?, 'EPUB', ?, ?, ?, '2026-03-01T00:00:00+00:00')",
            (representation_id, edition_id, source_sha256, source_path.stat().st_size, str(source_path)),
        )
        connection.execute(
            "INSERT INTO sources(id, canonical_slug, display_name) VALUES (?, 'store', 'Store')",
            (source_id,),
        )
        connection.execute(
            "INSERT INTO acquisitions(id, edition_id, source_id, ownership_kind, event_key) "
            "VALUES (?, ?, ?, 'purchased', 'backup-test-acquisition')",
            (acquisition_id, edition_id, source_id),
        )
    ReadingService(database, profile.name).set(
        representation_id,
        "page",
        "12",
        "reading",
        fraction=0.4,
        user_key="reader",
        idempotency_key="backup-test-reading-event",
    )
    artifact = ArtifactService(database, profile).register(
        edition_id,
        representation_id,
        source_sha256,
        "audiobook",
        "ttsforge",
        output_path,
        producer_version="0.5.6",
        file_format="m4b",
        voice="voice-a",
    )
    artifact_id = str(artifact.id)
    bundle_path = tmp_path / "backups" / "snapshot"
    return BackupService(database, config), database, profile, bundle_path, {
        "edition_id": edition_id,
        "representation_id": representation_id,
        "acquisition_id": acquisition_id,
        "artifact_id": artifact_id,
    }


def test_backup_uses_consistent_snapshot_and_restore_check_is_non_mutating(tmp_path: Path) -> None:
    service, database, _, bundle_path, ids = make_backup_service(tmp_path)
    result = service.backup(bundle_path)
    live_hash_before = hashlib.sha256(database.path.read_bytes()).hexdigest()

    checked = service.restore_check(bundle_path)

    assert result["artifact_count"] == 1
    assert checked["status"] == "compatible"
    assert checked["artifact_count"] == 1
    assert all(item["status"] == "ok" for item in checked["checks"])
    assert hashlib.sha256(database.path.read_bytes()).hexdigest() == live_hash_before
    assert not (Path(str(service.profile.library_path)) / "metadata.db").exists()

    snapshot = sqlite3.connect(bundle_path / "bookledger.sqlite3")
    try:
        assert snapshot.execute("SELECT id FROM editions").fetchone()[0] == ids["edition_id"]
        assert snapshot.execute("SELECT id FROM acquisitions").fetchone()[0] == ids["acquisition_id"]
        assert snapshot.execute("SELECT id FROM reading_events").fetchone()[0]
        assert snapshot.execute("SELECT id FROM artifacts").fetchone()[0] == ids["artifact_id"]
    finally:
        snapshot.close()
    artifact_manifest = json.loads((bundle_path / "artifacts.json").read_text(encoding="utf-8"))
    assert artifact_manifest["artifacts"][0]["id"] == ids["artifact_id"]


def test_backup_refuses_existing_target(tmp_path: Path) -> None:
    service, _, _, bundle_path, _ = make_backup_service(tmp_path)
    bundle_path.mkdir(parents=True)

    with pytest.raises(ConfigError, match="already exists"):
        service.backup(bundle_path)


def test_backup_does_not_create_a_missing_live_database(tmp_path: Path) -> None:
    service, database, _, bundle_path, _ = make_backup_service(tmp_path)
    database.path.unlink()

    with pytest.raises(ConfigError, match="must be initialized"):
        service.backup(bundle_path)

    assert not database.path.exists()
    assert not bundle_path.exists()


def test_restore_check_detects_corrupt_artifact_manifest(tmp_path: Path) -> None:
    service, database, _, bundle_path, _ = make_backup_service(tmp_path)
    service.backup(bundle_path)
    live_hash_before = hashlib.sha256(database.path.read_bytes()).hexdigest()
    (bundle_path / "artifacts.json").write_text("{}", encoding="utf-8")

    with pytest.raises(BookledgerError) as error:
        service.restore_check(bundle_path)

    assert error.value.code == "backup_corrupt"
    assert hashlib.sha256(database.path.read_bytes()).hexdigest() == live_hash_before


def test_restore_check_detects_corrupt_sqlite_snapshot(tmp_path: Path) -> None:
    service, database, _, bundle_path, _ = make_backup_service(tmp_path)
    service.backup(bundle_path)
    live_hash_before = hashlib.sha256(database.path.read_bytes()).hexdigest()
    snapshot_path = bundle_path / "bookledger.sqlite3"
    snapshot_path.write_bytes(b"not a SQLite database")
    manifest_path = bundle_path / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["database"]["sha256"] = hashlib.sha256(snapshot_path.read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(BookledgerError) as error:
        service.restore_check(bundle_path)

    assert error.value.code == "backup_corrupt"
    assert hashlib.sha256(database.path.read_bytes()).hexdigest() == live_hash_before


def test_restore_check_detects_wrong_profile_binding(tmp_path: Path) -> None:
    service, _, profile, bundle_path, _ = make_backup_service(tmp_path)
    service.backup(bundle_path)
    wrong_profile = Profile("personal", uuid4(), "calibre", profile.library_path)
    wrong_config_path = tmp_path / "wrong-config.toml"
    wrong_config = Config(wrong_config_path, "personal", {"personal": wrong_profile}, "personal")
    write_config(wrong_config)

    checked = BackupService(service.database, wrong_config).restore_check(bundle_path)

    assert checked["status"] == "incompatible"
    assert checked["checks"][-1]["status"] == "error"
    assert "UUID" in checked["checks"][-1]["message"]


def test_restore_check_accepts_and_migrates_an_older_supported_schema(tmp_path: Path) -> None:
    service, _, _, bundle_path, _ = make_backup_service(tmp_path)
    service.backup(bundle_path)
    database_path = bundle_path / "bookledger.sqlite3"
    with sqlite3.connect(database_path) as connection:
        connection.execute("DROP INDEX import_plan_items_action_idx")
        connection.execute("DROP TABLE import_plan_items")
        connection.execute("DROP TABLE import_plans")
        connection.execute("DELETE FROM schema_migrations WHERE version=?", (LATEST_SCHEMA_VERSION,))
    manifest_path = bundle_path / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["database"]["schema_version"] = LATEST_SCHEMA_VERSION - 1
    manifest["database"]["sha256"] = hashlib.sha256(database_path.read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    checked = service.restore_check(bundle_path)

    assert checked["status"] == "compatible"
    assert checked["schema_version"] == LATEST_SCHEMA_VERSION - 1
    assert Database(database_path).health()["schema_version"] == LATEST_SCHEMA_VERSION - 1


def test_restore_check_rejects_a_future_schema_without_changing_live_data(tmp_path: Path) -> None:
    service, database, _, bundle_path, _ = make_backup_service(tmp_path)
    service.backup(bundle_path)
    live_hash_before = hashlib.sha256(database.path.read_bytes()).hexdigest()
    database_path = bundle_path / "bookledger.sqlite3"
    future_version = LATEST_SCHEMA_VERSION + 1
    with sqlite3.connect(database_path) as connection:
        connection.execute("UPDATE schema_migrations SET version=? WHERE version=?", (future_version, LATEST_SCHEMA_VERSION))
    manifest_path = bundle_path / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["database"]["schema_version"] = future_version
    manifest["database"]["sha256"] = hashlib.sha256(database_path.read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(BookledgerError) as error:
        service.restore_check(bundle_path)

    assert error.value.code == "backup_incompatible"
    assert hashlib.sha256(database.path.read_bytes()).hexdigest() == live_hash_before


def test_backup_and_restore_check_cli_emit_versioned_json(tmp_path: Path) -> None:
    service, database, _, bundle_path, _ = make_backup_service(tmp_path)
    runner = CliRunner()
    environment = {"BOOKLEDGER_DATABASE": str(database.path)}

    backup_result = runner.invoke(
        app,
        ["--config", str(service.config.path), "--json", "backup", str(bundle_path)],
        env=environment,
    )
    assert backup_result.exit_code == 0, backup_result.stdout
    backup_payload = json.loads(backup_result.stdout)
    assert backup_payload["schema_version"] == 1
    assert backup_payload["command"] == "backup"

    check_result = runner.invoke(
        app,
        ["--config", str(service.config.path), "--json", "restore-check", str(bundle_path)],
        env=environment,
    )
    assert check_result.exit_code == 0, check_result.stdout
    check_payload = json.loads(check_result.stdout)
    assert check_payload["command"] == "restore-check"
    assert check_payload["data"]["status"] == "compatible"
