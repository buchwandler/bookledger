from __future__ import annotations

import os
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

MIGRATIONS: dict[int, tuple[str, ...]] = {
    1: (
        "CREATE TABLE libraries (id TEXT PRIMARY KEY, profile_name TEXT NOT NULL, backend TEXT NOT NULL, location TEXT NOT NULL, last_scan_at TEXT, UNIQUE(profile_name))",
        """CREATE TABLE editions (
            id TEXT PRIMARY KEY,
            library_id TEXT NOT NULL REFERENCES libraries(id),
            calibre_record_id TEXT,
            title TEXT NOT NULL DEFAULT '',
            authors_json TEXT NOT NULL DEFAULT '[]',
            languages_json TEXT NOT NULL DEFAULT '[]',
            publisher TEXT,
            identifiers_json TEXT NOT NULL DEFAULT '{}',
            series TEXT,
            series_index REAL,
            tags_json TEXT NOT NULL DEFAULT '[]',
            kind TEXT,
            revision INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'active',
            observed_at TEXT NOT NULL,
            deleted_at TEXT,
            UNIQUE(library_id, calibre_record_id)
        )""",
        "CREATE TABLE representations (id TEXT PRIMARY KEY, edition_id TEXT NOT NULL REFERENCES editions(id), format TEXT NOT NULL, sha256 TEXT, size INTEGER, locator TEXT NOT NULL, observed_at TEXT NOT NULL, available INTEGER NOT NULL DEFAULT 1)",
        "CREATE INDEX representations_edition_format_idx ON representations(edition_id, format)",
        "CREATE TABLE sources (id TEXT PRIMARY KEY, canonical_slug TEXT NOT NULL UNIQUE, display_name TEXT NOT NULL, url TEXT)",
        "CREATE TABLE collections (id TEXT PRIMARY KEY, source_id TEXT NOT NULL REFERENCES sources(id), name TEXT NOT NULL, external_reference TEXT, acquired_at TEXT)",
        "CREATE TABLE acquisitions (id TEXT PRIMARY KEY, edition_id TEXT NOT NULL REFERENCES editions(id), source_id TEXT NOT NULL REFERENCES sources(id), collection_id TEXT REFERENCES collections(id), ownership_kind TEXT NOT NULL, acquired_at TEXT, expires_at TEXT, external_reference TEXT, original_filename TEXT, notes TEXT, event_key TEXT UNIQUE)",
        "CREATE TABLE acquisition_representations (acquisition_id TEXT NOT NULL REFERENCES acquisitions(id), representation_id TEXT NOT NULL REFERENCES representations(id), PRIMARY KEY(acquisition_id, representation_id))",
        "CREATE TABLE review_items (id TEXT PRIMARY KEY, edition_id TEXT REFERENCES editions(id), kind TEXT NOT NULL, evidence_json TEXT NOT NULL, proposed_change_json TEXT NOT NULL, expected_revision INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'pending', decided_at TEXT)",
        "CREATE TABLE operations (id TEXT PRIMARY KEY, kind TEXT NOT NULL, plan_digest TEXT NOT NULL, state TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, error_summary TEXT)",
        "CREATE TABLE operation_steps (operation_id TEXT NOT NULL REFERENCES operations(id), ordinal INTEGER NOT NULL, target TEXT NOT NULL, preconditions_json TEXT NOT NULL, intended_change_json TEXT NOT NULL, observed_result_json TEXT, state TEXT NOT NULL, PRIMARY KEY(operation_id, ordinal))",
        "CREATE TABLE reading_states (id TEXT PRIMARY KEY, user_key TEXT NOT NULL, representation_id TEXT NOT NULL REFERENCES representations(id), locator_type TEXT NOT NULL, locator_value TEXT NOT NULL, fraction REAL, furthest_fraction REAL, status TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL, device TEXT, UNIQUE(user_key, representation_id))",
        "CREATE TABLE reading_events (id TEXT PRIMARY KEY, reading_state_id TEXT NOT NULL REFERENCES reading_states(id), kind TEXT NOT NULL, locator_type TEXT NOT NULL, locator_value TEXT NOT NULL, fraction REAL, observed_at TEXT NOT NULL, received_at TEXT NOT NULL, device TEXT, idempotency_key TEXT UNIQUE)",
        "CREATE TABLE artifacts (id TEXT PRIMARY KEY, edition_id TEXT NOT NULL REFERENCES editions(id), source_representation_id TEXT NOT NULL REFERENCES representations(id), source_sha256 TEXT NOT NULL, kind TEXT NOT NULL, producer TEXT NOT NULL, producer_version TEXT, format TEXT, uri TEXT NOT NULL, sha256 TEXT, size INTEGER, language TEXT, metadata_json TEXT NOT NULL DEFAULT '{}', status TEXT NOT NULL DEFAULT 'available', created_at TEXT NOT NULL)",
        "CREATE TABLE external_identities (namespace TEXT NOT NULL, external_identifier TEXT NOT NULL, representation_id TEXT NOT NULL REFERENCES representations(id), algorithm TEXT NOT NULL, version TEXT NOT NULL, confidence REAL, verified_at TEXT, PRIMARY KEY(namespace, external_identifier, representation_id))",
    ),
    2: (
        "CREATE TABLE import_plans (id TEXT PRIMARY KEY, library_id TEXT NOT NULL REFERENCES libraries(id), schema_version INTEGER NOT NULL, digest TEXT NOT NULL, source_slug TEXT, collection_name TEXT, ownership_kind TEXT, kind TEXT, created_at TEXT NOT NULL, status TEXT NOT NULL, plan_json TEXT NOT NULL)",
        "CREATE TABLE import_plan_items (plan_id TEXT NOT NULL REFERENCES import_plans(id), ordinal INTEGER NOT NULL, path TEXT NOT NULL, format TEXT, sha256 TEXT, size INTEGER, action TEXT NOT NULL, target_edition_id TEXT, expected_revision INTEGER, evidence_json TEXT NOT NULL, reason TEXT, PRIMARY KEY(plan_id, ordinal))",
        "CREATE INDEX import_plan_items_action_idx ON import_plan_items(plan_id, action)",
    ),
}


