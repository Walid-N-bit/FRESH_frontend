"""Retrieval, normalisation, and export of experimental records."""

from __future__ import annotations

import csv
import io
import json
from typing import Any

from shared.cloud import CloudClient, CloudError
from shared.schemas import ExperimentEvents, ExperimentRecord
from shared.utils import utc_now_iso

from .fresh_manager import FreshManager


class ResultsUnavailable(RuntimeError):
    pass


# --------------------------------------------------------------------- cloud


def normalize_server_events(events: ExperimentEvents) -> list[dict[str, Any]]:
    """Flatten the server's typed collections into the UI's event shape."""

    normalized: list[dict[str, Any]] = []

    for update in events.updates:
        normalized.append(
            {
                "event_id": update.id,
                "event_type": "update_generated",
                "experiment_id": None,
                "client_id": update.client_id,
                "created_at": update.created_at,
                "payload": {
                    "update_id": update.id,
                    "update_sequence": update.update_sequence,
                    "generated_at_utc": update.generation_time,
                    "payload_size_bytes": update.payload_size,
                    "deadline_ms": update.deadline_ms,
                    "clock_offset_ms": update.clock_offset_ms,
                    "clock_uncertainty_ms": update.clock_uncertainty_ms,
                },
            }
        )

    for decision in events.decisions:
        normalized.append(
            {
                "event_id": decision.id,
                "event_type": "decision",
                "experiment_id": None,
                "client_id": None,
                "created_at": decision.decision_time,
                "payload": {
                    "decision_id": decision.id,
                    "update_id": decision.update_id,
                    "decided_at_utc": decision.decision_time,
                    "decision": decision.decision,
                    "selected_path_ids": decision.selected_paths,
                    "combined_probability": decision.best_probability,
                    "best_probability": decision.best_probability,
                    "best_path_id": decision.best_path_id,
                    "remaining_lifetime_ms": decision.remaining_lifetime_ms,
                    "path_probabilities": decision.path_probabilities,
                    "path_rtt_estimates": decision.path_rtt_estimates,
                    "candidate_gains": decision.candidate_gains,
                    "history_sizes": decision.history_sizes,
                    "reason": "",
                },
            }
        )

    for transmission in events.transmissions:
        normalized.append(
            {
                "event_id": transmission.id,
                "event_type": "transmission",
                "experiment_id": None,
                "client_id": None,
                "created_at": transmission.transmission_time,
                "payload": {
                    "transmission_id": transmission.id,
                    "event_id": transmission.event_id,
                    "update_id": transmission.update_id,
                    "path_id": transmission.path_id,
                    "path_identifier": transmission.path_identifier,
                    "sent_at_utc": transmission.transmission_time,
                    "payload_size_bytes": transmission.payload_size,
                    "http_status": transmission.status,
                    "success": transmission.status not in {"error", "failed"},
                    "server_received_at": transmission.server_received_at,
                },
            }
        )

    for reception in events.receptions:
        normalized.append(
            {
                "event_id": reception.event_id,
                "event_type": "reception",
                "experiment_id": None,
                "client_id": reception.client_id,
                "created_at": reception.server_received_at,
                "payload": {
                    "event_id": reception.event_id,
                    "transmission_id": reception.transmission_id,
                    "update_id": reception.update_id,
                    "path_id": reception.path_id,
                    "path_identifier": reception.path_identifier,
                    "reception_time": reception.reception_time,
                    "payload_size_bytes": reception.payload_size,
                    "integrity_valid": reception.integrity_valid,
                    "server": {
                        "server_receive_ts_utc": reception.server_received_at,
                        "server_received_at": reception.server_received_at,
                    },
                },
            }
        )

    for probe in events.probe_observations:
        normalized.append(
            {
                "event_id": probe.event_id,
                "event_type": "probe",
                "experiment_id": None,
                "client_id": probe.client_id,
                "created_at": probe.server_received_at,
                "payload": {
                    "event_id": probe.event_id,
                    "path_id": probe.path_id,
                    "probe_sequence": probe.probe_sequence,
                    "success": probe.success,
                    "timeout": probe.timeout,
                    "rtt_ms": probe.rtt_ms,
                    "sent_at_utc": probe.sent_at,
                    "received_at": probe.received_at,
                    "timestamp_utc": probe.received_at or probe.sent_at,
                    "server_received_at": probe.server_received_at,
                },
            }
        )

    normalized.sort(key=lambda event: str(event.get("created_at") or ""))
    return normalized


# --------------------------------------------------------------------- local


