from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from typer.testing import CliRunner

from bookledger.artifacts import ArtifactService
from bookledger.backends.calibre.cli import CustomColumn
from bookledger.cli import app
from bookledger.config import Config, Profile, write_config
from bookledger.curation import CurationService
from bookledger.errors import ConfigError, ReviewRequiredError
from bookledger.library import Library
from bookledger.storage.db import Database


class CopyingCalibre:
    def __init__(self, source: Path) -> None:
        self.source = source

    def custom_columns(self, library_path: Path) -> dict[str, CustomColumn]:
        return {}

    def add_custom_column(self, library_path: Path, label: str, name: str, datatype: str) -> None:
        raise AssertionError("resolve must not write Calibre metadata")

    def set_custom(self, library_path: Path, record_id: str, label: str, value: str) -> None:
        raise AssertionError("resolve must not write Calibre metadata")

    def list_records(self, library_path: Path, stable_id_column: str | None = "bl_id") -> list[dict[str, Any]]:
        return []

    def export_format(
        self,
        library_path: Path,
        record_id: str,
        file_format: str,
        output_dir: Path,
    ) -> Path:
        result = output_dir / f"{record_id}.{file_format.lower()}"
        shutil.copyfile(self.source, result)
        return result


def make_catalog(tmp_path: Path) -> tuple[Database, Profile, str, str, Path, str]:
    library_path = tmp_path / "calibre"
    library_path.mkdir()
    profile = Profile("personal", uuid4(), "calibre", library_path)
    database = Database(tmp_path / "bookledger.sqlite3")
    database.initialize()
    edition_id = str(uuid4())
    representation_id = str(uuid4())
    source_path = library_path / "source.epub"
    source_path.write_bytes(b"source EPUB bytes")
    source_sha256 = hashlib.sha256(source_path.read_bytes()).hexdigest()
    with database.connect() as connection:
        connection.execute(
            "INSERT INTO libraries(id, profile_name, backend, location) VALUES (?, ?, ?, ?)",
            (str(profile.id), profile.name, profile.backend, str(library_path)),
        )
        connection.execute(
            "INSERT INTO editions(id, library_id, calibre_record_id, title, authors_json, languages_json, "
            "identifiers_json, tags_json, observed_at) VALUES (?, ?, '1', 'A book', ?, ?, '{}', '[]', "
            "'2026-03-01T00:00:00+00:00')",
            (edition_id, str(profile.id), json.dumps(["A. Writer"]), json.dumps(["eng"])),
        )
        connection.execute(
            "INSERT INTO representations(id, edition_id, format, sha256, size, locator, observed_at) "
            "VALUES (?, ?, 'EPUB', ?, ?, ?, '2026-03-01T00:00:00+00:00')",
            (representation_id, edition_id, source_sha256, source_path.stat().st_size, str(source_path)),
        )
    return database, profile, edition_id, representation_id, source_path, source_sha256


def artifact_service(tmp_path: Path) -> tuple[ArtifactService, Database, Profile, str, str, Path, str]:
    database, profile, edition_id, representation_id, source_path, source_sha256 = make_catalog(tmp_path)
    return (
        ArtifactService(database, profile),
        database,
        profile,
        edition_id,
        representation_id,
        source_path,
        source_sha256,
    )


def test_registers_multiple_voice_variants_and_manifest_metadata(tmp_path: Path) -> None:
    service, _, _, edition_id, representation_id, _, source_sha256 = artifact_service(tmp_path)
    manifest = tmp_path / "alignment.json"
    manifest.write_text('{"schema_version": 1}', encoding="utf-8")
    output = tmp_path / "audiobook.m4b"
    output.write_bytes(b"first voice")

    first = service.register(
        edition_id,
        representation_id,
        source_sha256,
        "audiobook",
        "ttsforge",
        output,
        producer_version="0.5.6",
        file_format="m4b",
        language="eng",
        voice="voice-a",
        alignment_manifest=manifest,
    )
    output.write_bytes(b"second voice")
    second = service.register(
        edition_id,
        representation_id,
        source_sha256,
        "audiobook",
        "ttsforge",
        output,
        file_format="m4b",
        language="eng",
        voice="voice-b",
    )

    assert first.id != second.id
    assert first.format == "M4B"
    assert first.sha256 == hashlib.sha256(b"first voice").hexdigest()
    assert first.size == len(b"first voice")
    assert first.metadata_json["voice"] == "voice-a"
    manifest_reference = first.metadata_json["alignment_manifest"]
    assert manifest_reference["uri"] == manifest.resolve().as_uri()
    assert manifest_reference["sha256"] == hashlib.sha256(manifest.read_bytes()).hexdigest()
    assert [item.metadata_json["voice"] for item in service.list(edition_id)] == ["voice-a", "voice-b"]


def test_rejects_non_local_artifact_uris(tmp_path: Path) -> None:
    service, _, _, edition_id, representation_id, _, source_sha256 = artifact_service(tmp_path)
    with pytest.raises(ConfigError, match="Only local filesystem paths"):
        service.register(
            edition_id,
            representation_id,
            source_sha256,
            "audiobook",
            "ttsforge",
            "https://example.invalid/book.m4b",
        )
    with pytest.raises(ConfigError, match="local machine"):
        service.register(
            edition_id,
            representation_id,
            source_sha256,
            "audiobook",
            "ttsforge",
            "file://remote-host/book.m4b",
        )


