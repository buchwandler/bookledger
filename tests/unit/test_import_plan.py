from __future__ import annotations

import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4
from zipfile import ZIP_STORED, ZipFile

import pytest

from bookledger.config import Profile
from bookledger.errors import ConfigError, ReviewRequiredError
from bookledger.import_plan import ImportPlanService
from bookledger.storage.db import Database


def make_epub(path: Path, title: str = "Plan Fixture", language: str = "eng", identifier: str = "9780000000000") -> None:
    container = (
        "<container xmlns='urn:oasis:names:tc:opendocument:xmlns:container'>"
        "<rootfiles><rootfile full-path='OEBPS/content.opf'/></rootfiles></container>"
    )
    package = (
        "<package xmlns:dc='http://purl.org/dc/elements/1.1/' "
        "xmlns:opf='http://www.idpf.org/2007/opf'><metadata>"
        f"<dc:title>{title}</dc:title><dc:creator>Plan Author</dc:creator>"
        f"<dc:language>{language}</dc:language><dc:identifier opf:scheme='ISBN'>{identifier}</dc:identifier>"
        "</metadata></package>"
    )
    with ZipFile(path, "w") as archive:
        archive.writestr("mimetype", "application/epub+zip", compress_type=ZIP_STORED)
        archive.writestr("META-INF/container.xml", container)
        archive.writestr("OEBPS/content.opf", package)


def setup(tmp_path: Path) -> tuple[Database, Profile, ImportPlanService]:
    library = tmp_path / "calibre-library"
    library.mkdir()
    profile = Profile("test", uuid4(), "calibre", library)
    database = Database(tmp_path / "bookledger.sqlite3")
    database.initialize()
    return database, profile, ImportPlanService(database, profile)


def test_import_kind_uses_configured_taxonomy_and_rejects_unknown_values(tmp_path: Path) -> None:
    database, _, service = setup(tmp_path)
    source = tmp_path / "taxonomy.epub"
    make_epub(source)

    plan = service.create(source, kind="MANGA")
    assert plan["kind"] == "manga"
    with pytest.raises(ConfigError, match="Unknown classification kind"):
        service.create(source, kind="mystery")


def test_create_and_show_persists_immutable_evidence_without_touching_calibre(tmp_path: Path) -> None:
    database, profile, service = setup(tmp_path)
    source_dir = tmp_path / "Unicode bundle"
    source_dir.mkdir()
    make_epub(source_dir / "Ä book.epub")
    (source_dir / "readme.txt").write_text("ignored", encoding="utf-8")

    plan = service.create(
        source_dir,
        source="HumbleBundle",
        collection="Python Bundle 2026",
        ownership_kind="purchased",
        kind="textbook",
    )

    assert plan["source_slug"] == "humblebundle"
    assert plan["collection_name"] == "Python Bundle 2026"
    assert plan["ownership_kind"] == "purchased"
    assert plan["kind"] == "textbook"
    assert {item["relative_path"]: item["action"] for item in plan["items"]} == {
        "Ä book.epub": "add_edition",
        "readme.txt": "unsupported",
    }
    epub_item = next(item for item in plan["items"] if item["relative_path"] == "Ä book.epub")
    assert epub_item["metadata"]["title"] == "Plan Fixture"
    assert epub_item["scanner_action"] == "candidate"
    assert service.show(plan["plan_id"]) == plan
    assert not (profile.library_path / "metadata.db").exists()
    with database.connect() as connection:
        row = connection.execute("SELECT digest, status FROM import_plans WHERE id = ?", (plan["plan_id"],)).fetchone()
        assert row["digest"] == plan["digest"]
        assert row["status"] == "planned"
        assert connection.execute("SELECT COUNT(*) FROM import_plan_items WHERE plan_id = ?", (plan["plan_id"],)).fetchone()[0] == 2


