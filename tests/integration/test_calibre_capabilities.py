"""Disposable-library capability checks for the Calibre CLI adapter."""

from __future__ import annotations

import hashlib
import json
import shutil
import struct
import subprocess
import zlib
from pathlib import Path
from uuid import uuid4
from zipfile import ZIP_STORED, ZipFile

import pytest
from typer.testing import CliRunner

from bookledger.backends.calibre.cli import CalibreCLI
from bookledger.cli import app
from bookledger.config import Config, add_profile
from bookledger.errors import BookledgerError
from bookledger.imports import FileScanner
from bookledger.storage.db import Database

CALIBREDB = shutil.which("calibredb")
EBOOK_CONVERT = shutil.which("ebook-convert")


def run_calibre(library: Path, *args: str) -> str:
    assert CALIBREDB is not None
    result = subprocess.run(
        [CALIBREDB, "--with-library", str(library), *args],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
    )
    return result.stdout.strip()


def make_epub(path: Path) -> None:
    container = """<?xml version='1.0' encoding='UTF-8'?>
<container version='1.0' xmlns='urn:oasis:names:tc:opendocument:xmlns:container'>
  <rootfiles><rootfile full-path='OEBPS/content.opf' media-type='application/oebps-package+xml'/></rootfiles>
</container>"""
    package = """<?xml version='1.0' encoding='UTF-8'?>
<package xmlns='http://www.idpf.org/2007/opf' version='2.0' unique-identifier='book-id'>
  <metadata xmlns:dc='http://purl.org/dc/elements/1.1/'>
    <dc:identifier id='book-id'>urn:uuid:77be438c-2be6-47c6-8ca0-cf498ff230c2</dc:identifier>
    <dc:title>Calibre Capability Fixture</dc:title>
    <dc:creator>Bookledger Test Author</dc:creator>
    <dc:language>en</dc:language>
  </metadata>
  <manifest><item id='chapter' href='chapter.xhtml' media-type='application/xhtml+xml'/></manifest>
  <spine><itemref idref='chapter'/></spine>
</package>"""
    chapter = """<?xml version='1.0' encoding='UTF-8'?>
<html xmlns='http://www.w3.org/1999/xhtml'><head><title>Fixture</title></head>
<body><h1>Calibre Capability Fixture</h1><p>Original test text.</p></body></html>"""
    with ZipFile(path, "w") as archive:
        archive.writestr("mimetype", "application/epub+zip", compress_type=ZIP_STORED)
        archive.writestr("META-INF/container.xml", container)
        archive.writestr("OEBPS/content.opf", package)
        archive.writestr("OEBPS/chapter.xhtml", chapter)


