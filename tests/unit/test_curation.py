from __future__ import annotations

import json
from pathlib import Path
from uuid import uuid4

import pytest

from bookledger.config import ClassificationConfig, Profile
from bookledger.curation import CurationService
from bookledger.errors import BookledgerError, ConfigError
from bookledger.storage.db import Database


def make_service(tmp_path: Path) -> tuple[CurationService, Database, Profile, str]:
    library_path = tmp_path / "calibre"
    library_path.mkdir()
    profile = Profile(
        "personal",
        uuid4(),
        "calibre",
        library_path,
        classification=ClassificationConfig(
            languages=("eng", "deu"),
            kinds=("fiction", "textbook", "nonfiction", "comic", "manga", "other"),
            kind_aliases={"graphic novel": "comic", "novel": "fiction"},
            language_aliases={"english": "eng", "german": "deu"},
        ),
    )
    database = Database(tmp_path / "bookledger.sqlite3")
    database.initialize()
    library_id = str(profile.id)
    with database.connect() as connection:
        connection.execute(
            "INSERT INTO libraries(id, profile_name, backend, location) VALUES (?, ?, ?, ?)",
            (library_id, profile.name, profile.backend, str(library_path)),
        )
    return CurationService(database, profile), database, profile, library_id


def add_edition(
    database: Database,
    library_id: str,
    *,
    title: str,
    authors: tuple[str, ...] = ("A. Writer",),
    languages: tuple[str, ...] = ("eng",),
    identifiers: dict[str, str] | None = None,
    tags: tuple[str, ...] = (),
    kind: str | None = None,
) -> str:
    edition_id = str(uuid4())
    with database.connect() as connection:
        connection.execute(
            "INSERT INTO editions(id, library_id, title, authors_json, languages_json, identifiers_json, "
            "tags_json, kind, observed_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, '2026-03-01T00:00:00+00:00')",
            (
                edition_id,
                library_id,
                title,
                json.dumps(authors),
                json.dumps(languages),
                json.dumps(identifiers or {}),
                json.dumps(tags),
                kind,
            ),
        )
    return edition_id


def add_acquisition(database: Database, edition_id: str, source: str, filename: str, ownership: str = "purchased") -> None:
    with database.connect() as connection:
        row = connection.execute("SELECT id FROM sources WHERE canonical_slug=?", (source,)).fetchone()
        source_id = str(row["id"]) if row else str(uuid4())
        if row is None:
            connection.execute(
                "INSERT INTO sources(id, canonical_slug, display_name) VALUES (?, ?, ?)",
                (source_id, source, source.title()),
            )
        connection.execute(
            "INSERT INTO acquisitions(id, edition_id, source_id, ownership_kind, original_filename) "
            "VALUES (?, ?, ?, ?, ?)",
            (str(uuid4()), edition_id, source_id, ownership, filename),
        )


def add_representation(database: Database, edition_id: str, file_format: str, digest: str) -> None:
    with database.connect() as connection:
        connection.execute(
            "INSERT INTO representations(id, edition_id, format, sha256, size, locator, observed_at) "
            "VALUES (?, ?, ?, ?, 1, ?, '2026-03-01T00:00:00+00:00')",
            (str(uuid4()), edition_id, file_format, digest, f"/library/{edition_id}.{file_format.lower()}"),
        )


def test_classification_precedence_and_explicit_review(tmp_path: Path) -> None:
    service, database, _, library_id = make_service(tmp_path)
    edition_id = add_edition(database, library_id, title="A book", tags=("Manga",))
    add_acquisition(database, edition_id, "store", "fiction-book.epub")
    proposal_file = tmp_path / "proposals.json"
    proposal_file.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "proposals": [
                    {"edition_id": edition_id, "kind": "fiction", "reason": "external catalog suggestion", "expected_revision": 0}
                ],
            }
        ),
        encoding="utf-8",
    )

    result = service.classify(proposals_path=proposal_file)
    assert result["created_count"] == 1
    review = service.review_show(result["created"][0]["review_id"])
    assert review["proposed_change"] == {"field": "kind", "value": "manga"}
    assert review["evidence"]["source"] == "embedded_metadata"

    service.decide_review(review["id"], "accept")
    assert service.review_show(review["id"])["status"] == "accepted"
    with database.connect() as connection:
        row = connection.execute("SELECT kind, revision FROM editions WHERE id=?", (edition_id,)).fetchone()
    assert (row["kind"], row["revision"]) == ("manga", 1)
    assert service.classify(edition_id)["skipped"][0]["reason"].startswith("existing explicit")


