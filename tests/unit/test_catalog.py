from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest

from bookledger.backends.calibre.cli import CustomColumn
from bookledger.catalog.enrollment import EnrollmentService
from bookledger.catalog.service import CatalogService
from bookledger.config import Profile
from bookledger.errors import BookledgerError, ReviewRequiredError
from bookledger.storage.db import Database


class FakeCalibre:
    def __init__(self, records: list[dict[str, Any]]) -> None:
        self.records = records
        self.columns: dict[str, CustomColumn] = {}
        if any(record.get("*bl_id") not in (None, "") for record in records):
            self.columns["bl_id"] = CustomColumn("bl_id", "Bookledger ID", "text", False)
        self.fail_after_add_column = False
        self.fail_after_set_custom = False

    def list_records(self, library_path: Path, stable_id_column: str | None = "bl_id") -> list[dict[str, Any]]:
        return self.records

    def custom_columns(self, library_path: Path) -> dict[str, CustomColumn]:
        return dict(self.columns)

    def add_custom_column(self, library_path: Path, label: str, name: str, datatype: str) -> None:
        self.columns[label] = CustomColumn(label, name, datatype, False)
        for record in self.records:
            record[f"*{label}"] = None
        if self.fail_after_add_column:
            self.fail_after_add_column = False
            raise BookledgerError("calibre_command_failed", "Injected failure after custom-column creation.")

    def set_custom(self, library_path: Path, record_id: str, label: str, value: str) -> None:
        record = next(item for item in self.records if str(item["id"]) == record_id)
        record[f"*{label}"] = value
        if self.fail_after_set_custom:
            self.fail_after_set_custom = False
            raise BookledgerError("calibre_command_failed", "Injected failure after custom metadata write.")

    def export_format(
        self,
        library_path: Path,
        record_id: str,
        file_format: str,
        output_dir: Path,
    ) -> Path:
        record = next(item for item in self.records if str(item["id"]) == record_id)
        source = next(
            Path(value)
            for value in record["formats"]
            if Path(value).suffix.casefold() == f".{file_format.casefold()}"
        )
        output_dir.mkdir(parents=True, exist_ok=True)
        destination = output_dir / f"export.{file_format.casefold()}"
        shutil.copyfile(source, destination)
        return destination

def make_service(
    tmp_path: Path,
    records: list[dict[str, Any]],
    preferred_formats: tuple[str, ...] = ("epub", "pdf", "mobi", "cbz"),
) -> tuple[CatalogService, FakeCalibre, Database, Path]:
    library_path = tmp_path / "calibre"
    library_path.mkdir(exist_ok=True)
    (library_path / "metadata.db").touch()
    database = Database(tmp_path / "bookledger.sqlite3")
    database.initialize()
    profile = Profile("personal", uuid4(), "calibre", library_path, preferred_formats=preferred_formats)
    calibre = FakeCalibre(records)
    return CatalogService(database, profile, calibre), calibre, database, library_path


def make_record(tmp_path: Path, edition_id: UUID | None = None, file_format: str = "epub") -> dict[str, Any]:
    (tmp_path / "calibre").mkdir(exist_ok=True)
    source = tmp_path / "calibre" / f"book.{file_format}"
    source.write_bytes(b"first version")
    return {
        "id": 17,
        "title": "Catalog Fixture",
        "authors": ["Test Author"],
        "languages": ["en"],
        "formats": [str(source)],
        "*bl_id": str(edition_id) if edition_id is not None else None,
    }


def test_scan_tracks_changed_bytes_and_tombstones(tmp_path: Path) -> None:
    edition_id = uuid4()
    record = make_record(tmp_path, edition_id)
    service, calibre, _, _ = make_service(tmp_path, [record])

    first_scan = service.scan()
    assert first_scan["records_seen"] == 1
    first = service.show(str(edition_id))
    original_hash = first["representations"][0]["sha256"]

    source = Path(record["formats"][0])
    source.write_bytes(b"changed version")
    with pytest.raises(BookledgerError, match="changed since the last scan"):
        service.resolve(str(edition_id), "epub", tmp_path / "resolved")

    service.scan()
    updated = service.show(str(edition_id))
    representations = updated["representations"]
    assert len(representations) == 2
    assert {item["sha256"] for item in representations} == {original_hash, service._sha256(source)[0]}
    assert sum(item["available"] for item in representations) == 1

    calibre.records = []
    missing = service.scan()
    assert missing["missing_records"] == 1
    tombstone = service.show(str(edition_id))
    assert tombstone["status"] == "missing"
    assert not any(item["available"] for item in tombstone["representations"])
    assert service.search(query="Catalog Fixture")["total"] == 1


def test_ambiguous_edition_prefix_is_rejected(tmp_path: Path) -> None:
    first_id = UUID("12345678-0000-0000-0000-000000000001")
    second_id = UUID("12345678-1111-1111-1111-111111111111")
    records = [
        {"id": 1, "title": "One", "formats": [], "*bl_id": str(first_id)},
        {"id": 2, "title": "Two", "formats": [], "*bl_id": str(second_id)},
    ]
    service, _, _, _ = make_service(tmp_path, records)
    service.scan()

    with pytest.raises(BookledgerError, match="ambiguous") as error:
        service.show("12345678")
    assert error.value.code == "ambiguous_id"


