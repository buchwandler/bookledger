from __future__ import annotations

import os
import sqlite3
from pathlib import Path

from bookledger.storage.db import MIGRATIONS, Database


def test_database_migrates_and_enables_foreign_keys(tmp_path: Path) -> None:
    database = Database(tmp_path / "data" / "bookledger.sqlite3")
    database.initialize()
    health = database.health()
    assert health["integrity"] == "ok"
    assert health["schema_current"] is True
    assert health["schema_version"] == 2
    with database.connect() as connection:
        assert connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert connection.execute("PRAGMA journal_mode").fetchone()[0] != "wal"
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"editions", "acquisitions", "reading_events", "artifacts", "operations", "import_plans", "import_plan_items"} <= tables
    if os.name != "nt":
        assert database.path.stat().st_mode & 0o777 == 0o600


def test_database_migrates_version_one_import_plan_tables(tmp_path: Path) -> None:

    path = tmp_path / "legacy.sqlite3"
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)")
        for statement in MIGRATIONS[1]:
            connection.execute(statement)
        connection.execute(
            "INSERT INTO schema_migrations(version, applied_at) VALUES (1, '2026-01-01T00:00:00+00:00')"
        )
    database = Database(path)

    database.initialize()

    assert database.health()["schema_version"] == 2
    with database.connect() as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"import_plans", "import_plan_items"} <= tables




def test_foreign_key_constraints_are_enforced(tmp_path: Path) -> None:
    database = Database(tmp_path / "bookledger.sqlite3")
    database.initialize()
    with database.connect() as connection:
        try:
            connection.execute(
                "INSERT INTO representations(id, edition_id, format, locator, observed_at) VALUES ('r', 'missing', 'EPUB', 'x', '2026-01-01T00:00:00+00:00')"
            )
        except sqlite3.IntegrityError:
            pass
        else:
            raise AssertionError("foreign key violation was accepted")


def test_health_does_not_create_missing_database(tmp_path: Path) -> None:
    path = tmp_path / "not-created.sqlite3"
    health = Database(path).health()
    assert health == {"exists": False, "integrity": "not_initialized", "schema_version": 0, "schema_current": False, "pending_operations": 0}
    assert not path.exists()
