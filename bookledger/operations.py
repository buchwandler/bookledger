from __future__ import annotations

import json
import re
from typing import Any
from uuid import UUID

from bookledger.catalog.enrollment import EnrollmentService
from bookledger.config import Profile
from bookledger.errors import ConfigError, NotFoundError
from bookledger.import_plan import ImportPlanService
from bookledger.storage.db import Database


class OperationService:
    def __init__(self, database: Database, profile: Profile) -> None:
        self.database = database
        self.profile = profile

    def _require_database(self) -> None:
        health = self.database.health()
        if not health["exists"] or health["integrity"] != "ok" or not health["schema_current"]:
            raise ConfigError("A healthy initialized Bookledger database is required for operations.")

    def _visible_sql(self) -> str:
        return (
            "(EXISTS (SELECT 1 FROM operation_steps s WHERE s.operation_id=o.id AND s.target LIKE ?) "
            "OR EXISTS (SELECT 1 FROM import_plans p WHERE p.digest=o.plan_digest AND p.library_id=?))"
        )

    def _visible_parameters(self) -> tuple[str, str]:
        return (f"library:{self.profile.id}/%", str(self.profile.id))

    def list(self, limit: int = 50) -> list[dict[str, Any]]:
        self._require_database()
        if not 1 <= limit <= 100:
            raise ConfigError("Operation list limit must be between 1 and 100.")
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT o.id, o.kind, o.state, o.created_at, o.updated_at, o.error_summary, "
                "(SELECT COUNT(*) FROM operation_steps s WHERE s.operation_id=o.id) AS step_count "
                f"FROM operations o WHERE {self._visible_sql()} ORDER BY o.created_at DESC LIMIT ?",
                (*self._visible_parameters(), limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def show(self, identifier: str) -> dict[str, Any]:
        self._require_database()
        if not re.fullmatch(r"[0-9a-fA-F-]{1,36}", identifier):
            raise ConfigError("Operation ID must be a UUID or UUID prefix.")
        with self.database.connect() as connection:
            rows = connection.execute(
                f"SELECT o.* FROM operations o WHERE o.id LIKE ? AND {self._visible_sql()} ORDER BY o.created_at DESC",
                (f"{identifier.lower()}%", *self._visible_parameters()),
            ).fetchall()
            if not rows:
                raise NotFoundError(f"Operation not found: {identifier}")
            if len(rows) > 1:
                raise ConfigError(f"Operation identifier is ambiguous: {identifier}")
            operation = dict(rows[0])
            steps = connection.execute(
                "SELECT ordinal, target, preconditions_json, intended_change_json, observed_result_json, state "
                "FROM operation_steps WHERE operation_id=? ORDER BY ordinal",
                (operation["id"],),
            ).fetchall()
        operation["steps"] = [
            {
                "ordinal": int(step["ordinal"]),
                "target": str(step["target"]),
                "preconditions": json.loads(step["preconditions_json"]),
                "intended_change": json.loads(step["intended_change_json"]),
                "observed_result": json.loads(step["observed_result_json"]) if step["observed_result_json"] else None,
                "state": str(step["state"]),
            }
            for step in steps
        ]
        return operation

    def recover(self, identifier: str) -> dict[str, Any]:
        try:
            operation_id = str(UUID(identifier))
        except ValueError as error:
            raise ConfigError(f"Invalid operation UUID: {identifier!r}.") from error
        operation = self.show(operation_id)
        if operation["state"] == "completed":
            return {"operation_id": operation_id, "applied": 0, "status": "already_completed"}
        if operation["kind"] == "import":
            return ImportPlanService(self.database, self.profile).recover(operation_id)
        if operation["kind"] == "enroll":
            return EnrollmentService(self.database, self.profile).recover(operation_id)
        raise ConfigError(f"Recovery is not implemented for operation kind {operation['kind']!r}.")