def test_registration_rejects_changed_source_and_hash_mismatch(tmp_path: Path) -> None:
    service, _, _, edition_id, representation_id, source_path, source_sha256 = artifact_service(tmp_path)
    output = tmp_path / "audiobook.m4b"
    output.write_bytes(b"output")
    with pytest.raises(ReviewRequiredError, match="recorded hash differs"):
        service.register(
            edition_id,
            representation_id,
            "0" * 64,
            "audiobook",
            "ttsforge",
            output,
        )

    source_path.write_bytes(b"changed source")
    with pytest.raises(ReviewRequiredError, match="changed since"):
        service.register(
            edition_id,
            representation_id,
            source_sha256,
            "audiobook",
            "ttsforge",
            output,
        )


def test_verify_marks_changed_source_stale_without_touching_output(tmp_path: Path) -> None:
    service, _, _, edition_id, representation_id, source_path, source_sha256 = artifact_service(tmp_path)
    output = tmp_path / "audiobook.m4b"
    original_output = b"finished audiobook"
    output.write_bytes(original_output)
    artifact = service.register(
        edition_id,
        representation_id,
        source_sha256,
        "audiobook",
        "ttsforge",
        output,
    )

    source_path.write_bytes(b"changed source bytes")
    result = service.verify(str(artifact.id))

    assert result.artifact.status == "stale"
    assert not result.source_current
    assert result.output_current
    assert output.read_bytes() == original_output
    assert service.list(edition_id)[0].status == "stale"


def test_verify_reports_changed_output_hash(tmp_path: Path) -> None:
    service, database, profile, edition_id, representation_id, _, source_sha256 = artifact_service(tmp_path)
    output = tmp_path / "audiobook.m4b"
    output.write_bytes(b"registered output")
    artifact = service.register(
        edition_id,
        representation_id,
        source_sha256,
        "audiobook",
        "ttsforge",
        output,
    )
    output.write_bytes(b"modified output")

    result = service.verify(str(artifact.id))

    assert result.artifact.status == "changed"
    assert result.source_current
    assert not result.output_current
    report = CurationService(database, profile).audit()
    assert any(item["code"] == "changed_artifact" for item in report["findings"])


def test_typed_library_facade_returns_dtos_and_does_not_initialize_storage_on_construction(tmp_path: Path) -> None:
    library_path = tmp_path / "calibre"
    library_path.mkdir()
    profile = Profile("personal", uuid4(), "calibre", library_path)
    config_path = tmp_path / "config.toml"
    database_path = tmp_path / "not-created.sqlite3"
    write_config(Config(config_path, "personal", {"personal": profile}, "personal"))

    library = Library(config_path, database_path=database_path)

    assert not database_path.exists()
    with pytest.raises(ConfigError, match="database is not initialized"):
        library.search()


def test_typed_library_search_get_resolve_and_register_artifact(tmp_path: Path) -> None:
    database, profile, edition_id, representation_id, source_path, source_sha256 = make_catalog(tmp_path)
    config_path = tmp_path / "config.toml"
    write_config(Config(config_path, "personal", {"personal": profile}, "personal"))
    library = Library(
        config_path,
        database_path=database.path,
        calibre=CopyingCalibre(source_path),
    )

    page = library.search("A book")
    edition = library.get(edition_id)
    resolved = library.resolve(edition_id, "epub", tmp_path / "resolved")
    output = tmp_path / "audiobook.m4b"
    output.write_bytes(b"rendered audiobook")
    artifact = library.register_artifact(
        edition_id,
        representation_id,
        source_sha256,
        "audiobook",
        "ttsforge",
        output,
        file_format="m4b",
        voice="voice-a",
    )

    assert page.total == 1
    assert page.items[0].id == edition.id
    assert resolved.representation_id == UUID(representation_id)
    assert resolved.path == (tmp_path / "resolved" / f"{edition_id}.epub").resolve()
    assert artifact.metadata_json["voice"] == "voice-a"
    assert library.verify_artifact(str(artifact.id)).artifact.status == "available"


def test_artifact_cli_register_and_verify_use_versioned_json(tmp_path: Path) -> None:
    database, profile, edition_id, representation_id, _, source_sha256 = make_catalog(tmp_path)
    config_path = tmp_path / "config.toml"
    write_config(Config(config_path, "personal", {"personal": profile}, "personal"))
    output = tmp_path / "audiobook.m4b"
    output.write_bytes(b"CLI-rendered audiobook")
    runner = CliRunner()

    registered = runner.invoke(
        app,
        [
            "--config",
            str(config_path),
            "--json",
            "artifacts",
            "register",
            edition_id,
            "--source-representation",
            representation_id,
            "--source-sha256",
            source_sha256,
            "--type",
            "audiobook",
            "--producer",
            "ttsforge",
            "--format",
            "m4b",
            "--voice",
            "voice-a",
            "--uri",
            str(output),
        ],
        env={"BOOKLEDGER_DATABASE": str(database.path)},
    )
    assert registered.exit_code == 0, registered.stdout
    registration = json.loads(registered.stdout)
    assert registration["schema_version"] == 1
    assert registration["data"]["metadata_json"]["voice"] == "voice-a"

    verified = runner.invoke(
        app,
        ["--config", str(config_path), "--json", "artifacts", "verify", registration["data"]["id"]],
        env={"BOOKLEDGER_DATABASE": str(database.path)},
    )
    assert verified.exit_code == 0, verified.stdout
    verification = json.loads(verified.stdout)
    assert verification["data"]["artifact"]["status"] == "available"
