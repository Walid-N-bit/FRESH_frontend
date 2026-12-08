"""SQLite persistence for experiment metadata and configuration snapshots."""

from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path

from shared.schemas import ExperimentConfig, ExperimentRecord, ExperimentStatus

_SCHEMA = """
CREATE TABLE IF NOT EXISTS experiments (
    experiment_id TEXT PRIMARY KEY,
    client_id TEXT NOT NULL,
    name TEXT NOT NULL,
    status TEXT NOT NULL,
    config_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    started_at TEXT,
    stopped_at TEXT,
    error TEXT
);
CREATE INDEX IF NOT EXISTS idx_experiments_created ON experiments (created_at DESC);
"""


class ExperimentStore:
    def __init__(self, db_path: str | Path) -> None:
        self.db_path = str(db_path)
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        with self._connect() as conn:
            conn.executescript(_SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    def create(self, record: ExperimentRecord) -> ExperimentRecord:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO experiments
                    (experiment_id, client_id, name, status, config_json,
                     created_at, started_at, stopped_at, error)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.experiment_id,
                    record.client_id,
                    record.name,
                    record.status.value,
                    record.config.model_dump_json(),
                    record.created_at,
                    record.started_at,
                    record.stopped_at,
                    record.error,
                ),
            )
        return record

    def get(self, experiment_id: str) -> ExperimentRecord | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM experiments WHERE experiment_id = ?", (experiment_id,)
            ).fetchone()
        return self._row_to_record(row) if row else None

    def list(self, limit: int = 200) -> list[ExperimentRecord]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM experiments ORDER BY created_at DESC LIMIT ?", (int(limit),)
            ).fetchall()
        return [self._row_to_record(row) for row in rows]

    def update_status(
        self,
        experiment_id: str,
        status: ExperimentStatus,
        *,
        started_at: str | None = None,
        stopped_at: str | None = None,
        error: str | None = None,
        reset_stopped: bool = False,
    ) -> ExperimentRecord | None:
        assignments = ["status = ?"]
        params: list[object] = [status.value]
        if reset_stopped:
            assignments.append("stopped_at = NULL")
        if started_at is not None:
            assignments.append("started_at = ?")
            params.append(started_at)
        if stopped_at is not None:
            assignments.append("stopped_at = ?")
            params.append(stopped_at)
        if error is not None:
            assignments.append("error = ?")
            params.append(error)
        elif status != ExperimentStatus.FAILED:
            assignments.append("error = NULL")
        params.append(experiment_id)
        with self._lock, self._connect() as conn:
            conn.execute(
                f"UPDATE experiments SET {', '.join(assignments)} WHERE experiment_id = ?",
                params,
            )
        return self.get(experiment_id)

    def counts(self) -> dict[str, int]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) AS count FROM experiments GROUP BY status"
            ).fetchall()
        return {row["status"]: int(row["count"]) for row in rows}

    def delete(self, experiment_id: str) -> bool:
        with self._lock, self._connect() as conn:
            cursor = conn.execute(
                "DELETE FROM experiments WHERE experiment_id = ?", (experiment_id,)
            )
            return cursor.rowcount > 0

    @staticmethod
    def _row_to_record(row: sqlite3.Row) -> ExperimentRecord:
        return ExperimentRecord(
            experiment_id=row["experiment_id"],
            client_id=row["client_id"],
            name=row["name"],
            status=ExperimentStatus(row["status"]),
            config=ExperimentConfig.model_validate(json.loads(row["config_json"])),
            created_at=row["created_at"],
            started_at=row["started_at"],
            stopped_at=row["stopped_at"],
            error=row["error"],
        )
