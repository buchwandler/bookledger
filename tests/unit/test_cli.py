from __future__ import annotations

import json
from pathlib import Path
from zipfile import ZipFile

import pytest
from typer.testing import CliRunner

from bookledger.cli import app

runner = CliRunner()




def write_epub(path: Path) -> None:
    container = (
        "<container xmlns='urn:oasis:names:tc:opendocument:xmlns:container'>"
        "<rootfiles><rootfile full-path='book.opf'/></rootfiles></container>"
    )
    package = (
        "<package xmlns:dc='http://purl.org/dc/elements/1.1/'><metadata>"
        "<dc:title>CLI Import Fixture</dc:title><dc:creator>Test Author</dc:creator>"
        "<dc:language>eng</dc:language></metadata></package>"
    )
    with ZipFile(path, "w") as archive:
        archive.writestr("META-INF/container.xml", container)
        archive.writestr("book.opf", package)

def test_json_envelope_for_version() -> None:
    result = runner.invoke(app, ["--json", "version"])
    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload["schema_version"] == 1
    assert payload["command"] == "version"
    assert "version" in payload["data"]
    assert payload["warnings"] == []


def test_unknown_profile_error_has_json_code(tmp_path: Path) -> None:
    config = tmp_path / "config.toml"
    config.write_text('schema_version = 1\nactive_profile = "missing"\n', encoding="utf-8")
    result = runner.invoke(app, ["--config", str(config), "--json", "profiles", "list"])
    assert result.exit_code == 5
    payload = json.loads(result.stdout)
    assert payload["error"]["code"] == "not_found"
    assert "not configured" in payload["error"]["message"]


def test_doctor_without_profile_is_catalog_only_diagnostic(tmp_path: Path) -> None:
    config = tmp_path / "config.toml"
    result = runner.invoke(
        app,
        ["--config", str(config), "--json", "doctor"],
        env={"BOOKLEDGER_DATABASE": str(tmp_path / "database.sqlite3")},
    )
    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload["data"]["status"] == "degraded"
    assert any("No profile" in warning for warning in payload["warnings"])



def test_init_and_doctor_do_not_initialize_calibre_library(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = tmp_path / "empty-library"
    library.mkdir()
    config = tmp_path / "config.toml"
    database = tmp_path / "data.sqlite3"
    result = runner.invoke(
        app,
        ["--config", str(config), "--json", "init", "--library", str(library)],
        env={"BOOKLEDGER_DATABASE": str(database)},
    )
    assert result.exit_code == 0
    assert config.is_file()
    assert database.is_file()
    assert not (library / "metadata.db").exists()

    monkeypatch.setattr("bookledger.cli.shutil.which", lambda _: None)
    doctor = runner.invoke(
        app,
        ["--config", str(config), "--json", "doctor"],
        env={"BOOKLEDGER_DATABASE": str(database)},
    )
    assert doctor.exit_code == 0
    payload = json.loads(doctor.stdout)
    assert any("probes were skipped" in warning for warning in payload["warnings"])
    assert any("Calibre CLI not found" in warning for warning in payload["warnings"])
    assert not (library / "metadata.db").exists()



def test_import_command_saves_and_shows_plan_without_touching_calibre(tmp_path: Path) -> None:
    library = tmp_path / "empty-library"
    library.mkdir()
    config = tmp_path / "config.toml"
    database = tmp_path / "bookledger.sqlite3"
    initialized = runner.invoke(
        app,
        ["--config", str(config), "--json", "init", "--library", str(library)],
        env={"BOOKLEDGER_DATABASE": str(database)},
    )
    assert initialized.exit_code == 0, initialized.stdout + initialized.stderr

    source = tmp_path / "cli-import.epub"
    write_epub(source)
    imported = runner.invoke(
        app,
        [
            "--config",
            str(config),
            "--json",
            "import",
            str(source),
            "--source",
            "store",
            "--ownership",
            "purchased",
        ],
        env={"BOOKLEDGER_DATABASE": str(database)},
    )
    assert imported.exit_code == 0, imported.stdout + imported.stderr
    plan = json.loads(imported.stdout)["data"]
    assert plan["items"][0]["action"] == "add_edition"

    shown = runner.invoke(
        app,
        ["--config", str(config), "--json", "plan", "show", plan["plan_id"][:8]],
        env={"BOOKLEDGER_DATABASE": str(database)},
    )
    assert shown.exit_code == 0, shown.stdout + shown.stderr
    assert json.loads(shown.stdout)["data"] == plan

    rejected = runner.invoke(
        app,
        ["--config", str(config), "--json", "plan", "apply", plan["plan_id"]],
        env={"BOOKLEDGER_DATABASE": str(database)},
    )
    assert rejected.exit_code != 0
    assert json.loads(rejected.stdout)["error"]["code"] == "calibre_library_missing"
    assert not (library / "metadata.db").exists()



def test_provenance_and_operations_commands_are_wired(tmp_path: Path) -> None:
    library = tmp_path / "library"
    library.mkdir()
    config = tmp_path / "config.toml"
    database = tmp_path / "bookledger.sqlite3"
    initialized = runner.invoke(
        app,
        ["--config", str(config), "--json", "init", "--library", str(library)],
        env={"BOOKLEDGER_DATABASE": str(database)},
    )
    assert initialized.exit_code == 0, initialized.stdout + initialized.stderr
    source = runner.invoke(
        app,
        ["--config", str(config), "--json", "sources", "add", "store", "--name", "Example Store"],
        env={"BOOKLEDGER_DATABASE": str(database)},
    )
    assert source.exit_code == 0, source.stdout + source.stderr
    assert json.loads(source.stdout)["data"]["canonical_slug"] == "store"
    collection = runner.invoke(
        app,
        ["--config", str(config), "--json", "collections", "add", "store", "Spring Bundle", "--reference", "bundle-1"],
        env={"BOOKLEDGER_DATABASE": str(database)},
    )
    assert collection.exit_code == 0, collection.stdout + collection.stderr
    listed = runner.invoke(
        app,
        ["--config", str(config), "--json", "collections", "list", "--source", "store"],
        env={"BOOKLEDGER_DATABASE": str(database)},
    )
    assert listed.exit_code == 0, listed.stdout + listed.stderr
    assert json.loads(listed.stdout)["data"]["items"][0]["name"] == "Spring Bundle"
    operations = runner.invoke(
        app,
        ["--config", str(config), "--json", "operations", "list"],
        env={"BOOKLEDGER_DATABASE": str(database)},
    )
    assert operations.exit_code == 0, operations.stdout + operations.stderr
    assert json.loads(operations.stdout)["data"]["items"] == []



def test_curation_commands_are_wired_for_an_empty_local_catalog(tmp_path: Path) -> None:
    library = tmp_path / "library"
    library.mkdir()
    config = tmp_path / "config.toml"
    database = tmp_path / "bookledger.sqlite3"
    initialized = runner.invoke(
        app,
        ["--config", str(config), "--json", "init", "--library", str(library)],
        env={"BOOKLEDGER_DATABASE": str(database)},
    )
    assert initialized.exit_code == 0, initialized.stdout + initialized.stderr

    for command in (
        ["classify"],
        ["duplicates"],
        ["review", "list"],
        ["audit"],
        ["stats"],
        ["reading", "list"],
    ):
        result = runner.invoke(
            app,
            ["--config", str(config), "--json", *command],
            env={"BOOKLEDGER_DATABASE": str(database)},
        )
        assert result.exit_code == 0, result.stdout + result.stderr
        assert json.loads(result.stdout)["schema_version"] == 1