def test_exact_representation_records_acquisition_and_changed_format_needs_review(tmp_path: Path) -> None:
    database, profile, service = setup(tmp_path)
    existing = tmp_path / "existing.epub"
    make_epub(existing)
    digest = hashlib.sha256(existing.read_bytes()).hexdigest()
    edition_id = str(uuid4())
    with database.connect() as connection:
        connection.execute(
            "INSERT INTO libraries(id, profile_name, backend, location) VALUES (?, ?, ?, ?)",
            (str(profile.id), profile.name, profile.backend, str(profile.library_path)),
        )
        connection.execute(
            "INSERT INTO editions(id, library_id, title, authors_json, languages_json, identifiers_json, revision, observed_at) "
            "VALUES (?, ?, ?, ?, ?, ?, 0, '2026-01-01T00:00:00+00:00')",
            (
                edition_id,
                str(profile.id),
                "Plan Fixture",
                json.dumps(["Plan Author"]),
                json.dumps(["eng"]),
                json.dumps({"isbn": "9780000000000"}),
            ),
        )
        connection.execute(
            "INSERT INTO representations(id, edition_id, format, sha256, size, locator, observed_at, available) "
            "VALUES (?, ?, 'EPUB', ?, ?, ?, '2026-01-01T00:00:00+00:00', 1)",
            (str(uuid4()), edition_id, digest, existing.stat().st_size, str(existing)),
        )

    repeat = service.create(existing, source="store", ownership_kind="purchased")
    assert repeat["items"][0]["action"] == "record_acquisition_only"
    assert repeat["items"][0]["target_edition_id"] == edition_id
    assert repeat["items"][0]["expected_revision"] == 0

    changed = tmp_path / "changed.epub"
    make_epub(changed, identifier="9780000000001")
    conflict = service.create(changed)
    assert conflict["items"][0]["action"] == "conflict_review"
    assert conflict["items"][0]["candidate_edition_ids"] == [edition_id]
    assert conflict["items"][0]["candidate_revisions"] == {edition_id: 0}


def test_translation_is_not_matched_and_similar_formats_require_review(tmp_path: Path) -> None:
    database, profile, service = setup(tmp_path)
    english = tmp_path / "english.epub"
    german = tmp_path / "german.epub"
    make_epub(english)
    make_epub(german, language="deu", identifier="9780000000001")
    existing_id = str(uuid4())
    digest = hashlib.sha256(english.read_bytes()).hexdigest()
    with database.connect() as connection:
        connection.execute(
            "INSERT INTO libraries(id, profile_name, backend, location) VALUES (?, ?, ?, ?)",
            (str(profile.id), profile.name, profile.backend, str(profile.library_path)),
        )
        connection.execute(
            "INSERT INTO editions(id, library_id, title, authors_json, languages_json, identifiers_json, revision, observed_at) "
            "VALUES (?, ?, 'Plan Fixture', ?, ?, ?, 0, '2026-01-01T00:00:00+00:00')",
            (
                existing_id,
                str(profile.id),
                json.dumps(["Plan Author"]),
                json.dumps(["eng"]),
                json.dumps({"isbn": "9780000000000"}),
            ),
        )
        connection.execute(
            "INSERT INTO representations(id, edition_id, format, sha256, size, locator, observed_at, available) "
            "VALUES (?, ?, 'EPUB', ?, ?, ?, '2026-01-01T00:00:00+00:00', 1)",
            (str(uuid4()), existing_id, digest, english.stat().st_size, str(english)),
        )

    english_plan = service.create(english)
    german_plan = service.create(german)
    assert english_plan["items"][0]["action"] == "skip_exact_repeat"
    assert german_plan["items"][0]["action"] == "add_edition"
    assert german_plan["items"][0]["target_edition_id"] != existing_id

    bundle = tmp_path / "multi-format"
    bundle.mkdir()
    (bundle / "book.epub").write_bytes(english.read_bytes())
    cbz_info = (
        "<ComicInfo><Title>Plan Fixture</Title><Writer>Plan Author</Writer>"
        "<LanguageISO>eng</LanguageISO><ISBN>9780000000000</ISBN></ComicInfo>"
    )
    with ZipFile(bundle / "book.cbz", "w") as archive:
        archive.writestr("ComicInfo.xml", cbz_info)
        archive.writestr("page.png", b"fixture")
    multi = service.create(bundle)
    assert {item["action"] for item in multi["items"]} == {"review", "skip_exact_repeat"}
    cbz_item = next(item for item in multi["items"] if item["format"] == "cbz")
    assert cbz_item["target_edition_id"] is None
    assert multi["groups"][0]["requires_review"] is True


def test_duplicate_files_in_one_plan_are_not_duplicate_editions(tmp_path: Path) -> None:
    _database, _profile, service = setup(tmp_path)
    bundle = tmp_path / "duplicate-files"
    bundle.mkdir()
    make_epub(bundle / "one.epub")
    (bundle / "two.epub").write_bytes((bundle / "one.epub").read_bytes())

    plan = service.create(bundle)
    assert [item["action"] for item in plan["items"]] == ["add_edition", "skip_exact_repeat"]
    assert plan["items"][1]["duplicate_of"] == plan["items"][0]["path"]
    assert plan["groups"][0]["requires_review"] is False



