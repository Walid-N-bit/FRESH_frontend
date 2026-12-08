"""A small reference implementation of the cloud backend API.

This is *not* the production cloud backend.  It implements the subset of
``server_api.json`` that the client uses, so that the client can be run and
integration-tested without external infrastructure:

* user registration/login and bearer sessions,
* client registration (per-experiment client token),
* path registration,
* experiment lifecycle (create/start/stop/status),
* application-data reception (``POST /data``),
* measurement and probe ingestion (``POST /measurements/batch`` and
  ``POST /measurements/probes/batch``),
* results, events, and export.

Run with::

    python tools/mock_cloud.py --port 9000
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# Allow direct execution (``python tools/mock_cloud.py``) in addition to
# ``python -m tools.mock_cloud``.
if __package__ in (None, "") and str(Path(__file__).resolve().parents[1]) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import FastAPI, Header, HTTPException, Query, Request
from pydantic import ValidationError

from shared.schemas import MeasurementRecord, ProbeObservationCreate

DEFAULT_PAGE = 100
MAX_PAGE = 1000


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def new_uuid() -> str:
    return str(uuid.uuid4())


def parse_uuid(value: str, field: str) -> str:
    try:
        return str(uuid.UUID(str(value)))
    except (ValueError, TypeError, AttributeError) as exc:
        raise HTTPException(
            status_code=422,
            detail=[
                {
                    "loc": ["query" if field != "id" else "path", field],
                    "msg": "Input should be a valid UUID",
                    "type": "uuid_parsing",
                }
            ],
        ) from exc


def password_hash(password: str) -> str:
    return hashlib.sha256(password.encode()).hexdigest()


class CloudStore:
    """Generic JSON record store backed by SQLite."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = str(db_path)
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS records (
                    kind TEXT NOT NULL,
                    id TEXT NOT NULL,
                    json TEXT NOT NULL,
                    PRIMARY KEY (kind, id)
                );
                """
            )

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10.0)
        conn.row_factory = sqlite3.Row
        return conn

    def put(self, kind: str, obj: dict[str, Any]) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO records (kind, id, json) VALUES (?, ?, ?)",
                (kind, obj["id"], json.dumps(obj, separators=(",", ":"))),
            )
        return obj

    def get(self, kind: str, record_id: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT json FROM records WHERE kind = ? AND id = ?", (kind, record_id)
            ).fetchone()
        return json.loads(row["json"]) if row else None

    def all(self, kind: str) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT json FROM records WHERE kind = ?", (kind,)
            ).fetchall()
        return [json.loads(row["json"]) for row in rows]

    def find(self, kind: str, **criteria: Any) -> list[dict[str, Any]]:
        return [
            item
            for item in self.all(kind)
            if all(item.get(key) == value for key, value in criteria.items())
        ]

    def delete(self, kind: str, record_id: str) -> bool:
        with self._lock, self._connect() as conn:
            cursor = conn.execute(
                "DELETE FROM records WHERE kind = ? AND id = ?", (kind, record_id)
            )
            return cursor.rowcount > 0

    def counts(self) -> dict[str, Any]:
        return {
            kind: len(self.all(kind))
            for kind in (
                "experiment",
                "client",
                "path",
                "update",
                "decision",
                "transmission",
                "reception",
                "probe",
            )
        }


def _token(kind: str, record_id: str) -> str:
    return f"{kind}:{record_id}"


def _bearer(authorization: str | None) -> str | None:
    if not authorization:
        return None
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token:
        return None
    return token.strip()


def create_app(db_path: str | Path) -> FastAPI:
    store = CloudStore(db_path)

    def require_user(authorization: str | None) -> dict[str, Any]:
        token = _bearer(authorization)
        if not token or not token.startswith("user:"):
            raise HTTPException(status_code=401, detail="Not authenticated")
        user = store.get("user", token.split(":", 1)[1])
        if user is None or not user.get("is_active", True):
            raise HTTPException(status_code=401, detail="Invalid user token")
        return user

    def require_client(authorization: str | None) -> dict[str, Any]:
        token = _bearer(authorization)
        if not token or not token.startswith("client:"):
            raise HTTPException(status_code=401, detail="Not authenticated")
        client = store.get("client", token.split(":", 1)[1])
        if client is None:
            raise HTTPException(status_code=401, detail="Invalid client token")
        return client

    def owned_experiment(experiment_id: str, user: dict[str, Any]) -> dict[str, Any]:
        experiment = store.get("experiment", parse_uuid(experiment_id, "experiment_id"))
        if experiment is None or experiment["user_id"] != user["id"]:
            raise HTTPException(status_code=404, detail="Experiment not found")
        return experiment

    def paginate(items: list[Any], limit: int, offset: int) -> list[Any]:
        return items[offset : offset + limit]

    def experiment_client_ids(experiment_id: str) -> set[str]:
        return {client["id"] for client in store.find("client", experiment_id=experiment_id)}

    def experiment_updates(experiment_id: str, client_id: str | None = None) -> list[dict[str, Any]]:
        updates = [
            update
            for update in store.all("update")
            if update.get("experiment_id") == experiment_id
            and (client_id is None or update.get("client_id") == client_id)
        ]
        return sorted(updates, key=lambda item: (item.get("created_at") or "", item["id"]))

    def experiment_paths(experiment_id: str) -> list[dict[str, Any]]:
        client_ids = experiment_client_ids(experiment_id)
        return [
            path for path in store.all("path") if path.get("client_id") in client_ids
        ]

    def experiment_events(experiment_id: str) -> dict[str, list[dict[str, Any]]]:
        updates = experiment_updates(experiment_id)
        update_ids = {update["id"] for update in updates}
        client_ids = experiment_client_ids(experiment_id)
        decisions = [d for d in store.all("decision") if d.get("update_id") in update_ids]
        transmissions = [t for t in store.all("transmission") if t.get("update_id") in update_ids]
        transmission_ids = {t["id"] for t in transmissions}
        receptions = [
            r
            for r in store.all("reception")
            if r.get("update_id") in update_ids or r.get("transmission_id") in transmission_ids
        ]
        probes = [p for p in store.all("probe") if p.get("client_id") in client_ids]
        sort_key = lambda item: (item.get("created_at") or item.get("server_received_at") or "", item.get("id", ""))
        return {
            "updates": sorted(updates, key=sort_key),
            "decisions": sorted(decisions, key=sort_key),
            "transmissions": sorted(transmissions, key=sort_key),
            "receptions": sorted(receptions, key=sort_key),
            "probe_observations": sorted(probes, key=sort_key),
        }

    def experiment_read(experiment: dict[str, Any]) -> dict[str, Any]:
        return {
            key: experiment[key]
            for key in (
                "id",
                "user_id",
                "name",
                "description",
                "status",
                "configuration",
                "algorithm_version",
                "started_at",
                "ended_at",
                "created_at",
            )
        }

    def experiment_counts(experiment_id: str) -> dict[str, int]:
        events = experiment_events(experiment_id)
        return {
            "clients": len(experiment_client_ids(experiment_id)),
            "paths": len(experiment_paths(experiment_id)),
            "updates": len(events["updates"]),
            "decisions": len(events["decisions"]),
            "transmissions": len(events["transmissions"]),
            "receptions": len(events["receptions"]),
            "probe_observations": len(events["probe_observations"]),
        }

    def experiment_totals(experiment_id: str) -> dict[str, int]:
        events = experiment_events(experiment_id)
        return {
            "transmitted_payload_bytes": sum(
                int(t.get("payload_size") or 0) for t in events["transmissions"]
            ),
            "received_payload_bytes": sum(
                int(r.get("payload_size") or 0) for r in events["receptions"]
            ),
        }

    app = FastAPI(title="FRESH Mock Cloud", version="0.1.0")
    app.state.store = store

    # ------------------------------------------------------------------ meta

    @app.get("/")
    async def root() -> dict[str, str]:
        return {"message": "OK", "service": "fresh-mock-cloud"}

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    # ----------------------------------------------------------------- users

    @app.post("/users/register", status_code=201)
    async def register_user(payload: dict[str, Any]) -> dict[str, Any]:
        username = str(payload.get("username") or "").strip()
        password = str(payload.get("password") or "")
        if not (3 <= len(username) <= 32) or not (8 <= len(password) <= 128):
            raise HTTPException(status_code=422, detail="Invalid username or password")
        if store.find("user", username=username):
            raise HTTPException(status_code=400, detail="Username already registered")
        user = {
            "id": new_uuid(),
            "username": username,
            "password_hash": password_hash(password),
            "created_at": now_iso(),
            "is_active": True,
        }
        store.put("user", user)
        return {
            "id": user["id"],
            "username": user["username"],
            "created_at": user["created_at"],
            "is_active": user["is_active"],
        }

    @app.post("/users/login")
    async def login(request: Request) -> dict[str, Any]:
        form = await request.form()
        username = str(form.get("username") or "")
        password = str(form.get("password") or "")
        matches = store.find("user", username=username)
        if not matches or matches[0]["password_hash"] != password_hash(password):
            raise HTTPException(status_code=401, detail="Incorrect username or password")
        if not matches[0].get("is_active", True):
            raise HTTPException(status_code=400, detail="Inactive user")
        return {"access_token": _token("user", matches[0]["id"]), "token_type": "bearer"}

    @app.get("/users/me")
    async def read_current_user(
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        user = require_user(authorization)
        return {
            "id": user["id"],
            "username": user["username"],
            "created_at": user["created_at"],
            "is_active": user["is_active"],
        }

    # --------------------------------------------------------------- clients

    @app.post("/clients/register", status_code=201)
    async def register_client(payload: dict[str, Any]) -> dict[str, Any]:
        experiment_id = parse_uuid(str(payload.get("experiment_id") or ""), "experiment_id")
        experiment = store.get("experiment", experiment_id)
        if experiment is None:
            raise HTTPException(status_code=404, detail="Experiment not found")
        client_name = str(payload.get("client_name") or "")[:128]
        if not client_name:
            raise HTTPException(status_code=422, detail="client_name is required")
        client = {
            "id": new_uuid(),
            "experiment_id": experiment_id,
            "client_name": client_name,
            "os_name": payload.get("os_name"),
            "os_version": payload.get("os_version"),
            "client_version": payload.get("client_version"),
            "registered_at": now_iso(),
        }
        store.put("client", client)
        return {"client": client, "client_token": _token("client", client["id"])}

    @app.get("/clients")
    async def list_clients(
        experiment_id: str = Query(...),
        authorization: str | None = Header(default=None),
    ) -> list[dict[str, Any]]:
        user = require_user(authorization)
        owned_experiment(experiment_id, user)
        clients = store.find("client", experiment_id=parse_uuid(experiment_id, "experiment_id"))
        return [
            {key: value for key, value in client.items() if key != "token"}
            for client in clients
        ]

    @app.get("/clients/{client_id}")
    async def get_client(
        client_id: str, authorization: str | None = Header(default=None)
    ) -> dict[str, Any]:
        require_user(authorization)
        client = store.get("client", parse_uuid(client_id, "client_id"))
        if client is None:
            raise HTTPException(status_code=404, detail="Client not found")
        return client

    # ----------------------------------------------------------------- paths

    @app.post("/paths", status_code=201)
    async def create_path(
        payload: dict[str, Any],
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        client = require_client(authorization)
        identifier = str(payload.get("path_identifier") or "")[:64]
        if not identifier:
            raise HTTPException(status_code=422, detail="path_identifier is required")
        path = {
            "id": new_uuid(),
            "client_id": client["id"],
            "path_identifier": identifier,
            "interface_name": payload.get("interface_name"),
            "technology": payload.get("technology"),
            "source_address": payload.get("source_address"),
            "created_at": now_iso(),
        }
        store.put("path", path)
        return path

    @app.get("/clients/{client_id}/paths")
    async def list_client_paths(
        client_id: str, authorization: str | None = Header(default=None)
    ) -> list[dict[str, Any]]:
        require_user(authorization)
        return store.find("path", client_id=parse_uuid(client_id, "client_id"))

    @app.patch("/paths/{path_id}")
    async def update_path(
        path_id: str,
        payload: dict[str, Any],
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        client = require_client(authorization)
        path = store.get("path", parse_uuid(path_id, "path_id"))
        if path is None or path["client_id"] != client["id"]:
            raise HTTPException(status_code=404, detail="Path not found")
        for field in ("path_identifier", "interface_name", "technology", "source_address"):
            if field in payload:
                path[field] = payload[field]
        store.put("path", path)
        return path

    @app.delete("/paths/{path_id}", status_code=204)
    async def delete_path(
        path_id: str, authorization: str | None = Header(default=None)
    ) -> None:
        client = require_client(authorization)
        path = store.get("path", parse_uuid(path_id, "path_id"))
        if path is None or path["client_id"] != client["id"]:
            raise HTTPException(status_code=404, detail="Path not found")
        store.delete("path", path["id"])

    # ----------------------------------------------------------- experiments

    @app.post("/experiments", status_code=201)
    async def create_experiment(
        payload: dict[str, Any],
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        user = require_user(authorization)
        name = str(payload.get("name") or "")[:128]
        if not name:
            raise HTTPException(status_code=422, detail="name is required")
        experiment = {
            "id": new_uuid(),
            "user_id": user["id"],
            "name": name,
            "description": payload.get("description"),
            "status": "created",
            "configuration": payload.get("configuration") or {},
            "algorithm_version": payload.get("algorithm_version"),
            "started_at": None,
            "ended_at": None,
            "created_at": now_iso(),
        }
        store.put("experiment", experiment)
        return experiment_read(experiment)

    @app.get("/experiments")
    async def list_experiments(
        authorization: str | None = Header(default=None),
    ) -> list[dict[str, Any]]:
        user = require_user(authorization)
        return [
            experiment_read(experiment)
            for experiment in store.find("experiment", user_id=user["id"])
        ]

    @app.get("/experiments/{experiment_id}")
    async def get_experiment(
        experiment_id: str, authorization: str | None = Header(default=None)
    ) -> dict[str, Any]:
        user = require_user(authorization)
        return experiment_read(owned_experiment(experiment_id, user))

    @app.patch("/experiments/{experiment_id}")
    async def update_experiment(
        experiment_id: str,
        payload: dict[str, Any],
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        user = require_user(authorization)
        experiment = owned_experiment(experiment_id, user)
        for field in ("name", "description", "configuration", "algorithm_version"):
            if field in payload:
                experiment[field] = payload[field]
        store.put("experiment", experiment)
        return experiment_read(experiment)

    @app.post("/experiments/{experiment_id}/start")
    async def start_experiment(
        experiment_id: str, authorization: str | None = Header(default=None)
    ) -> dict[str, Any]:
        user = require_user(authorization)
        experiment = owned_experiment(experiment_id, user)
        if experiment["status"] == "running":
            return experiment_read(experiment)
        experiment["status"] = "running"
        experiment["started_at"] = experiment["started_at"] or now_iso()
        experiment["ended_at"] = None
        store.put("experiment", experiment)
        return experiment_read(experiment)

    @app.post("/experiments/{experiment_id}/stop")
    async def stop_experiment(
        experiment_id: str, authorization: str | None = Header(default=None)
    ) -> dict[str, Any]:
        user = require_user(authorization)
        experiment = owned_experiment(experiment_id, user)
        experiment["status"] = "stopped"
        experiment["ended_at"] = now_iso()
        store.put("experiment", experiment)
        return experiment_read(experiment)

    @app.post("/experiments/{experiment_id}/abort")
    async def abort_experiment(
        experiment_id: str, authorization: str | None = Header(default=None)
    ) -> dict[str, Any]:
        user = require_user(authorization)
        experiment = owned_experiment(experiment_id, user)
        experiment["status"] = "aborted"
        experiment["ended_at"] = now_iso()
        store.put("experiment", experiment)
        return experiment_read(experiment)

    @app.get("/experiments/{experiment_id}/status")
    async def get_experiment_status(
        experiment_id: str, authorization: str | None = Header(default=None)
    ) -> dict[str, Any]:
        user = require_user(authorization)
        experiment = owned_experiment(experiment_id, user)
        return {
            "id": experiment["id"],
            "status": experiment["status"],
            "started_at": experiment["started_at"],
            "ended_at": experiment["ended_at"],
        }

    @app.get("/experiments/{experiment_id}/events")
    async def get_experiment_events(
        experiment_id: str, authorization: str | None = Header(default=None)
    ) -> dict[str, Any]:
        user = require_user(authorization)
        owned_experiment(experiment_id, user)
        return experiment_events(parse_uuid(experiment_id, "experiment_id"))

    @app.get("/experiments/{experiment_id}/results")
    async def get_experiment_results(
        experiment_id: str, authorization: str | None = Header(default=None)
    ) -> dict[str, Any]:
        user = require_user(authorization)
        experiment = owned_experiment(experiment_id, user)
        return {
            "experiment": experiment_read(experiment),
            "counts": experiment_counts(experiment["id"]),
            "totals": experiment_totals(experiment["id"]),
        }

    @app.get("/experiments/{experiment_id}/export")
    async def export_experiment(
        experiment_id: str, authorization: str | None = Header(default=None)
    ) -> dict[str, Any]:
        user = require_user(authorization)
        experiment = owned_experiment(experiment_id, user)
        events = experiment_events(experiment["id"])
        clients = store.find("client", experiment_id=experiment["id"])
        return {
            "experiment": experiment_read(experiment),
            "clients": clients,
            "paths": experiment_paths(experiment["id"]),
            **events,
        }

    # ------------------------------------------------------------------ data

    @app.post("/data")
    async def receive_data(
        request: Request,
        update_id: uuid.UUID = Query(...),
        transmission_id: uuid.UUID = Query(...),
        path_identifier: str = Query(..., min_length=1, max_length=64),
        checksum_sha256: str | None = Query(default=None),
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        client = require_client(authorization)
        body = await request.body()
        received_at = now_iso()
        digest = hashlib.sha256(body).hexdigest()
        integrity_valid = None
        if checksum_sha256 is not None:
            integrity_valid = digest == checksum_sha256
            if not integrity_valid:
                raise HTTPException(status_code=422, detail="Checksum mismatch")
        reception = {
            "id": new_uuid(),
            "event_id": new_uuid(),
            "update_id": str(update_id),
            "client_id": client["id"],
            "transmission_id": str(transmission_id),
            "path_id": None,
            "path_identifier": path_identifier,
            "reception_time": received_at,
            "payload_size": len(body),
            "integrity_valid": integrity_valid,
            "server_received_at": received_at,
        }
        store.put("reception", reception)
        return {
            "status": "received",
            "update_id": str(update_id),
            "transmission_id": str(transmission_id),
            "path_identifier": path_identifier,
            "server_received_at": received_at,
            "received_payload_size": len(body),
            "integrity_valid": integrity_valid,
            "checksum_sha256": digest,
        }

    # ---------------------------------------------------------- measurements

    @app.post("/measurements/batch", status_code=201)
    async def ingest_measurements(
        records: list[dict[str, Any]],
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        client = require_client(authorization)
        experiment_id = client["experiment_id"]
        updates_created = decisions_created = transmissions_created = receptions_created = duplicates = 0
        for raw in records:
            try:
                record = MeasurementRecord.model_validate(raw)
            except ValidationError as exc:
                raise HTTPException(status_code=422, detail=exc.errors()) from exc

            update = record.update
            update_id = update.id or new_uuid()
            if store.get("update", update_id):
                duplicates += 1
            else:
                store.put(
                    "update",
                    {
                        "id": update_id,
                        "client_id": client["id"],
                        "experiment_id": experiment_id,
                        "update_sequence": update.update_sequence,
                        "generation_time": update.generation_time,
                        "payload_size": update.payload_size,
                        "deadline_ms": update.deadline_ms,
                        "clock_offset_ms": update.clock_offset_ms,
                        "clock_uncertainty_ms": update.clock_uncertainty_ms,
                        "created_at": now_iso(),
                    },
                )
                updates_created += 1

            if record.decision is not None:
                existing = store.find("decision", update_id=update_id)
                if existing:
                    duplicates += 1
                else:
                    decision = record.decision
                    store.put(
                        "decision",
                        {
                            "id": new_uuid(),
                            "update_id": update_id,
                            "decision_time": decision.decision_time,
                            "remaining_lifetime_ms": decision.remaining_lifetime_ms,
                            "best_path_id": decision.best_path_id,
                            "best_probability": decision.best_probability,
                            "selected_paths": decision.selected_paths,
                            "path_probabilities": decision.path_probabilities,
                            "path_rtt_estimates": decision.path_rtt_estimates,
                            "candidate_gains": decision.candidate_gains,
                            "history_sizes": decision.history_sizes,
                            "decision": decision.decision.value,
                        },
                    )
                    decisions_created += 1

            transmission = record.transmission
            transmission_id = transmission.id or new_uuid()
            if store.get("transmission", transmission_id):
                duplicates += 1
            else:
                store.put(
                    "transmission",
                    {
                        "id": transmission_id,
                        "event_id": transmission.event_id,
                        "update_id": update_id,
                        "path_id": transmission.path_id,
                        "path_identifier": transmission.path_identifier,
                        "transmission_time": transmission.transmission_time,
                        "payload_size": transmission.payload_size,
                        "status": transmission.status,
                        "server_received_at": now_iso(),
                    },
                )
                transmissions_created += 1

            if record.reception is not None:
                reception = record.reception
                existing = (
                    store.find("reception", transmission_id=transmission_id)
                    if reception.transmission_id
                    else []
                )
                if existing:
                    duplicates += 1
                else:
                    store.put(
                        "reception",
                        {
                            "id": reception.id or new_uuid(),
                            "event_id": reception.event_id,
                            "update_id": update_id,
                            "client_id": client["id"],
                            "transmission_id": reception.transmission_id or transmission_id,
                            "path_id": reception.path_id,
                            "path_identifier": reception.path_identifier,
                            "reception_time": reception.reception_time,
                            "payload_size": reception.payload_size,
                            "integrity_valid": reception.integrity_valid,
                            "server_received_at": now_iso(),
                        },
                    )
                    receptions_created += 1

        return {
            "records_received": len(records),
            "updates_created": updates_created,
            "decisions_created": decisions_created,
            "transmissions_created": transmissions_created,
            "receptions_created": receptions_created,
            "duplicates_skipped": duplicates,
        }

    @app.post("/measurements/probes/batch", status_code=201)
    async def ingest_probes(
        observations: list[dict[str, Any]],
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        client = require_client(authorization)
        created = duplicates = 0
        for raw in observations:
            try:
                observation = ProbeObservationCreate.model_validate(raw)
            except ValidationError as exc:
                raise HTTPException(status_code=422, detail=exc.errors()) from exc
            if store.find("probe", event_id=observation.event_id):
                duplicates += 1
                continue
            store.put(
                "probe",
                {
                    "id": new_uuid(),
                    "event_id": observation.event_id,
                    "client_id": client["id"],
                    "path_id": observation.path_id or "",
                    "path_identifier": observation.path_identifier,
                    "probe_sequence": observation.probe_sequence,
                    "sent_at": observation.sent_at,
                    "received_at": observation.received_at,
                    "rtt_ms": observation.rtt_ms,
                    "success": observation.success,
                    "timeout": observation.timeout,
                    "server_received_at": now_iso(),
                },
            )
            created += 1
        return {
            "records_received": len(observations),
            "created": created,
            "duplicates_skipped": duplicates,
        }

    # ---------------------------------------------------------------- reads

    def page(limit: int, offset: int) -> tuple[int, int]:
        return min(max(limit, 1), MAX_PAGE), max(offset, 0)

    @app.get("/updates")
    async def list_updates(
        experiment_id: str = Query(...),
        client_id: str | None = Query(default=None),
        limit: int = DEFAULT_PAGE,
        offset: int = 0,
        authorization: str | None = Header(default=None),
    ) -> list[dict[str, Any]]:
        user = require_user(authorization)
        owned_experiment(experiment_id, user)
        limit, offset = page(limit, offset)
        return paginate(
            experiment_updates(
                parse_uuid(experiment_id, "experiment_id"),
                parse_uuid(client_id, "client_id") if client_id else None,
            ),
            limit,
            offset,
        )

    @app.get("/decisions")
    async def list_decisions(
        experiment_id: str = Query(...),
        client_id: str | None = Query(default=None),
        limit: int = DEFAULT_PAGE,
        offset: int = 0,
        authorization: str | None = Header(default=None),
    ) -> list[dict[str, Any]]:
        user = require_user(authorization)
        owned_experiment(experiment_id, user)
        limit, offset = page(limit, offset)
        updates = experiment_updates(parse_uuid(experiment_id, "experiment_id"))
        ids = {update["id"] for update in updates}
        items = [d for d in store.all("decision") if d.get("update_id") in ids]
        return paginate(items, limit, offset)

    @app.get("/transmissions")
    async def list_transmissions(
        experiment_id: str = Query(...),
        client_id: str | None = Query(default=None),
        limit: int = DEFAULT_PAGE,
        offset: int = 0,
        authorization: str | None = Header(default=None),
    ) -> list[dict[str, Any]]:
        user = require_user(authorization)
        owned_experiment(experiment_id, user)
        limit, offset = page(limit, offset)
        updates = experiment_updates(parse_uuid(experiment_id, "experiment_id"))
        ids = {update["id"] for update in updates}
        items = [t for t in store.all("transmission") if t.get("update_id") in ids]
        return paginate(items, limit, offset)

    @app.get("/receptions")
    async def list_receptions(
        experiment_id: str = Query(...),
        client_id: str | None = Query(default=None),
        limit: int = DEFAULT_PAGE,
        offset: int = 0,
        authorization: str | None = Header(default=None),
    ) -> list[dict[str, Any]]:
        user = require_user(authorization)
        owned_experiment(experiment_id, user)
        limit, offset = page(limit, offset)
        events = experiment_events(parse_uuid(experiment_id, "experiment_id"))
        return paginate(events["receptions"], limit, offset)

    @app.get("/measurements")
    async def list_measurements(
        experiment_id: str = Query(...),
        client_id: str | None = Query(default=None),
        update_id: str | None = Query(default=None),
        limit: int = DEFAULT_PAGE,
        offset: int = 0,
        authorization: str | None = Header(default=None),
    ) -> list[dict[str, Any]]:
        user = require_user(authorization)
        owned_experiment(experiment_id, user)
        limit, offset = page(limit, offset)
        events = experiment_events(parse_uuid(experiment_id, "experiment_id"))
        updates = {u["id"]: u for u in events["updates"]}
        decisions = {d["update_id"]: d for d in events["decisions"]}
        receptions = {r.get("transmission_id"): r for r in events["receptions"]}
        items = []
        for transmission in events["transmissions"]:
            uid = transmission["update_id"]
            if update_id and uid != update_id:
                continue
            items.append(
                {
                    "update": updates.get(uid),
                    "decision": decisions.get(uid),
                    "transmission": transmission,
                    "reception": receptions.get(transmission["id"]),
                }
            )
        return paginate(items, limit, offset)

    @app.get("/measurements/probes")
    async def list_probes(
        experiment_id: str = Query(...),
        client_id: str | None = Query(default=None),
        path_id: str | None = Query(default=None),
        limit: int = DEFAULT_PAGE,
        offset: int = 0,
        authorization: str | None = Header(default=None),
    ) -> list[dict[str, Any]]:
        user = require_user(authorization)
        owned_experiment(experiment_id, user)
        limit, offset = page(limit, offset)
        client_ids = experiment_client_ids(parse_uuid(experiment_id, "experiment_id"))
        items = [
            p
            for p in store.all("probe")
            if p.get("client_id") in client_ids
            and (client_id is None or p.get("client_id") == client_id)
            and (path_id is None or p.get("path_id") == path_id)
        ]
        return paginate(items, limit, offset)

    return app


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the FRESH mock cloud backend")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=9000)
    parser.add_argument(
        "--db",
        default=os.environ.get("MOCK_CLOUD_DB", "data/mock_cloud.db"),
        help="SQLite database path",
    )
    parser.add_argument("--log-level", default="info")
    args = parser.parse_args()

    import uvicorn

    app = create_app(args.db)
    print(f"FRESH mock cloud on http://{args.host}:{args.port} (db: {args.db})")
    uvicorn.run(app, host=args.host, port=args.port, log_level=args.log_level)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