def normalize_local_events(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Expand local outbox rows into the same shape as cloud events."""

    normalized: list[dict[str, Any]] = []
    for event in events:
        event_type = event.get("event_type")
        payload = event.get("payload") or {}
        created = event.get("created_at")
        if event_type == "measurement_record":
            update = payload.get("update") or {}
            decision = payload.get("decision")
            transmission = payload.get("transmission") or {}
            reception = payload.get("reception")
            if update:
                normalized.append(
                    {
                        "event_id": update.get("id"),
                        "event_type": "update_generated",
                        "created_at": update.get("generation_time"),
                        "payload": {
                            "update_id": update.get("id"),
                            "update_sequence": update.get("update_sequence"),
                            "generated_at_utc": update.get("generation_time"),
                            "payload_size_bytes": update.get("payload_size"),
                            "deadline_ms": update.get("deadline_ms"),
                        },
                    }
                )
            if decision:
                normalized.append(
                    {
                        "event_id": decision.get("update_id"),
                        "event_type": "decision",
                        "created_at": decision.get("decision_time"),
                        "payload": {
                            "decision_id": decision.get("update_id"),
                            "update_id": decision.get("update_id"),
                            "decided_at_utc": decision.get("decision_time"),
                            "decision": decision.get("decision"),
                            "selected_path_ids": decision.get("selected_paths") or [],
                            "combined_probability": decision.get("best_probability"),
                            "best_probability": decision.get("best_probability"),
                            "remaining_lifetime_ms": decision.get("remaining_lifetime_ms"),
                            "path_probabilities": decision.get("path_probabilities") or {},
                            "history_sizes": decision.get("history_sizes") or {},
                            "reason": "",
                        },
                    }
                )
            if transmission:
                normalized.append(
                    {
                        "event_id": transmission.get("id"),
                        "event_type": "transmission",
                        "created_at": transmission.get("transmission_time"),
                        "payload": {
                            "transmission_id": transmission.get("id"),
                            "event_id": transmission.get("event_id"),
                            "update_id": transmission.get("update_id"),
                            "path_id": transmission.get("path_id"),
                            "path_identifier": transmission.get("path_identifier"),
                            "sent_at_utc": transmission.get("transmission_time"),
                            "payload_size_bytes": transmission.get("payload_size"),
                            "http_status": transmission.get("status"),
                            "success": transmission.get("status") not in {"error", "failed"},
                        },
                    }
                )
            if reception:
                normalized.append(
                    {
                        "event_id": reception.get("event_id"),
                        "event_type": "reception",
                        "created_at": reception.get("reception_time"),
                        "payload": {
                            "event_id": reception.get("event_id"),
                            "transmission_id": reception.get("transmission_id"),
                            "update_id": reception.get("update_id"),
                            "path_id": reception.get("path_id"),
                            "path_identifier": reception.get("path_identifier"),
                            "payload_size_bytes": reception.get("payload_size"),
                            "integrity_valid": reception.get("integrity_valid"),
                            "server": {
                                "server_receive_ts_utc": reception.get("reception_time"),
                            },
                        },
                    }
                )
        elif event_type == "probe":
            normalized.append(
                {
                    "event_id": event.get("event_id"),
                    "event_type": "probe",
                    "created_at": created,
                    "payload": {
                        "event_id": payload.get("event_id"),
                        "path_id": payload.get("path_identifier") or payload.get("path_id"),
                        "probe_sequence": payload.get("probe_sequence"),
                        "success": payload.get("success"),
                        "timeout": payload.get("timeout"),
                        "rtt_ms": payload.get("rtt_ms"),
                        "sent_at_utc": payload.get("sent_at"),
                        "received_at": payload.get("received_at"),
                        "timestamp_utc": payload.get("received_at") or payload.get("sent_at"),
                    },
                }
            )
    return normalized


# ------------------------------------------------------------------ retrieval


async def get_experiment_results(
    record: ExperimentRecord,
    cloud: CloudClient,
    fresh: FreshManager,
    limit: int = 100_000,
) -> dict[str, Any]:
    """Fetch results from the cloud, falling back to FRESH's local outbox.

    The cloud is the authoritative store, but a temporary cloud outage must not
    hide the experiment from the operator.  The local outbox retains every
    event even after upload.
    """

    cloud_error: str | None = None
    counts: dict[str, Any] | None = None
    totals: dict[str, Any] | None = None
    try:
        events = await cloud.get_experiment_events(record.experiment_id)
        try:
            summary = await cloud.get_experiment_results(record.experiment_id)
            counts = summary.counts.model_dump()
            totals = summary.totals.model_dump()
        except CloudError:
            counts = None
            totals = None
        normalized = normalize_server_events(events)
        return {
            "experiment": record.model_dump(mode="json"),
            "source": "cloud",
            "warning": None,
            "events": normalized,
            "event_count": len(normalized),
            "counts": counts,
            "totals": totals,
            "fetched_at": utc_now_iso(),
        }
    except CloudError as exc:
        cloud_error = str(exc)

    try:
        local_events = await fresh.get_events(experiment_id=record.experiment_id, limit=limit)
    except Exception as exc:
        raise ResultsUnavailable(
            f"Cloud results unavailable ({cloud_error}) and local FRESH results "
            f"unavailable ({exc})"
        ) from exc

    normalized = normalize_local_events(local_events)
    return {
        "experiment": record.model_dump(mode="json"),
        "source": "local-outbox",
        "warning": cloud_error,
        "events": normalized,
        "event_count": len(normalized),
        "counts": None,
        "totals": None,
        "fetched_at": utc_now_iso(),
    }


# --------------------------------------------------------------------- export


def _flatten_event(event: dict[str, Any]) -> dict[str, Any]:
    flattened: dict[str, Any] = {
        "event_id": event.get("event_id"),
        "event_type": event.get("event_type"),
        "experiment_id": event.get("experiment_id"),
        "client_id": event.get("client_id"),
        "created_at": event.get("created_at"),
    }
    payload = event.get("payload") or {}
    if isinstance(payload, dict):
        for key, value in payload.items():
            if isinstance(value, (dict, list)):
                flattened[f"payload.{key}"] = json.dumps(value, separators=(",", ":"))
            else:
                flattened[f"payload.{key}"] = value
    else:
        flattened["payload"] = json.dumps(payload, separators=(",", ":"))
    return flattened


def events_to_csv(events: list[dict[str, Any]]) -> str:
    rows = [_flatten_event(event) for event in events]
    columns: list[str] = ["event_id", "event_type", "experiment_id", "client_id", "created_at"]
    seen = set(columns)
    for row in rows:
        for key in row:
            if key not in seen:
                seen.add(key)
                columns.append(key)
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=columns, extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        writer.writerow(row)
    return buffer.getvalue()


def results_to_json(payload: dict[str, Any]) -> str:
    return json.dumps(payload, indent=2)