def seed_existing_edition(database: Database, profile: Profile, source: Path) -> str:
    edition_id = str(uuid4())
    with database.connect() as connection:
        connection.execute(
            "INSERT INTO libraries(id, profile_name, backend, location) VALUES (?, ?, ?, ?)",
            (str(profile.id), profile.name, profile.backend, str(profile.library_path)),
        )
        connection.execute(
            "INSERT INTO editions(id, library_id, title, authors_json, languages_json, identifiers_json, revision, observed_at) "
            "VALUES (?, ?, 'Plan Fixture', ?, ?, ?, 0, '2026-01-01T00:00:00+00:00')",
            (
                edition_id,
                str(profile.id),
                json.dumps(["Plan Author"]),
                json.dumps(["eng"]),
                json.dumps({"isbn": "9780000000000"}),
            ),
        )
        connection.execute(
            "INSERT INTO representations(id, edition_id, format, sha256, size, locator, observed_at, available) "
            "VALUES (?, ?, 'EPUB', ?, ?, ?, '2026-01-01T00:00:00+00:00', 1)",
            (str(uuid4()), edition_id, hashlib.sha256(source.read_bytes()).hexdigest(), source.stat().st_size, str(source)),
        )
    return edition_id


def test_apply_replay_is_idempotent_and_reference_separates_purchases(tmp_path: Path) -> None:
    database, profile, service = setup(tmp_path)
    source = tmp_path / "same-book.epub"
    make_epub(source)
    edition_id = seed_existing_edition(database, profile, source)

    first_plan = service.create(source, source="store", collection="bundle", ownership_kind="owned")
    assert first_plan["items"][0]["action"] == "record_acquisition_only"
    assert service.apply(first_plan["plan_id"])["status"] == "completed"
    assert service.apply(first_plan["plan_id"])["status"] == "already_applied"

    repeated_plan = service.create(source, source="store", collection="bundle", ownership_kind="owned")
    assert service.apply(repeated_plan["plan_id"])["status"] == "completed"
    distinct_plan = service.create(
        source,
        source="store",
        collection="bundle",
        ownership_kind="owned",
        external_reference="receipt-2026-02",
    )
    assert service.apply(distinct_plan["plan_id"])["status"] == "completed"
    with database.connect() as connection:
        acquisitions = connection.execute("SELECT id, event_key FROM acquisitions WHERE edition_id=?", (edition_id,)).fetchall()
        assert len(acquisitions) == 2
        assert connection.execute("SELECT COUNT(*) FROM acquisition_representations").fetchone()[0] == 2


def test_stale_local_revision_rejects_acquisition_plan_before_writing(tmp_path: Path) -> None:
    database, profile, service = setup(tmp_path)
    source = tmp_path / "same-book.epub"
    make_epub(source)
    seed_existing_edition(database, profile, source)
    plan = service.create(source, source="store", ownership_kind="owned")
    with database.connect() as connection:
        connection.execute("UPDATE editions SET revision=revision+1 WHERE id=?", (plan["items"][0]["target_edition_id"],))
    with pytest.raises(ReviewRequiredError, match="changed after import planning"):
        service.apply(plan["plan_id"])
    assert service.show(plan["plan_id"])["status"] == "planned"
    with database.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM acquisitions").fetchone()[0] == 0


def test_changed_source_file_rejects_plan_before_provenance_write(tmp_path: Path) -> None:
    database, profile, service = setup(tmp_path)
    source = tmp_path / "same-book.epub"
    make_epub(source)
    seed_existing_edition(database, profile, source)
    plan = service.create(source, source="store", ownership_kind="owned")
    with source.open("ab") as stream:
        stream.write(b"changed after plan")
    with pytest.raises(ReviewRequiredError, match="changed after planning"):
        service.apply(plan["plan_id"])
    with database.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM acquisitions").fetchone()[0] == 0


def test_concurrent_apply_creates_one_acquisition_event(tmp_path: Path) -> None:
    database, profile, service = setup(tmp_path)
    source = tmp_path / "same-book.epub"
    make_epub(source)
    seed_existing_edition(database, profile, source)
    plan = service.create(source, source="store", ownership_kind="owned")
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda _: service.apply(plan["plan_id"]), range(2)))
    assert {result["status"] for result in results} == {"completed", "already_applied"}
    with database.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM acquisitions").fetchone()[0] == 1
