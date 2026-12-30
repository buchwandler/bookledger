from __future__ import annotations

import math
import sqlite3
from datetime import UTC, datetime
from typing import Any, Literal, cast
from uuid import uuid4

from bookledger.errors import BookledgerError, ConfigError
from bookledger.storage.db import Database

LocatorType = Literal["koreader-xpointer", "epub-cfi", "page", "audio-ms", "fraction"]
ReadingStatus = Literal["unread", "reading", "finished", "paused"]


class ReadingService:
    def __init__(self, database: Database, profile_name: str) -> None:
        self.database = database
        self.profile_name = profile_name

    def _require_database(self) -> None:
        health = self.database.health()
        if not health["exists"]:
            raise ConfigError("Local database is not initialized. Run bookledger init first.")
        if health["integrity"] != "ok" or not health["schema_current"]:
            raise BookledgerError("database_unhealthy", "Local catalog database failed integrity or schema checks.")

    @staticmethod
    def _user_key(value: str) -> str:
        result = value.strip()
        if not result or len(result) > 128 or "\x00" in result:
            raise ConfigError("Reading user key must be 1..128 characters and contain no NUL.")
        return result

    @staticmethod
    def _timestamp(value: datetime | str | None) -> str:
        if value is None:
            parsed = datetime.now(UTC)
        elif isinstance(value, str):
            try:
                parsed = datetime.fromisoformat(value)
            except ValueError as error:
                raise ConfigError("Reading event timestamps must be valid ISO-8601 values.") from error
        else:
            parsed = value
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ConfigError("Reading event timestamps must include a timezone.")
        return parsed.astimezone(UTC).isoformat()

    @staticmethod
    def _locator(
        locator_type: LocatorType,
        locator_value: str,
        fraction: float | None,
    ) -> tuple[LocatorType, str, float | None]:
        if locator_type not in {"koreader-xpointer", "epub-cfi", "page", "audio-ms", "fraction"}:
            raise ConfigError(f"Unsupported reading locator type {locator_type!r}.")
        value = locator_value.strip()
        if not value or len(value) > 4096 or "\x00" in value:
            raise ConfigError("Reading locator value must be 1..4096 characters and contain no NUL.")
        if fraction is not None and (not math.isfinite(fraction) or not 0 <= fraction <= 1):
            raise ConfigError("Reading fraction must be finite and in [0, 1].")
        if locator_type == "page":
            try:
                page = int(value)
            except ValueError as error:
                raise ConfigError("Page locators must be positive one-based integers.") from error
            if page < 1:
                raise ConfigError("Page locators must be positive one-based integers.")
            value = str(page)
        elif locator_type == "audio-ms":
            try:
                milliseconds = int(value)
            except ValueError as error:
                raise ConfigError("Audio millisecond locators must be non-negative integers.") from error
            if milliseconds < 0:
                raise ConfigError("Audio millisecond locators must be non-negative integers.")
            value = str(milliseconds)
        elif locator_type == "fraction":
            try:
                locator_fraction = float(value)
            except ValueError as error:
                raise ConfigError("Fraction locators must contain a numeric value in [0, 1].") from error
            if not math.isfinite(locator_fraction) or not 0 <= locator_fraction <= 1:
                raise ConfigError("Fraction locators must contain a numeric value in [0, 1].")
            if fraction is not None and not math.isclose(fraction, locator_fraction, abs_tol=1e-12):
                raise ConfigError("Fraction locator value and fraction must agree.")
            fraction = locator_fraction
            value = repr(locator_fraction)
        return cast(LocatorType, locator_type), value, fraction

    @staticmethod
    def _device(value: str | None) -> str | None:
        if value is None:
            return None
        result = value.strip()
        if not result or len(result) > 128 or "\x00" in result:
            raise ConfigError("Reading device must be 1..128 characters and contain no NUL.")
        return result

    @staticmethod
    def _id_prefix(identifier: str) -> str:
        value = identifier.casefold()
        if len(value) < 8 or any(character not in "0123456789abcdef-" for character in value):
            raise ConfigError("Representation ID must be a UUID or an unambiguous prefix of at least 8 characters.")
        return value

    def _representation(self, connection: sqlite3.Connection, identifier: str) -> sqlite3.Row:
        prefix = self._id_prefix(identifier)
        rows = connection.execute(
            "SELECT r.id, r.edition_id, r.format, r.sha256, r.available, e.title FROM representations r "
            "JOIN editions e ON e.id=r.edition_id JOIN libraries l ON l.id=e.library_id "
            "WHERE l.profile_name=? AND lower(r.id) LIKE ? ORDER BY r.id LIMIT 2",
            (self.profile_name, f"{prefix}%"),
        ).fetchall()
        if not rows:
            raise BookledgerError("not_found", f"No representation matches {identifier!r}.", 5)
        if len(rows) > 1:
            raise BookledgerError("ambiguous_id", f"Representation prefix {identifier!r} is ambiguous.", 3)
        return rows[0]

    @staticmethod
    def _state_query(connection: sqlite3.Connection, state_id: str) -> sqlite3.Row:
        row = connection.execute(
            "SELECT rs.id, rs.representation_id, rs.locator_type, rs.locator_value, rs.fraction, "
            "rs.furthest_fraction, rs.status, rs.revision, rs.updated_at, rs.device, r.edition_id, "
            "r.format, r.available, e.title FROM reading_states rs JOIN representations r ON r.id=rs.representation_id "
            "JOIN editions e ON e.id=r.edition_id WHERE rs.id=?",
            (state_id,),
        ).fetchone()
        if row is None:
            raise BookledgerError("reading_state_missing", "Reading state disappeared during the operation.")
        return row

    @staticmethod
    def _state_dict(row: sqlite3.Row) -> dict[str, Any]:
        return dict(row)

    @staticmethod
    def _event_row(connection: sqlite3.Connection, key: str) -> sqlite3.Row | None:
        return connection.execute(
            "SELECT re.*, rs.user_key, rs.representation_id, rs.id AS state_id FROM reading_events re "
            "JOIN reading_states rs ON rs.id=re.reading_state_id WHERE re.idempotency_key=?",
            (key,),
        ).fetchone()

    @staticmethod
    def _validate_idempotency_key(value: str | None) -> str | None:
        if value is None:
            return None
        result = value.strip()
        if not result or len(result) > 256 or "\x00" in result:
            raise ConfigError("Idempotency key must be 1..256 characters and contain no NUL.")
        return result

    @staticmethod
    def _replay_matches(
        event: sqlite3.Row,
        user_key: str,
        representation_id: str,
        event_kind: str,
        locator_type: str,
        locator_value: str,
        fraction: float | None,
        device: str | None,
    ) -> bool:
        return (
            event["user_key"] == user_key
            and event["representation_id"] == representation_id
            and event["kind"] == event_kind
            and event["locator_type"] == locator_type
            and event["locator_value"] == locator_value
            and event["fraction"] == fraction
            and event["device"] == device
        )

    def _state_for_user_representation(
        self, connection: sqlite3.Connection, user_key: str, representation_id: str
    ) -> sqlite3.Row | None:
        return connection.execute(
            "SELECT id, user_key, representation_id, locator_type, locator_value, fraction, furthest_fraction, "
            "status, revision, updated_at, device FROM reading_states WHERE user_key=? AND representation_id=?",
            (user_key, representation_id),
        ).fetchone()

    @staticmethod
    def _append_event(
        connection: sqlite3.Connection,
        state_id: str,
        event_kind: str,
        locator_type: str,
        locator_value: str,
        fraction: float | None,
        observed_at: str,
        received_at: str,
        device: str | None,
        idempotency_key: str | None,
    ) -> str:
        event_id = str(uuid4())
        connection.execute(
            "INSERT INTO reading_events(id, reading_state_id, kind, locator_type, locator_value, fraction, "
            "observed_at, received_at, device, idempotency_key) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                event_id,
                state_id,
                event_kind,
                locator_type,
                locator_value,
                fraction,
                observed_at,
                received_at,
                device,
                idempotency_key,
            ),
        )
        return event_id

    def set(
        self,
        representation_id: str,
        locator_type: LocatorType,
        locator_value: str,
        status: ReadingStatus,
        *,
        user_key: str = "default",
        fraction: float | None = None,
        expected_revision: int | None = None,
        idempotency_key: str | None = None,
        observed_at: datetime | str | None = None,
        device: str | None = None,
    ) -> dict[str, Any]:
        self._require_database()
        user = self._user_key(user_key)
        if status not in {"unread", "reading", "finished", "paused"}:
            raise ConfigError(f"Unsupported reading status {status!r}.")
        locator_type, locator_value, fraction = self._locator(locator_type, locator_value, fraction)
        key = self._validate_idempotency_key(idempotency_key)
        selected_device = self._device(device)
        observed = self._timestamp(observed_at)
        received = datetime.now(UTC).isoformat()
        event_kind = f"set:{status}"
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            representation = self._representation(connection, representation_id)
            rep_id = str(representation["id"])
            if key is not None:
                previous = self._event_row(connection, key)
                if previous is not None:
                    if not self._replay_matches(
                        previous, user, rep_id, event_kind, locator_type, locator_value, fraction, selected_device
                    ):
                        raise BookledgerError("idempotency_conflict", "Idempotency key was already used for a different reading event.", 3)
                    state = self._state_query(connection, str(previous["state_id"]))
                    connection.commit()
                    return {"state": self._state_dict(state), "event_id": previous["id"], "replayed": True}
            current = self._state_for_user_representation(connection, user, rep_id)
            if current is None:
                if expected_revision not in (None, 0):
                    raise BookledgerError("reading_conflict", "New reading state has no matching expected revision.", 3)
                state_id = str(uuid4())
                furthest = fraction
                connection.execute(
                    "INSERT INTO reading_states(id, user_key, representation_id, locator_type, locator_value, fraction, "
                    "furthest_fraction, status, revision, updated_at, device) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)",
                    (
                        state_id,
                        user,
                        rep_id,
                        locator_type,
                        locator_value,
                        fraction,
                        furthest,
                        status,
                        received,
                        selected_device,
                    ),
                )
            else:
                if expected_revision is None or int(current["revision"]) != expected_revision:
                    raise BookledgerError("reading_conflict", "Reading state revision changed; show it and retry.", 3)
                state_id = str(current["id"])
                old_furthest = current["furthest_fraction"]
                furthest = max(float(old_furthest), fraction) if old_furthest is not None and fraction is not None else old_furthest
                if old_furthest is None and fraction is not None:
                    furthest = fraction
                connection.execute(
                    "UPDATE reading_states SET locator_type=?, locator_value=?, fraction=?, furthest_fraction=?, "
                    "status=?, revision=revision+1, updated_at=?, device=? WHERE id=? AND revision=?",
                    (
                        locator_type,
                        locator_value,
                        fraction,
                        furthest,
                        status,
                        received,
                        selected_device,
                        state_id,
                        expected_revision,
                    ),
                )
            event_id = self._append_event(
                connection, state_id, event_kind, locator_type, locator_value, fraction, observed, received, selected_device, key
            )
            state = self._state_query(connection, state_id)
            connection.commit()
        return {"state": self._state_dict(state), "event_id": event_id, "replayed": False}

    def reset(
        self,
        representation_id: str,
        *,
        user_key: str = "default",
        expected_revision: int | None = None,
        confirmed: bool = False,
        idempotency_key: str | None = None,
        observed_at: datetime | str | None = None,
        device: str | None = None,
    ) -> dict[str, Any]:
        self._require_database()
        if not confirmed:
            raise BookledgerError("confirmation_required", "Reading reset requires explicit confirmation.", 3)
        user = self._user_key(user_key)
        key = self._validate_idempotency_key(idempotency_key)
        selected_device = self._device(device)
        observed = self._timestamp(observed_at)
        received = datetime.now(UTC).isoformat()
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            representation = self._representation(connection, representation_id)
            rep_id = str(representation["id"])
            if key is not None:
                previous = self._event_row(connection, key)
                if previous is not None:
                    matches = self._replay_matches(previous, user, rep_id, "reset", "fraction", "0.0", 0.0, selected_device)
                    if not matches:
                        raise BookledgerError("idempotency_conflict", "Idempotency key was already used for a different reading event.", 3)
                    state = self._state_query(connection, str(previous["state_id"]))
                    connection.commit()
                    return {"state": self._state_dict(state), "event_id": previous["id"], "replayed": True}
            current = self._state_for_user_representation(connection, user, rep_id)
            if current is None:
                raise BookledgerError("not_found", "No reading state exists to reset.", 5)
            if expected_revision is None or int(current["revision"]) != expected_revision:
                raise BookledgerError("reading_conflict", "Reading state revision changed; show it and retry.", 3)
            state_id = str(current["id"])
            connection.execute(
                "UPDATE reading_states SET locator_type='fraction', locator_value='0.0', fraction=0.0, "
                "furthest_fraction=0.0, status='unread', revision=revision+1, updated_at=?, device=? "
                "WHERE id=? AND revision=?",
                (received, selected_device, state_id, expected_revision),
            )
            event_id = self._append_event(
                connection, state_id, "reset", "fraction", "0.0", 0.0, observed, received, selected_device, key
            )
            state = self._state_query(connection, state_id)
            connection.commit()
        return {"state": self._state_dict(state), "event_id": event_id, "replayed": False}

    def show(self, representation_id: str, user_key: str = "default") -> dict[str, Any]:
        self._require_database()
        user = self._user_key(user_key)
        with self.database.connect() as connection:
            representation = self._representation(connection, representation_id)
            state = self._state_for_user_representation(connection, user, str(representation["id"]))
            if state is None:
                raise BookledgerError("not_found", "No reading state exists for this representation and user.", 5)
            return {"state": self._state_dict(state), "edition_id": representation["edition_id"], "title": representation["title"], "format": representation["format"]}

    def list(self, user_key: str = "default", limit: int = 100, offset: int = 0) -> dict[str, Any]:
        self._require_database()
        user = self._user_key(user_key)
        if not 1 <= limit <= 1000 or offset < 0:
            raise ConfigError("Reading list limit must be 1..1000 and offset must be non-negative.")
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT rs.id, rs.representation_id, rs.locator_type, rs.locator_value, rs.fraction, "
                "rs.furthest_fraction, rs.status, rs.revision, rs.updated_at, rs.device, r.edition_id, "
                "r.format, r.available, e.title FROM reading_states rs JOIN representations r ON r.id=rs.representation_id "
                "JOIN editions e ON e.id=r.edition_id JOIN libraries l ON l.id=e.library_id "
                "WHERE l.profile_name=? AND rs.user_key=? ORDER BY lower(e.title), r.id LIMIT ? OFFSET ?",
                (self.profile_name, user, limit, offset),
            ).fetchall()
            total = connection.execute(
                "SELECT COUNT(*) FROM reading_states rs JOIN representations r ON r.id=rs.representation_id "
                "JOIN editions e ON e.id=r.edition_id JOIN libraries l ON l.id=e.library_id "
                "WHERE l.profile_name=? AND rs.user_key=?",
                (self.profile_name, user),
            ).fetchone()[0]
        return {"total": total, "limit": limit, "offset": offset, "items": [self._state_dict(row) for row in rows]}

    def history(self, representation_id: str, user_key: str = "default", limit: int = 100, offset: int = 0) -> dict[str, Any]:
        self._require_database()
        user = self._user_key(user_key)
        if not 1 <= limit <= 1000 or offset < 0:
            raise ConfigError("Reading history limit must be 1..1000 and offset must be non-negative.")
        with self.database.connect() as connection:
            representation = self._representation(connection, representation_id)
            state = self._state_for_user_representation(connection, user, str(representation["id"]))
            if state is None:
                raise BookledgerError("not_found", "No reading history exists for this representation and user.", 5)
            rows = connection.execute(
                "SELECT id, kind, locator_type, locator_value, fraction, observed_at, received_at, device "
                "FROM reading_events WHERE reading_state_id=? ORDER BY rowid LIMIT ? OFFSET ?",
                (state["id"], limit, offset),
            ).fetchall()
            total = connection.execute(
                "SELECT COUNT(*) FROM reading_events WHERE reading_state_id=?", (state["id"],)
            ).fetchone()[0]
        return {"total": total, "limit": limit, "offset": offset, "items": [dict(row) for row in rows]}