def test_expired_loan_blocks_resolve_and_fallback_is_explicit(tmp_path: Path) -> None:
    edition_id = uuid4()
    record = make_record(tmp_path, edition_id)
    service, _, database, _ = make_service(tmp_path, [record], preferred_formats=("epub", "pdf"))
    service.scan()

    with database.connect() as connection:
        connection.execute(
            "INSERT INTO sources(id, canonical_slug, display_name) VALUES (?, ?, ?)",
            ("source-1", "library", "Library"),
        )
        connection.execute(
            "INSERT INTO acquisitions(id, edition_id, source_id, ownership_kind, expires_at) "
            "VALUES (?, ?, ?, ?, ?)",
            ("acquisition-1", str(edition_id), "source-1", "loan", "2000-01-01T00:00:00+00:00"),
        )

    with pytest.raises(BookledgerError) as error:
        service.resolve(str(edition_id), "pdf", tmp_path / "resolved", allow_fallback=True)
    assert error.value.code == "access_expired"

    with database.connect() as connection:
        connection.execute(
            "UPDATE acquisitions SET expires_at=? WHERE id=?",
            ("2999-01-01T00:00:00+00:00", "acquisition-1"),
        )
    with pytest.raises(BookledgerError) as error:
        service.resolve(str(edition_id), "pdf", tmp_path / "resolved")
    assert error.value.code == "format_unavailable"

    resolved = service.resolve(str(edition_id), "pdf", tmp_path / "resolved", allow_fallback=True)
    assert resolved["format"] == "epub"
    assert resolved["sha256"] == service._sha256(Path(record["formats"][0]))[0]
    assert Path(resolved["path"]).is_file()



def test_enrollment_defaults_to_plan_and_journals_explicit_apply(tmp_path: Path) -> None:
    record = make_record(tmp_path)
    service, calibre, database, library_path = make_service(tmp_path, [record])
    enrollment = EnrollmentService(database, service.profile, calibre)

    plan = enrollment.plan()
    assert plan["column_action"] == "create"
    assert len(plan["actions"]) == 1
    assert "bl_id" not in calibre.columns

    applied = enrollment.apply()
    assert applied["status"] == "completed"
    assert calibre.records[0]["*bl_id"] == plan["actions"][0]["edition_id"]
    assert calibre.custom_columns(library_path)["bl_id"].datatype == "text"
    with database.connect() as connection:
        operation = connection.execute("SELECT state FROM operations WHERE kind='enroll'").fetchone()
        states = [row[0] for row in connection.execute("SELECT state FROM operation_steps ORDER BY ordinal")]
    assert operation["state"] == "completed"
    assert states == ["completed", "completed"]
    assert enrollment.apply()["status"] == "already_enrolled"


@pytest.mark.parametrize("failure_point", ["column", "metadata"])
def test_enrollment_reconciles_writes_completed_before_interruption(
    tmp_path: Path, failure_point: str
) -> None:
    record = make_record(tmp_path)
    service, calibre, database, _ = make_service(tmp_path, [record])
    enrollment = EnrollmentService(database, service.profile, calibre)
    if failure_point == "column":
        calibre.fail_after_add_column = True
    else:
        calibre.fail_after_set_custom = True

    with pytest.raises(BookledgerError, match="needs reconciliation") as error:
        enrollment.apply()
    assert error.value.code == "recovery_required"
    with database.connect() as connection:
        operation_id = connection.execute("SELECT id FROM operations WHERE kind='enroll'").fetchone()[0]
        state = connection.execute("SELECT state FROM operations WHERE id=?", (operation_id,)).fetchone()[0]
    assert state == "recovery_required"

    recovered = enrollment.recover(operation_id)
    assert recovered["status"] == "completed"
    assert calibre.records[0]["*bl_id"] is not None




def test_enrollment_recovery_stops_when_local_revision_changed(tmp_path: Path) -> None:
    record = make_record(tmp_path)
    service, calibre, database, _ = make_service(tmp_path, [record])
    enrollment = EnrollmentService(database, service.profile, calibre)
    calibre.fail_after_add_column = True
    with pytest.raises(BookledgerError, match="needs reconciliation"):
        enrollment.apply()
    edition_id = service.search(query="Catalog Fixture")["items"][0]["id"]
    with database.connect() as connection:
        operation_id = connection.execute("SELECT id FROM operations WHERE kind='enroll'").fetchone()[0]
        connection.execute("UPDATE editions SET revision=revision+1 WHERE id=?", (edition_id,))

    with pytest.raises(ReviewRequiredError, match="changed after the enrollment plan"):
        enrollment.recover(operation_id)
    assert calibre.records[0]["*bl_id"] is None

def test_enrollment_rejects_duplicate_uuid_mirrors_without_writes(tmp_path: Path) -> None:
    duplicate_id = str(uuid4())
    records = [
        {"id": 1, "title": "First", "formats": [], "*bl_id": duplicate_id},
        {"id": 2, "title": "Second", "formats": [], "*bl_id": duplicate_id},
    ]
    service, calibre, database, _ = make_service(tmp_path, records)
    enrollment = EnrollmentService(database, service.profile, calibre)

    with pytest.raises(ReviewRequiredError, match="share UUID"):
        enrollment.apply()
    assert [record["*bl_id"] for record in calibre.records] == [duplicate_id, duplicate_id]
    with database.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM operations WHERE kind='enroll'").fetchone()[0] == 0



def test_enrollment_rejects_incompatible_existing_column(tmp_path: Path) -> None:
    record = make_record(tmp_path)
    service, calibre, database, _ = make_service(tmp_path, [record])
    calibre.columns["bl_id"] = CustomColumn("bl_id", "Existing field", "int", False)
    enrollment = EnrollmentService(database, service.profile, calibre)

    with pytest.raises(ReviewRequiredError, match="requires a single-value text column"):
        enrollment.plan()
    assert calibre.columns["bl_id"].datatype == "int"
    assert not calibre.records[0]["*bl_id"]
