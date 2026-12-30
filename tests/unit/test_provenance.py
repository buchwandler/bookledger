from __future__ import annotations

from pathlib import Path
from uuid import uuid4

import pytest

from bookledger.config import Profile
from bookledger.errors import ConfigError, ReviewRequiredError
from bookledger.provenance import ProvenanceService
from bookledger.storage.db import Database


def setup(tmp_path: Path) -> tuple[Database, Profile, str]:
    database = Database(tmp_path / "bookledger.sqlite3")
    database.initialize()
    profile = Profile("test", uuid4(), "calibre", tmp_path / "calibre-library")
    edition_id = str(uuid4())
    with database.connect() as connection:
        connection.execute(
            "INSERT INTO libraries(id, profile_name, backend, location) VALUES (?, ?, ?, ?)",
            (str(profile.id), profile.name, profile.backend, str(profile.library_path)),
        )
        connection.execute(
            "INSERT INTO editions(id, library_id, title, observed_at) VALUES (?, ?, ?, ?)",
            (edition_id, str(profile.id), "Provenance Fixture", "2026-01-01T00:00:00+00:00"),
        )
        for file_format in ("EPUB", "PDF"):
            connection.execute(
                "INSERT INTO representations(id, edition_id, format, sha256, size, locator, observed_at, available) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 1)",
                (
                    str(uuid4()),
                    edition_id,
                    file_format,
                    f"{file_format.lower()}-hash",
                    42,
                    f"/tmp/{file_format.lower()}",
                    "2026-01-01T00:00:00+00:00",
                ),
            )
    return database, profile, edition_id


def test_sources_collections_and_acquisitions_preserve_explicit_events(tmp_path: Path) -> None:
    database, profile, edition_id = setup(tmp_path)
    service = ProvenanceService(database, profile)
    source = service.add_source("Example-Store", "Example Store", "https://example.test/ebooks")
    assert source["canonical_slug"] == "example-store"
    assert service.add_source("example-store", "Example Store", "https://example.test/ebooks")["created"] is False
    collection = service.add_collection("example-store", "Spring Bundle", "bundle-2026-03")
    assert collection["created"] is True
    service.add_collection("example-store", "Spring Bundle", "bundle-2026-03", "2026-03-01T12:00:00+02:00")

    first = service.add_acquisition(
        edition_id,
        "example-store",
        "borrowed",
        "Spring Bundle",
        acquired_at="2026-03-01T10:00:00+00:00",
        expires_at="2026-04-01T10:00:00+00:00",
        external_reference="order-101",
    )
    repeated = service.add_acquisition(
        edition_id,
        "example-store",
        "borrowed",
        "Spring Bundle",
        acquired_at="2026-03-01T10:00:00+00:00",
        expires_at="2026-04-01T10:00:00+00:00",
        external_reference="order-101",
    )
    distinct = service.add_acquisition(
        edition_id,
        "example-store",
        "borrowed",
        "Spring Bundle",
        external_reference="order-102",
        formats=["PDF"],
    )
    assert first["created"] is True
    assert repeated["created"] is False
    assert repeated["id"] == first["id"]
    assert distinct["created"] is True
    assert distinct["id"] != first["id"]
    borrowed = next(item for item in service.list_acquisitions(edition_id) if item["external_reference"] == "order-101")
    assert borrowed["expires_at"] == "2026-04-01T10:00:00+00:00"
    assert service.show_collection(str(collection["id"]))["source_slug"] == "example-store"
    assert service.list_sources()[0]["display_name"] == "Example Store"
    assert len(service.list_collections("example-store")) == 1
    with database.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM acquisitions").fetchone()[0] == 2
        assert connection.execute("SELECT COUNT(*) FROM acquisition_representations").fetchone()[0] == 3


def test_provenance_rejects_timezone_free_dates_and_conflicting_references(tmp_path: Path) -> None:
    database, profile, edition_id = setup(tmp_path)
    service = ProvenanceService(database, profile)
    service.add_source("store", "Store")
    with pytest.raises(ConfigError, match="timezone"):
        service.add_acquisition(edition_id, "store", "owned", acquired_at="2026-01-01T00:00:00")
    service.add_acquisition(edition_id, "store", "owned", external_reference="order-1")
    with pytest.raises(ReviewRequiredError, match="conflicting provenance"):
        service.add_acquisition(edition_id, "store", "borrowed", external_reference="order-1")
