from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

import pytest

from bookledger.config import Profile
from bookledger.errors import BookledgerError, ConfigError
from bookledger.reading import LocatorType, ReadingService
from bookledger.storage.db import Database


def make_service(tmp_path: Path) -> tuple[ReadingService, Database, str]:
    library_path = tmp_path / "calibre"
    library_path.mkdir()
    profile = Profile("personal", uuid4(), "calibre", library_path)
    database = Database(tmp_path / "bookledger.sqlite3")
    database.initialize()
    edition_id = str(uuid4())
    representation_id = str(uuid4())
    with database.connect() as connection:
        connection.execute(
            "INSERT INTO libraries(id, profile_name, backend, location) VALUES (?, ?, ?, ?)",
            (str(profile.id), profile.name, profile.backend, str(library_path)),
        )
        connection.execute(
            "INSERT INTO editions(id, library_id, title, observed_at) VALUES (?, ?, ?, '2026-03-01T00:00:00+00:00')",
            (edition_id, str(profile.id), "Reading fixture"),
        )
        connection.execute(
            "INSERT INTO representations(id, edition_id, format, sha256, size, locator, observed_at) "
            "VALUES (?, ?, 'EPUB', ?, 10, ?, '2026-03-01T00:00:00+00:00')",
            (representation_id, edition_id, "a" * 64, str(library_path / "book.epub")),
        )
    return ReadingService(database, profile.name), database, representation_id


def test_fraction_progress_can_move_backward_without_losing_furthest(tmp_path: Path) -> None:
    service, _, representation_id = make_service(tmp_path)
    first = service.set(representation_id, "fraction", "0.7", "reading")
    second = service.set(
        representation_id,
        "fraction",
        "0.3",
        "reading",
        expected_revision=0,
    )

    state = second["state"]
    assert state["fraction"] == 0.3
    assert state["furthest_fraction"] == 0.7
    assert state["revision"] == 1
    assert first["event_id"] != second["event_id"]


def test_locator_values_and_fractions_are_validated(tmp_path: Path) -> None:
    service, _, representation_id = make_service(tmp_path)
    cases: tuple[tuple[LocatorType, str, float | None], ...] = (
        ("page", "0", None),
        ("audio-ms", "-1", None),
        ("fraction", "1.1", None),
        ("epub-cfi", "/6/4", 1.01),
    )
    for locator_type, locator_value, fraction in cases:
        with pytest.raises(ConfigError):
            service.set(representation_id, locator_type, locator_value, "reading", fraction=fraction)


def test_idempotency_replays_identical_event_and_rejects_reuse(tmp_path: Path) -> None:
    service, database, representation_id = make_service(tmp_path)
    first = service.set(
        representation_id,
        "page",
        "12",
        "reading",
        idempotency_key="event-1",
    )
    replay = service.set(
        representation_id,
        "page",
        "12",
        "reading",
        idempotency_key="event-1",
    )

    assert replay["replayed"] is True
    assert replay["event_id"] == first["event_id"]
    with pytest.raises(BookledgerError) as error:
        service.set(representation_id, "page", "13", "reading", idempotency_key="event-1")
    assert error.value.code == "idempotency_conflict"
    with database.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM reading_events").fetchone()[0] == 1


def test_revision_race_accepts_only_one_writer(tmp_path: Path) -> None:
    service, _, representation_id = make_service(tmp_path)
    service.set(representation_id, "fraction", "0.1", "reading")

    def write(value: str) -> object:
        try:
            return service.set(representation_id, "fraction", value, "reading", expected_revision=0)
        except BookledgerError as error:
            return error

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(write, ("0.4", "0.6")))
    successes = [result for result in results if isinstance(result, dict)]
    conflicts = [result for result in results if isinstance(result, BookledgerError)]
    assert len(successes) == 1
    assert len(conflicts) == 1
    assert conflicts[0].code == "reading_conflict"


def test_reset_requires_confirmation_and_preserves_history(tmp_path: Path) -> None:
    service, _, representation_id = make_service(tmp_path)
    service.set(representation_id, "fraction", "0.8", "finished")
    with pytest.raises(BookledgerError) as error:
        service.reset(representation_id, expected_revision=0)
    assert error.value.code == "confirmation_required"

    reset = service.reset(
        representation_id,
        expected_revision=0,
        confirmed=True,
        idempotency_key="reset-1",
    )
    assert reset["state"]["status"] == "unread"
    assert reset["state"]["fraction"] == 0
    assert reset["state"]["furthest_fraction"] == 0
    assert reset["state"]["revision"] == 1
    replay = service.reset(
        representation_id,
        expected_revision=0,
        confirmed=True,
        idempotency_key="reset-1",
    )
    assert replay["replayed"] is True
    history = service.history(representation_id)
    assert [event["kind"] for event in history["items"]] == ["set:finished", "reset"]


def test_reading_state_is_scoped_by_user_key_and_representation(tmp_path: Path) -> None:
    service, _, representation_id = make_service(tmp_path)
    service.set(representation_id, "page", "4", "paused", user_key="alice")
    assert service.show(representation_id, "alice")["state"]["status"] == "paused"
    with pytest.raises(BookledgerError) as error:
        service.show(representation_id, "bob")
    assert error.value.code == "not_found"
