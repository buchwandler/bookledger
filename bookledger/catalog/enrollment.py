from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from bookledger.catalog.service import CalibreAdapter, CatalogService
from bookledger.config import Profile
from bookledger.errors import BookledgerError, ConfigError, NotFoundError, ReviewRequiredError
from bookledger.storage.db import Database


class LibraryMutationLock:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._stream: Any = None

    def __enter__(self) -> LibraryMutationLock:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        descriptor = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        if os.name != "nt":
            os.chmod(self.path, 0o600)
        self._stream = os.fdopen(descriptor, "a+b")
        if os.name == "nt":
            import msvcrt

            if os.fstat(descriptor).st_size == 0:
                self._stream.write(b"\0")
                self._stream.flush()
            self._stream.seek(0)
            msvcrt.locking(descriptor, msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(descriptor, fcntl.LOCK_EX)
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        descriptor = self._stream.fileno()
        if os.name == "nt":
            import msvcrt

            self._stream.seek(0)
            msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(descriptor, fcntl.LOCK_UN)
        self._stream.close()


class EnrollmentService:
    def __init__(
        self,
        database: Database,
        profile: Profile,
        calibre: CalibreAdapter | None = None,
    ) -> None:
        self.database = database
        self.profile = profile
        self.catalog = CatalogService(database, profile, calibre)
        self.calibre = self.catalog.calibre
        self.lock_path = database.path.with_name(f".bookledger-{profile.id}.lock")

    def _require_database(self) -> None:
        health = self.database.health()
        if not health["exists"] or health["integrity"] != "ok" or not health["schema_current"]:
            raise ConfigError("A healthy initialized Bookledger database is required for enrollment.")

    def _column_label(self) -> str:
        label = self.profile.stable_id_column
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", label):
            raise ConfigError(f"Invalid Calibre custom-column lookup: {label!r}.")
        return label

    @staticmethod
    def _compatible_column(column: Any) -> bool:
        return column.datatype.casefold() == "text" and not column.is_multiple

    def _build_plan(self) -> dict[str, Any]:
        self._require_database()
        label = self._column_label()
        self.catalog.scan()
        library_path = self.profile.library_path.resolve()
        columns = self.calibre.custom_columns(library_path)
        column = columns.get(label)
        create_column = column is None
        if column is not None and not self._compatible_column(column):
            raise ReviewRequiredError(
                f"Calibre column #{label} is {column.datatype} (multiple={column.is_multiple}); "
                "Bookledger requires a single-value text column and will not change the existing column."
            )

        records = self.calibre.list_records(library_path, label)
        library_id = str(self.profile.id)
        with self.database.connect() as connection:
            editions = connection.execute(
                "SELECT id, calibre_record_id, revision, status FROM editions "
                "WHERE library_id=? AND calibre_record_id IS NOT NULL",
                (library_id,),
            ).fetchall()
        by_record_id = {str(row["calibre_record_id"]): row for row in editions}

        parsed_values: dict[str, str] = {}
        owners: dict[str, str] = {}
        for record in records:
            if "id" not in record:
                raise BookledgerError("calibre_invalid_json", "Calibre record is missing its numeric id.")
            record_id = str(record["id"])
            raw_value = record.get(f"*{label}") if column is not None else None
            if raw_value in (None, ""):
                continue
            try:
                edition_id = str(UUID(str(raw_value)))
            except (ValueError, TypeError, AttributeError) as error:
                raise ReviewRequiredError(
                    f"Calibre record {record_id} has a non-UUID value in #{label}; enrollment will not overwrite it."
                ) from error
            if edition_id in owners:
                raise ReviewRequiredError(
                    f"Calibre records {owners[edition_id]} and {record_id} share UUID {edition_id} in #{label}."
                )
            owners[edition_id] = record_id
            parsed_values[record_id] = edition_id

        actions: list[dict[str, Any]] = []
        already_enrolled = 0
        for record in records:
            record_id = str(record["id"])
            edition = by_record_id.get(record_id)
            if edition is None or edition["status"] != "active":
                raise ReviewRequiredError(
                    f"Calibre record {record_id} has no active local edition binding; run scan and inspect the catalog."
                )
            current_value = parsed_values.get(record_id)
            local_id = str(edition["id"])
            if current_value is not None:
                if current_value != local_id:
                    raise ReviewRequiredError(
                        f"Calibre record {record_id} has UUID {current_value}, but its cached edition ID is {local_id}."
                    )
                already_enrolled += 1
                continue
            other_owner = owners.get(local_id)
            if other_owner is not None and other_owner != record_id:
                raise ReviewRequiredError(
                    f"Local edition UUID {local_id} is already mirrored by Calibre record {other_owner}."
                )
            actions.append(
                {
                    "action": "set_custom",
                    "calibre_record_id": record_id,
                    "edition_id": local_id,
                    "expected_revision": int(edition["revision"]),
                }
            )

        actions.sort(key=lambda action: (int(action["calibre_record_id"]), action["edition_id"]))
        plan_body = {
            "profile_id": library_id,
            "library_path": str(self.profile.library_path.resolve()),
            "column": label,
            "create_column": create_column,
            "actions": actions,
        }
        digest = hashlib.sha256(
            json.dumps(plan_body, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        return {
            "profile_id": library_id,
            "column": label,
            "column_action": "create" if create_column else "reuse",
            "actions": actions,
            "already_enrolled": already_enrolled,
            "plan_digest": digest,
        }

    def plan(self) -> dict[str, Any]:
        self._require_database()
        with LibraryMutationLock(self.lock_path):
            return self._build_plan()

    def apply(self) -> dict[str, Any]:
        self._require_database()
        with LibraryMutationLock(self.lock_path):
            pending = self._pending_operation()
            if pending is not None:
                raise BookledgerError(
                    "recovery_required",
                    f"Operation {pending} is unfinished; run bookledger operations recover {pending} first.",
                    4,
                )
            plan = self._build_plan()
            if plan["column_action"] == "reuse" and not plan["actions"]:
                return {**plan, "operation_id": None, "applied": 0, "status": "already_enrolled"}
            operation_id = str(uuid4())
            steps = self._steps(plan)
            now = datetime.now(UTC).isoformat()
            with self.database.connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                try:
                    connection.execute(
                        "INSERT INTO operations(id, kind, plan_digest, state, created_at, updated_at) "
                        "VALUES (?, 'enroll', ?, 'applying', ?, ?)",
                        (operation_id, plan["plan_digest"], now, now),
                    )
                    for ordinal, step in enumerate(steps):
                        connection.execute(
                            "INSERT INTO operation_steps(operation_id, ordinal, target, preconditions_json, "
                            "intended_change_json, state) VALUES (?, ?, ?, ?, ?, 'pending')",
                            (
                                operation_id,
                                ordinal,
                                step["target"],
                                json.dumps(step["preconditions"], sort_keys=True),
                                json.dumps(step["intended_change"], sort_keys=True),
                            ),
                        )
                    connection.commit()
                except BaseException:
                    connection.rollback()
                    raise
            result = self._resume(operation_id)
            return {**plan, **result, "status": "completed"}

    def _steps(self, plan: dict[str, Any]) -> list[dict[str, Any]]:
        prefix = f"library:{self.profile.id}/column:{plan['column']}"
        steps: list[dict[str, Any]] = []
        if plan["column_action"] == "create":
            steps.append(
                {
                    "target": f"{prefix}/create",
                    "preconditions": {"column_exists": False, "library_path": str(self.profile.library_path.resolve())},
                    "intended_change": {
                        "action": "create_custom_column",
                        "label": plan["column"],
                        "name": "Bookledger ID",
                        "datatype": "text",
                        "is_multiple": False,
                    },
                }
            )
        for action in plan["actions"]:
            steps.append(
                {
                    "target": f"{prefix}/record:{action['calibre_record_id']}",
                    "preconditions": {
                        "calibre_record_id": action["calibre_record_id"],
                        "library_path": str(self.profile.library_path.resolve()),
                        "column_value": None,
                        "edition_id": action["edition_id"],
                        "edition_revision": action["expected_revision"],
                    },
                    "intended_change": {
                        "action": "set_custom",
                        "label": plan["column"],
                        "record_id": action["calibre_record_id"],
                        "value": action["edition_id"],
                    },
                }
            )
        return steps

    def _pending_operation(self) -> str | None:
        prefix = f"library:{self.profile.id}/%"
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT o.id FROM operations o JOIN operation_steps s ON s.operation_id=o.id "
                "WHERE o.kind IN ('enroll', 'import') AND o.state NOT IN ('completed', 'cancelled') "
                "AND s.target LIKE ? ORDER BY o.created_at LIMIT 1",
                (prefix,),
            ).fetchone()
        return str(row["id"]) if row is not None else None

    def _update_operation(self, operation_id: str, state: str, error: str | None = None) -> None:
        with self.database.connect() as connection:
            connection.execute(
                "UPDATE operations SET state=?, updated_at=?, error_summary=? WHERE id=?",
                (state, datetime.now(UTC).isoformat(), error[:2000] if error else None, operation_id),
            )

    def _complete_step(self, operation_id: str, ordinal: int, observed: dict[str, Any]) -> None:
        now = datetime.now(UTC).isoformat()
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                connection.execute(
                    "UPDATE operation_steps SET state='completed', observed_result_json=? "
                    "WHERE operation_id=? AND ordinal=?",
                    (json.dumps(observed, sort_keys=True), operation_id, ordinal),
                )
                connection.execute(
                    "UPDATE operations SET updated_at=? WHERE id=?", (now, operation_id)
                )
                connection.commit()
            except BaseException:
                connection.rollback()
                raise

    @staticmethod
    def _record(records: list[dict[str, Any]], record_id: str) -> dict[str, Any] | None:
        return next((record for record in records if str(record.get("id")) == record_id), None)

    def _resume(self, operation_id: str) -> dict[str, Any]:
        library_path = self.profile.library_path.resolve()
        with self.database.connect() as connection:
            operation = connection.execute(
                "SELECT kind, state FROM operations WHERE id=?", (operation_id,)
            ).fetchone()
            steps = connection.execute(
                "SELECT ordinal, target, preconditions_json, intended_change_json, state "
                "FROM operation_steps WHERE operation_id=? ORDER BY ordinal",
                (operation_id,),
            ).fetchall()
        if operation is None or operation["kind"] != "enroll" or not steps:
            raise NotFoundError(f"Enrollment operation {operation_id!r} was not found.")
        if any(preconditions.get("library_path") != str(library_path) for preconditions in (json.loads(step["preconditions_json"]) for step in steps)):
            raise ReviewRequiredError("Configured Calibre library path changed since this enrollment operation was planned.")
        if not any(str(step["target"]).startswith(f"library:{self.profile.id}/") for step in steps):
            raise NotFoundError(f"Enrollment operation {operation_id!r} belongs to another profile.")
        completed = 0
        try:
            for step in steps:
                ordinal = int(step["ordinal"])
                if step["state"] == "completed":
                    completed += 1
                    continue
                preconditions = json.loads(step["preconditions_json"])
                intended = json.loads(step["intended_change_json"])
                if intended["action"] == "create_custom_column":
                    columns = self.calibre.custom_columns(library_path)
                    column = columns.get(intended["label"])
                    if column is None:
                        self.calibre.add_custom_column(
                            library_path,
                            intended["label"],
                            intended["name"],
                            intended["datatype"],
                        )
                        columns = self.calibre.custom_columns(library_path)
                        column = columns.get(intended["label"])
                    if column is None or not self._compatible_column(column):
                        raise ReviewRequiredError(
                            f"Calibre column #{intended['label']} was not created as a single-value text column."
                        )
                    self._complete_step(
                        operation_id,
                        ordinal,
                        {"column": column.label, "datatype": column.datatype, "is_multiple": column.is_multiple},
                    )
                elif intended["action"] == "set_custom":
                    label = intended["label"]
                    columns = self.calibre.custom_columns(library_path)
                    column = columns.get(label)
                    if column is None or not self._compatible_column(column):
                        raise ReviewRequiredError(f"Required compatible Calibre column #{label} is missing.")
                    records = self.calibre.list_records(library_path, label)
                    record_id = str(intended["record_id"])
                    record = self._record(records, record_id)
                    if record is None:
                        raise ReviewRequiredError(f"Calibre record {record_id} disappeared during enrollment.")
                    current_value = record.get(f"*{label}")
                    desired = str(intended["value"])
                    if current_value in (None, ""):
                        with self.database.connect() as connection:
                            edition = connection.execute(
                                "SELECT revision, status FROM editions WHERE id=? AND library_id=?",
                                (preconditions["edition_id"], str(self.profile.id)),
                            ).fetchone()
                        if (
                            edition is None
                            or int(edition["revision"]) != int(preconditions["edition_revision"])
                            or edition["status"] != "active"
                        ):
                            raise ReviewRequiredError(
                                f"Local edition {preconditions['edition_id']} changed after the enrollment plan."
                            )
                        self.calibre.set_custom(library_path, record_id, label, desired)
                        records = self.calibre.list_records(library_path, label)
                        record = self._record(records, record_id)
                        current_value = record.get(f"*{label}") if record is not None else None
                    observed_value: str | None = None
                    if current_value not in (None, ""):
                        try:
                            observed_value = str(UUID(str(current_value)))
                        except (ValueError, TypeError, AttributeError):
                            observed_value = None
                    if observed_value != desired:
                        raise ReviewRequiredError(
                            f"Calibre record {record_id} does not contain the intended Bookledger UUID after enrollment."
                        )
                    self._complete_step(
                        operation_id,
                        ordinal,
                        {"record_id": record_id, "column": label, "value": desired},
                    )
                else:
                    raise BookledgerError("invalid_operation", "Enrollment journal contains an unknown step type.", 4)
                completed += 1
            self._update_operation(operation_id, "completed")
        except ReviewRequiredError as error:
            self._update_operation(operation_id, "needs_review", error.message)
            raise
        except BookledgerError as error:
            self._update_operation(operation_id, "recovery_required", error.message)
            raise BookledgerError(
                "recovery_required",
                f"Enrollment operation {operation_id} needs reconciliation: {error.message}",
                4,
            ) from error
        return {"operation_id": operation_id, "applied": completed}

    def recover(self, operation_id: str) -> dict[str, Any]:
        self._require_database()
        try:
            normalized_id = str(UUID(operation_id))
        except ValueError as error:
            raise ConfigError(f"Invalid enrollment operation UUID: {operation_id!r}.") from error
        with LibraryMutationLock(self.lock_path):
            if self._pending_operation() != normalized_id:
                with self.database.connect() as connection:
                    row = connection.execute(
                        "SELECT state FROM operations WHERE id=? AND kind='enroll'", (normalized_id,)
                    ).fetchone()
                if row is None:
                    raise NotFoundError(f"Enrollment operation {normalized_id!r} was not found.")
                if row["state"] == "completed":
                    return {"operation_id": normalized_id, "applied": 0, "status": "already_completed"}
                raise NotFoundError(f"Enrollment operation {normalized_id!r} does not belong to this profile.")
            result = self._resume(normalized_id)
            return {**result, "status": "completed"}