def test_verified_metadata_proposal_precedes_embedded_tags_but_stays_pending(tmp_path: Path) -> None:
    service, database, _, library_id = make_service(tmp_path)
    edition_id = add_edition(database, library_id, title="Suggested edition", tags=("Manga",))
    overridden_id = add_edition(database, library_id, title="Explicit edition", kind="comic")
    proposal_file = tmp_path / "verified.json"
    proposal_file.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "proposals": [
                    {
                        "edition_id": edition_id,
                        "kind": "fiction",
                        "reason": "verified source record",
                        "source": "verified_metadata",
                    },
                    {
                        "edition_id": overridden_id,
                        "kind": "manga",
                        "reason": "verified source record",
                        "source": "verified_metadata",
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    result = service.classify(proposals_path=proposal_file)
    review = service.review_show(result["created"][0]["review_id"])
    assert result["created_count"] == 1
    assert review["proposed_change"]["value"] == "fiction"
    assert review["evidence"]["source_claimed"] is True
    assert result["skipped"] == [{"edition_id": overridden_id, "reason": "existing explicit classification has precedence"}]
    with database.connect() as connection:
        assert connection.execute("SELECT kind FROM editions WHERE id=?", (edition_id,)).fetchone()["kind"] is None
        assert connection.execute("SELECT kind FROM editions WHERE id=?", (overridden_id,)).fetchone()["kind"] == "comic"

def test_external_classification_proposals_are_validated(tmp_path: Path) -> None:
    service, database, _, library_id = make_service(tmp_path)
    invalid_document = tmp_path / "invalid.json"
    invalid_document.write_text(
        '{"schema_version":1,"proposals":[{"edition_id":"bad","kind":"novel","reason":"test"}]}',
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="Invalid classification proposal"):
        service.classify(proposals_path=invalid_document)

    edition_id = add_edition(database, library_id, title="Valid target")
    invalid_kind = tmp_path / "invalid-kind.json"
    invalid_kind.write_text(
        json.dumps({"schema_version": 1, "proposals": [{"edition_id": edition_id, "kind": "mystery", "reason": "test"}]}),
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="Unknown classification kind"):
        service.classify(proposals_path=invalid_kind)


def test_stale_review_cannot_apply_and_can_be_rejected(tmp_path: Path) -> None:
    service, database, _, library_id = make_service(tmp_path)
    edition_id = add_edition(database, library_id, title="Suggested book")
    proposal_file = tmp_path / "proposals.json"
    proposal_file.write_text(
        json.dumps({"schema_version": 1, "proposals": [{"edition_id": edition_id, "kind": "novel", "reason": "catalog"}]}),
        encoding="utf-8",
    )
    review_id = service.classify(proposals_path=proposal_file)["created"][0]["review_id"]
    with database.connect() as connection:
        connection.execute("UPDATE editions SET revision=revision+1 WHERE id=?", (edition_id,))
    with pytest.raises(BookledgerError) as error:
        service.decide_review(review_id, "accept")
    assert error.value.code == "stale_review"
    service.decide_review(review_id, "reject")
    assert service.review_show(review_id)["status"] == "rejected"


def test_duplicate_report_preserves_candidate_and_conflict_reasons(tmp_path: Path) -> None:
    service, database, _, library_id = make_service(tmp_path)
    first = add_edition(database, library_id, title="A Novel", identifiers={"isbn": "123"})
    second = add_edition(database, library_id, title="Different Title", identifiers={"isbn": "123"})
    third = add_edition(database, library_id, title="Other Title")
    add_representation(database, first, "EPUB", "a" * 64)
    add_representation(database, second, "EPUB", "b" * 64)
    add_representation(database, third, "PDF", "a" * 64)

    report = service.duplicates()
    tiers = {item["tier"] for item in report["items"]}
    assert "same_edition_candidate" in tiers
    assert "conflicting_same_format_bytes" in tiers
    assert "exact_sha256" in tiers
    assert all("delete" not in item.get("reason", "").casefold() for item in report["items"])


def test_stats_count_multivalue_memberships_explicitly(tmp_path: Path) -> None:
    service, database, _, library_id = make_service(tmp_path)
    edition_id = add_edition(database, library_id, title="Multilingual", languages=("en", "deu"), kind="fiction")
    add_representation(database, edition_id, "EPUB", "a" * 64)
    add_representation(database, edition_id, "PDF", "b" * 64)
    add_acquisition(database, edition_id, "store-a", "book.epub", "purchased")
    add_acquisition(database, edition_id, "store-b", "book.pdf", "borrowed")
    add_acquisition(database, edition_id, "store-a", "another-copy.epub", "purchased")

    stats = service.stats()
    assert stats["edition_count"] == 1
    assert stats["by_language"] == {"deu": 1, "eng": 1}
    assert stats["by_format"] == {"epub": 1, "pdf": 1}
    assert stats["by_source_acquisition"] == {"store-a": 2, "store-b": 1}
    assert stats["by_source_edition_membership"] == {"store-a": 1, "store-b": 1}
    assert stats["by_ownership_acquisition"] == {"borrowed": 1, "purchased": 2}
    assert "multiple languages" in stats["count_semantics"]["language"]


def test_audit_reports_invalid_ids_and_inconsistent_calibre_summary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    service, database, profile, library_id = make_service(tmp_path)
    edition_id = add_edition(database, library_id, title="Audited book", kind="fiction")
    with database.connect() as connection:
        connection.execute("UPDATE editions SET calibre_record_id='7' WHERE id=?", (edition_id,))
    (profile.library_path / "metadata.db").touch()

    class FakeCalibre:
        def list_records(self, library_path: Path, stable_id_column: str | None, extra_columns: tuple[str, ...]) -> list[dict[str, object]]:
            return [{"id": 7, "*bl_id": "invalid-uuid", "*kind": "comic"}]

    monkeypatch.setattr(service, "calibre", FakeCalibre())
    report = service.audit()
    codes = {item["code"] for item in report["findings"]}
    assert {"invalid_calibre_uuid", "inconsistent_summary"} <= codes


def test_audit_reports_stale_and_missing_artifacts_without_touching_outputs(tmp_path: Path) -> None:
    service, database, _, library_id = make_service(tmp_path)
    edition_id = add_edition(database, library_id, title="Artifact source")
    add_representation(database, edition_id, "EPUB", "a" * 64)
    with database.connect() as connection:
        representation_id = connection.execute(
            "SELECT id FROM representations WHERE edition_id=?", (edition_id,)
        ).fetchone()["id"]
        connection.execute("UPDATE representations SET available=0 WHERE id=?", (representation_id,))
        connection.execute(
            "INSERT INTO artifacts(id, edition_id, source_representation_id, source_sha256, kind, producer, uri, created_at) "
            "VALUES (?, ?, ?, ?, 'audiobook', 'test', ?, '2026-03-01T00:00:00+00:00')",
            (str(uuid4()), edition_id, representation_id, "a" * 64, str(tmp_path / "missing.m4b")),
        )

    report = service.audit()
    codes = {item["code"] for item in report["findings"]}
    assert {"stale_artifact", "missing_artifact"} <= codes
    assert not (tmp_path / "missing.m4b").exists()


def test_audit_reports_findings_without_repairing(tmp_path: Path) -> None:
    service, database, _, library_id = make_service(tmp_path)
    edition_id = add_edition(database, library_id, title="", authors=(), languages=())
    add_acquisition(database, edition_id, "unknown-store", "book.epub", "unknown")

    report = service.audit()
    codes = {item["code"] for item in report["findings"]}
    assert {"missing_title", "missing_authors", "missing_language", "unknown_ownership", "stale_cache", "orphan_bindings"} <= codes
    with database.connect() as connection:
        row = connection.execute("SELECT title, kind FROM editions WHERE id=?", (edition_id,)).fetchone()
    assert row["title"] == ""
    assert row["kind"] is None