def png_pixel() -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)

    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">2I5B", 1, 1, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(b"\x00\x00\x00\x00"))
        + chunk(b"IEND", b"")
    )


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def test_disposable_library_roundtrip(tmp_path: Path) -> None:
    if CALIBREDB is None or EBOOK_CONVERT is None:
        pytest.skip("real Calibre integration requires calibredb and ebook-convert")
    library = tmp_path / "calibre-library"
    source = tmp_path / "fixture.epub"
    pdf = tmp_path / "fixture.pdf"
    mobi = tmp_path / "fixture.mobi"
    cbz = tmp_path / "fixture.cbz"
    export_dir = tmp_path / "export"
    make_epub(source)

    subprocess.run(
        [EBOOK_CONVERT, str(source), str(pdf)],
        check=True,
        capture_output=True,
        text=True,
        timeout=120,
    )
    subprocess.run(
        [EBOOK_CONVERT, str(source), str(mobi)],
        check=True,
        capture_output=True,
        text=True,
        timeout=120,
    )
    with ZipFile(cbz, "w") as archive:
        archive.writestr(
            "ComicInfo.xml",
            "<ComicInfo><Title>Calibre Capability Fixture</Title><Writer>Bookledger Test Author</Writer><LanguageISO>eng</LanguageISO></ComicInfo>",
        )
        archive.writestr("page.png", png_pixel())


    extracted = FileScanner(CalibreCLI(CALIBREDB)).scan(tmp_path)
    extracted_by_suffix = {Path(item.path).suffix.casefold(): item for item in extracted}
    assert set(extracted_by_suffix) == {".epub", ".pdf", ".mobi", ".cbz"}
    assert all(item.action == "candidate" for item in extracted_by_suffix.values())
    assert {item.metadata["title"] for item in extracted_by_suffix.values()} == {
        "Calibre Capability Fixture"
    }
    assert all(item.metadata.get("authors") for item in extracted_by_suffix.values())
    run_calibre(library, "add_custom_column", "bl_id", "Bookledger ID", "text")
    run_calibre(library, "add", "--title", "Calibre Capability Fixture", "--authors", "Bookledger Test Author", str(source))
    rows = json.loads(
        run_calibre(
            library,
            "list",
            "--fields",
            "title,authors,languages,formats",
            "--for-machine",
        )
    )
    assert len(rows) == 1
    assert rows[0]["title"] == "Calibre Capability Fixture"
    book_id = str(rows[0]["id"])

    for representation in (pdf, mobi, cbz):
        run_calibre(library, "add_format", "--dont-replace", book_id, str(representation))

    edition_id = str(uuid4())
    run_calibre(library, "set_custom", "bl_id", book_id, edition_id)
    rows = json.loads(
        run_calibre(
            library,
            "list",
            "--fields",
            "title,authors,languages,formats,*bl_id",
            "--for-machine",
        )
    )
    assert len(rows) == 1
    assert rows[0]["*bl_id"] == edition_id
    assert {Path(item).suffix[1:].upper() for item in rows[0]["formats"]} == {"EPUB", "PDF", "MOBI", "CBZ"}
    assert run_calibre(library, "search", 'title:"Calibre Capability Fixture"') == book_id

    export_dir.mkdir()
    run_calibre(
        library,
        "export",
        book_id,
        "--to-dir",
        str(export_dir),
        "--formats",
        "EPUB",
        "--dont-update-metadata",
        "--dont-write-opf",
        "--dont-save-cover",
        "--dont-save-extra-files",
    )
    exported = list(export_dir.rglob("*.epub"))
    assert len(exported) == 1
    assert sha256(exported[0]) == sha256(source)


    config = add_profile(
        Config(tmp_path / "bookledger.toml", None, {}, None),
        "personal",
        library,
        activate=True,
    )
    assert config.profile is not None
    database_path = tmp_path / "bookledger.sqlite3"
    Database(database_path).initialize()
    calibre_db_sha = sha256(library / "metadata.db")
    cli = CliRunner()
    scanned = cli.invoke(
        app,
        ["--config", str(config.path), "--json", "scan"],
        env={"BOOKLEDGER_DATABASE": str(database_path)},
    )
    assert scanned.exit_code == 0, scanned.stdout + scanned.stderr
    scan_data = json.loads(scanned.stdout)["data"]
    assert scan_data["records_seen"] == 1
    assert scan_data["representations_seen"] == 4

    searched = cli.invoke(
        app,
        ["--config", str(config.path), "--json", "search", "--query", "Capability Fixture", "--format", "epub"],
        env={"BOOKLEDGER_DATABASE": str(database_path)},
    )
    assert searched.exit_code == 0, searched.stdout + searched.stderr
    search_data = json.loads(searched.stdout)["data"]
    assert search_data["total"] == 1
    assert search_data["items"][0]["id"] == edition_id

    shown = cli.invoke(
        app,
        ["--config", str(config.path), "--json", "show", edition_id[:8]],
        env={"BOOKLEDGER_DATABASE": str(database_path)},
    )
    assert shown.exit_code == 0, shown.stdout + shown.stderr
    assert json.loads(shown.stdout)["data"]["title"] == "Calibre Capability Fixture"

    resolved = cli.invoke(
        app,
        ["--config", str(config.path), "--json", "resolve", edition_id, "--format", "epub", "--output-dir", str(tmp_path / "resolved")],
        env={"BOOKLEDGER_DATABASE": str(database_path)},
    )
    assert resolved.exit_code == 0, resolved.stdout + resolved.stderr
    resolved_path = Path(json.loads(resolved.stdout)["data"]["path"])
    assert sha256(resolved_path) == sha256(source)
    assert sha256(library / "metadata.db") == calibre_db_sha
    doctor = CliRunner().invoke(
        app,
        ["--config", str(config.path), "--json", "doctor"],
        env={"BOOKLEDGER_DATABASE": str(tmp_path / "bookledger.sqlite3")},
    )
    assert doctor.exit_code == 0
    checks = {item["name"]: item["status"] for item in json.loads(doctor.stdout)["data"]["checks"]}
    assert checks["library_access"] == "ok"
    assert checks["custom_columns"] == "ok"