LATEST_SCHEMA_VERSION = max(MIGRATIONS)


class Database:
    def __init__(self, path: Path) -> None:
        self.path = path.expanduser().resolve()

    def connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=5.0, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 5000")
        return connection

    def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with self.connect() as connection:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
            )
            current = connection.execute(
                "SELECT COALESCE(MAX(version), 0) FROM schema_migrations"
            ).fetchone()[0]
            if current > LATEST_SCHEMA_VERSION:
                raise sqlite3.DatabaseError(
                    f"Database schema {current} is newer than supported schema {LATEST_SCHEMA_VERSION}."
                )
            for version, statements in sorted(MIGRATIONS.items()):
                if version <= current:
                    continue
                connection.execute("BEGIN IMMEDIATE")
                try:
                    for statement in statements:
                        connection.execute(statement)
                    connection.execute(
                        "INSERT INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                        (version, datetime.now(UTC).isoformat()),
                    )
                    connection.commit()
                except BaseException:
                    connection.rollback()
                    raise
        if os.name != "nt":
            self.path.chmod(0o600)

    def health(self) -> dict[str, object]:
        if not self.path.is_file():
            return {
                "exists": False,
                "integrity": "not_initialized",
                "schema_version": 0,
                "schema_current": False,
                "pending_operations": 0,
            }
        with self.connect() as connection:
            integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
            tables = {
                row[0]
                for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            version = 0
            pending = 0
            if "schema_migrations" in tables:
                version = connection.execute(
                    "SELECT COALESCE(MAX(version), 0) FROM schema_migrations"
                ).fetchone()[0]
            if "operations" in tables:
                pending = connection.execute(
                    "SELECT COUNT(*) FROM operations WHERE state NOT IN ('completed', 'cancelled')"
                ).fetchone()[0]
        return {
            "exists": True,
            "integrity": integrity,
            "schema_version": version,
            "schema_current": version == LATEST_SCHEMA_VERSION,
            "pending_operations": pending,
        }
