"""Local, durable event outbox for experimental records."""

from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path
from typing import Any, Iterable

from shared.schemas import EventType, LOCAL_ONLY_EVENT_TYPES, StoredEvent
from shared.utils import new_event_id, utc_now_iso


_SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    event_id TEXT PRIMARY KEY,
    event_type TEXT NOT NULL,
    experiment_id TEXT,
    client_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    uploaded INTEGER NOT NULL DEFAULT 0,
    uploaded_at TEXT,
    upload_attempts INTEGER NOT NULL DEFAULT 0,
    last_upload_error TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_pending ON events (uploaded, created_at);
CREATE INDEX IF NOT EXISTS idx_events_experiment ON events (experiment_id, created_at);
CREATE INDEX IF NOT EXISTS idx_events_type ON events (event_type, created_at);
"""


class EventStore:
    """SQLite-backed outbox.

    Events are appended immediately and retained until the cloud backend
    acknowledges their persistence.  Inserting the same ``event_id`` twice is a
    no-op, which makes retries safe.
    """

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

    def add_event(
        self,
        event_type: EventType | str,
        client_id: str,
        payload: dict[str, Any],
        experiment_id: str | None = None,
        event_id: str | None = None,
        created_at: str | None = None,
    ) -> str:
        event_id = event_id or new_event_id()
        created_at = created_at or utc_now_iso()
        event_type_value = event_type.value if isinstance(event_type, EventType) else str(event_type)
        # Events with no cloud representation are kept for monitoring but are
        # not part of the upload backlog.
        local_only = event_type_value in {t.value for t in LOCAL_ONLY_EVENT_TYPES}
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO events
                    (event_id, event_type, experiment_id, client_id, created_at,
                     payload_json, uploaded, uploaded_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event_id,
                    event_type_value,
                    experiment_id,
                    client_id,
                    created_at,
                    json.dumps(payload, separators=(",", ":")),
                    1 if local_only else 0,
                    created_at if local_only else None,
                ),
            )
        return event_id

    def add_many(self, events: Iterable[StoredEvent]) -> int:
        rows = [
            (
                event.event_id,
                event.event_type.value,
                event.experiment_id,
                event.client_id,
                event.created_at,
                event.payload,
                1 if event.event_type in LOCAL_ONLY_EVENT_TYPES else 0,
                event.created_at if event.event_type in LOCAL_ONLY_EVENT_TYPES else None,
            )
            for event in events
        ]
        if not rows:
            return 0
        with self._lock, self._connect() as conn:
            before = conn.total_changes
            conn.executemany(
                """
                INSERT OR IGNORE INTO events
                    (event_id, event_type, experiment_id, client_id, created_at,
                     payload_json, uploaded, uploaded_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (eid, etype, exp, client, created, json.dumps(payload, separators=(",", ":")), uploaded, uploaded_at)
                    for eid, etype, exp, client, created, payload, uploaded, uploaded_at in rows
                ],
            )
            return conn.total_changes - before

    def pending(self, limit: int = 200, experiment_id: str | None = None) -> list[StoredEvent]:
        query = "SELECT * FROM events WHERE uploaded = 0"
        params: list[Any] = []
        if experiment_id:
            # Only drain records that belong to the experiment whose client
            # token is currently loaded (or records with no association).
            query += " AND (experiment_id = ? OR experiment_id IS NULL)"
            params.append(experiment_id)
        query += " ORDER BY created_at ASC, rowid ASC LIMIT ?"
        params.append(int(limit))
        with self._lock, self._connect() as conn:
            rows = conn.execute(query, params).fetchall()
        return [self._row_to_event(row) for row in rows]

    def mark_uploaded(self, event_ids: Iterable[str]) -> int:
        ids = list(event_ids)
        if not ids:
            return 0
        marker = utc_now_iso()
        with self._lock, self._connect() as conn:
            conn.executemany(
                "UPDATE events SET uploaded = 1, uploaded_at = ?, last_upload_error = NULL "
                "WHERE event_id = ?",
                [(marker, event_id) for event_id in ids],
            )
        return len(ids)

    def discard_unscoped_pending_probes(self) -> int:
        """Drop probe records captured outside an experiment.

        They have no experiment association, so they cannot be attributed on
        the server (which derives the experiment from the client token).  This
        also clears leftovers from earlier client versions that probed and
        queued records while idle.
        """

        with self._lock, self._connect() as conn:
            cursor = conn.execute(
                """
                UPDATE events
                SET uploaded = 1, uploaded_at = ?,
                    last_upload_error = 'discarded: probe recorded outside an experiment'
                WHERE uploaded = 0 AND event_type = 'probe' AND experiment_id IS NULL
                """,
                (utc_now_iso(),),
            )
            return cursor.rowcount

    def record_upload_attempt(self, event_ids: Iterable[str], error: str | None) -> None:
        ids = list(event_ids)
        if not ids:
            return
        with self._lock, self._connect() as conn:
            conn.executemany(
                "UPDATE events SET upload_attempts = upload_attempts + 1, "
                "last_upload_error = ? WHERE event_id = ? AND uploaded = 0",
                [(error, event_id) for event_id in ids],
            )

    def stats(self) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT
                    COUNT(*) AS total,
                    SUM(CASE WHEN uploaded = 0 THEN 1 ELSE 0 END) AS pending,
                    SUM(CASE WHEN uploaded = 1 THEN 1 ELSE 0 END) AS uploaded,
                    MAX(CASE WHEN uploaded = 1 THEN uploaded_at END) AS last_uploaded_at,
                    MAX(CASE WHEN uploaded = 0 THEN created_at END) AS oldest_pending_at
                FROM events
                """
            ).fetchone()
        return {
            "total": int(row["total"] or 0),
            "pending": int(row["pending"] or 0),
            "uploaded": int(row["uploaded"] or 0),
            "last_uploaded_at": row["last_uploaded_at"],
            "oldest_pending_at": row["oldest_pending_at"],
        }

    def recent(
        self,
        limit: int = 100,
        event_type: EventType | str | None = None,
        experiment_id: str | None = None,
    ) -> list[StoredEvent]:
        clauses: list[str] = []
        params: list[Any] = []
        if event_type is not None:
            clauses.append("event_type = ?")
            params.append(event_type.value if isinstance(event_type, EventType) else event_type)
        if experiment_id is not None:
            clauses.append("experiment_id = ?")
            params.append(experiment_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(int(limit))
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM events {where} ORDER BY created_at DESC, rowid DESC LIMIT ?",
                params,
            ).fetchall()
        return [self._row_to_event(row) for row in rows]

    def experiment_events(self, experiment_id: str, limit: int = 100_000) -> list[StoredEvent]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM events WHERE experiment_id = ?
                ORDER BY created_at ASC, rowid ASC LIMIT ?
                """,
                (experiment_id, int(limit)),
            ).fetchall()
        return [self._row_to_event(row) for row in rows]

    def pending_for_experiment(self, experiment_id: str, limit: int = 200) -> list[StoredEvent]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM events WHERE uploaded = 0 AND experiment_id = ?
                ORDER BY created_at ASC, rowid ASC LIMIT ?
                """,
                (experiment_id, int(limit)),
            ).fetchall()
        return [self._row_to_event(row) for row in rows]

    @staticmethod
    def _row_to_event(row: sqlite3.Row) -> StoredEvent:
        return StoredEvent(
            event_id=row["event_id"],
            event_type=EventType(row["event_type"]),
            experiment_id=row["experiment_id"],
            client_id=row["client_id"],
            created_at=row["created_at"],
            payload=json.loads(row["payload_json"]),
        )


def event_to_dict(event: StoredEvent) -> dict[str, Any]:
    return event.model_dump(mode="json")