def test_import_plan_apply_adds_confirmed_multiformat_edition_once(tmp_path: Path) -> None:
    if CALIBREDB is None or EBOOK_CONVERT is None:
        pytest.skip("real Calibre integration requires calibredb and ebook-convert")
    library = tmp_path / "calibre-library"
    sources = tmp_path / "sources"
    sources.mkdir()
    epub = sources / "fixture.epub"
    pdf = sources / "fixture.pdf"
    mobi = sources / "fixture.mobi"
    make_epub(epub)
    for output in (pdf, mobi):
        subprocess.run(
            [EBOOK_CONVERT, str(epub), str(output)],
            check=True,
            capture_output=True,
            text=True,
            timeout=120,
        )
    run_calibre(library, "add_custom_column", "bl_id", "Bookledger ID", "text")
    config = add_profile(
        Config(tmp_path / "bookledger.toml", None, {}, None),
        "personal",
        library,
        activate=True,
    )
    assert config.profile is not None
    database_path = tmp_path / "bookledger.sqlite3"
    Database(database_path).initialize()
    runner = CliRunner()
    env = {"BOOKLEDGER_DATABASE": str(database_path)}
    planned = runner.invoke(
        app,
        [
            "--config",
            str(config.path),
            "--json",
            "import",
            str(sources),
            "--source",
            "sample-store",
            "--collection",
            "bundle-2025-01",
            "--ownership",
            "owned",
        ],
        env=env,
    )
    assert planned.exit_code == 0, planned.stdout + planned.stderr
    plan = json.loads(planned.stdout)["data"]
    assert len(plan["groups"]) == 1
    group = plan["groups"][0]
    assert group["requires_review"] is True
    assert not group["candidate_edition_ids"]
    applied = runner.invoke(
        app,
        [
            "--config",
            str(config.path),
            "--json",
            "plan",
            "apply",
            plan["plan_id"],
            "--confirm-group",
            group["id"],
        ],
        env=env,
    )
    assert applied.exit_code == 0, applied.stdout + applied.stderr
    result = json.loads(applied.stdout)["data"]
    for item in plan["items"]:
        source_path = Path(item["path"])
        assert source_path.is_file()
        assert sha256(source_path) == item["sha256"]
    assert result["status"] == "completed"
    assert result["applied"] == 4
    with Database(database_path).connect() as connection:
        editions = connection.execute("SELECT id, calibre_record_id FROM editions WHERE status='active'").fetchall()
        assert len(editions) == 1
        edition_id = str(editions[0]["id"])
        formats = {
            str(row["format"])
            for row in connection.execute(
                "SELECT format FROM representations WHERE edition_id=? AND available=1", (edition_id,)
            ).fetchall()
        }
        assert formats == {"EPUB", "PDF", "MOBI"}
        acquisitions = connection.execute("SELECT id FROM acquisitions WHERE edition_id=?", (edition_id,)).fetchall()
        assert len(acquisitions) == 1
        linked = connection.execute(
            "SELECT COUNT(*) FROM acquisition_representations WHERE acquisition_id=?", (acquisitions[0]["id"],)
        ).fetchone()[0]
        assert linked == 3
    calibre_records = CalibreCLI(CALIBREDB).list_records(library, "bl_id")
    assert len(calibre_records) == 1
    assert str(calibre_records[0]["*bl_id"]) == edition_id
    acquisitions = runner.invoke(
        app,
        ["--config", str(config.path), "--json", "acquisitions", "list", "--edition", edition_id],
        env=env,
    )
    assert acquisitions.exit_code == 0, acquisitions.stdout + acquisitions.stderr
    listed_acquisitions = json.loads(acquisitions.stdout)["data"]["items"]
    assert len(listed_acquisitions) == 1
    assert {item["format"] for item in listed_acquisitions[0]["representations"]} == {"EPUB", "PDF", "MOBI"}


def test_import_recovery_observes_add_without_duplicating_the_book(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    if CALIBREDB is None:
        pytest.skip("real Calibre integration requires calibredb")
    library = tmp_path / "calibre-library"
    sources = tmp_path / "sources"
    sources.mkdir()
    epub = sources / "fixture.epub"
    make_epub(epub)
    run_calibre(library, "add_custom_column", "bl_id", "Bookledger ID", "text")
    config = add_profile(
        Config(tmp_path / "bookledger.toml", None, {}, None),
        "personal",
        library,
        activate=True,
    )
    assert config.profile is not None
    database_path = tmp_path / "bookledger.sqlite3"
    Database(database_path).initialize()
    runner = CliRunner()
    env = {"BOOKLEDGER_DATABASE": str(database_path)}
    planned = runner.invoke(
        app,
        ["--config", str(config.path), "--json", "import", str(sources), "--source", "sample-store", "--ownership", "owned"],
        env=env,
    )
    assert planned.exit_code == 0, planned.stdout + planned.stderr
    plan = json.loads(planned.stdout)["data"]
    assert plan["items"][0]["action"] == "add_edition"
    original_add = CalibreCLI.add_book

    def add_then_interrupt(self: CalibreCLI, library_path: Path, path: Path, metadata: dict[str, object]) -> str:
        original_add(self, library_path, path, metadata)
        raise BookledgerError("simulated_interrupt", "test interruption after Calibre add")

    monkeypatch.setattr(CalibreCLI, "add_book", add_then_interrupt)
    interrupted = runner.invoke(
        app,
        ["--config", str(config.path), "--json", "plan", "apply", plan["plan_id"]],
        env=env,
    )
    assert interrupted.exit_code == 4, interrupted.stdout + interrupted.stderr
    monkeypatch.setattr(CalibreCLI, "add_book", original_add)
    with Database(database_path).connect() as connection:
        operation = connection.execute("SELECT id FROM operations WHERE kind='import'").fetchone()
        assert operation is not None
        operation_id = str(operation["id"])
    operation_list = runner.invoke(app, ["--config", str(config.path), "--json", "operations", "list"], env=env)
    assert operation_list.exit_code == 0, operation_list.stdout + operation_list.stderr
    assert any(item["id"] == operation_id for item in json.loads(operation_list.stdout)["data"]["items"])
    shown = runner.invoke(app, ["--config", str(config.path), "--json", "operations", "show", operation_id], env=env)
    assert shown.exit_code == 0, shown.stdout + shown.stderr
    assert json.loads(shown.stdout)["data"]["state"] == "recovery_required"
    recovered = runner.invoke(app, ["--config", str(config.path), "--json", "operations", "recover", operation_id], env=env)
    assert recovered.exit_code == 0, recovered.stdout + recovered.stderr
    assert json.loads(recovered.stdout)["data"]["status"] == "completed"
    records = CalibreCLI(CALIBREDB).list_records(library, "bl_id")
    assert len(records) == 1
    assert records[0]["*bl_id"] == plan["items"][0]["target_edition_id"]




def test_calibredb_list_initializes_an_empty_library_path(tmp_path: Path) -> None:
    if CALIBREDB is None:
        pytest.skip("real Calibre integration requires calibredb")
    library = tmp_path / "empty-library"
    library.mkdir()
    result = subprocess.run(
        [CALIBREDB, "--with-library", str(library), "list", "--for-machine"],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert json.loads(result.stdout) == []
    assert (library / "metadata.db").is_file()



def test_explicit_enrollment_creates_and_populates_stable_id_column(tmp_path: Path) -> None:
    if CALIBREDB is None:
        pytest.skip("real Calibre integration requires calibredb")
    library = tmp_path / "calibre-library"
    source = tmp_path / "enrollment.epub"
    make_epub(source)
    run_calibre(library, "add", "--title", "Enrollment Fixture", "--authors", "Bookledger Test Author", str(source))
    assert "bl_id" not in run_calibre(library, "custom_columns", "--details")
    metadata_hash = sha256(library / "metadata.db")

    config = add_profile(
        Config(tmp_path / "bookledger.toml", None, {}, None),
        "personal",
        library,
        activate=True,
    )
    database_path = tmp_path / "bookledger.sqlite3"
    Database(database_path).initialize()
    cli = CliRunner()
    preview = cli.invoke(
        app,
        ["--config", str(config.path), "--json", "enroll"],
        env={"BOOKLEDGER_DATABASE": str(database_path)},
    )
    assert preview.exit_code == 0, preview.stdout + preview.stderr
    plan = json.loads(preview.stdout)["data"]
    assert plan["column_action"] == "create"
    assert len(plan["actions"]) == 1
    assert sha256(library / "metadata.db") == metadata_hash

    applied = cli.invoke(
        app,
        ["--config", str(config.path), "--json", "enroll", "--apply"],
        env={"BOOKLEDGER_DATABASE": str(database_path)},
    )
    assert applied.exit_code == 0, applied.stdout + applied.stderr
    result = json.loads(applied.stdout)["data"]
    assert result["status"] == "completed"
    assert result["applied"] == 2
    records = json.loads(run_calibre(library, "list", "--fields", "title,authors,languages,*bl_id", "--for-machine"))
    assert records[0]["*bl_id"] == plan["actions"][0]["edition_id"]
    assert "bl_id" in run_calibre(library, "custom_columns", "--details")

    repeated = cli.invoke(
        app,
        ["--config", str(config.path), "--json", "enroll", "--apply"],
        env={"BOOKLEDGER_DATABASE": str(database_path)},
    )
    assert repeated.exit_code == 0, repeated.stdout + repeated.stderr
    assert json.loads(repeated.stdout)["data"]["status"] == "already_enrolled"
    with Database(database_path).connect() as connection:
        assert connection.execute("SELECT state FROM operations WHERE kind='enroll'").fetchone()[0] == "completed"
