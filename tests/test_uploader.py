from __future__ import annotations

import time

from shared.cloud import CloudError
from shared.schemas import (
    BatchIngestionResult,
    MeasurementRecord,
    ProbeBatchResult,
    ProbeObservationCreate,
)
from fresh.event_logging import EventStore, EventUploader
from shared.utils import new_uuid, utc_now_iso


class FakeCloud:
    def __init__(self, failures: int = 0) -> None:
        self.failures = failures
        self.measurement_batches: list[list[MeasurementRecord]] = []
        self.probe_batches: list[list[ProbeObservationCreate]] = []
        self.client_token: str | None = "client:test"

    async def ingest_measurements(self, records):
        if self.failures > 0:
            self.failures -= 1
            raise CloudError("temporary outage")
        self.measurement_batches.append(list(records))
        return BatchIngestionResult(
            records_received=len(records),
            updates_created=len(records),
            decisions_created=len(records),
            transmissions_created=len(records),
            receptions_created=len(records),
            duplicates_skipped=0,
        )

    async def ingest_probes(self, observations):
        if self.failures > 0:
            self.failures -= 1
            raise CloudError("temporary outage")
        self.probe_batches.append(list(observations))
        return ProbeBatchResult(
            records_received=len(observations),
            created=len(observations),
            duplicates_skipped=0,
        )


def measurement_payload() -> dict:
    return {
        "update": {
            "id": new_uuid(),
            "update_sequence": 0,
            "generation_time": utc_now_iso(),
            "payload_size": 64,
            "deadline_ms": 500,
        },
        "transmission": {
            "event_id": new_uuid(),
            "update_id": new_uuid(),
            "transmission_time": utc_now_iso(),
            "payload_size": 64,
        },
    }


def probe_payload() -> dict:
    return {
        "event_id": new_uuid(),
        "probe_sequence": 0,
        "success": True,
        "rtt_ms": 12.5,
    }


async def test_uploader_routes_events_to_typed_batches(tmp_path) -> None:
    store = EventStore(tmp_path / "events.db")
    cloud = FakeCloud()
    uploader = EventUploader(store, cloud, batch_size=10, interval_ms=100)

    for _ in range(3):
        store.add_event("measurement_record", "client", measurement_payload())
    for _ in range(2):
        store.add_event("probe", "client", probe_payload())

    summary = await uploader.upload_once()
    assert "measurements" in summary and "probes" in summary
    assert len(cloud.measurement_batches) == 1
    assert len(cloud.measurement_batches[0]) == 3
    assert len(cloud.probe_batches) == 1
    assert len(cloud.probe_batches[0]) == 2
    assert store.stats()["pending"] == 0
    assert store.stats()["uploaded"] == 5

    status = uploader.status()
    assert status["uploaded"] == 5
    assert status["cloud_connected"] is True
    assert status["batches_uploaded"] == 2


async def test_uploader_retains_events_on_failure_then_retries(tmp_path) -> None:
    store = EventStore(tmp_path / "events.db")
    cloud = FakeCloud(failures=1)
    uploader = EventUploader(store, cloud, batch_size=10, interval_ms=100)
    store.add_event("measurement_record", "client", measurement_payload())

    summary = await uploader.upload_once()
    assert "measurements_error" in summary
    assert store.stats()["pending"] == 1
    status = uploader.status()
    assert status["cloud_connected"] is False
    assert status["consecutive_failures"] == 1
    assert "temporary outage" in status["last_error"]

    summary = await uploader.upload_once()
    assert "measurements" in summary
    assert store.stats()["pending"] == 0
    assert store.stats()["uploaded"] == 1
    status = uploader.status()
    assert status["cloud_connected"] is True
    assert status["consecutive_failures"] == 0
    assert status["last_error"] is None


async def test_uploader_keeps_events_when_server_receives_fewer(tmp_path) -> None:
    store = EventStore(tmp_path / "events.db")

    class PartialCloud(FakeCloud):
        async def ingest_measurements(self, records):
            return BatchIngestionResult(
                records_received=0,
                updates_created=0,
                decisions_created=0,
                transmissions_created=0,
                receptions_created=0,
                duplicates_skipped=0,
            )

    uploader = EventUploader(store, PartialCloud(), batch_size=10, interval_ms=100)
    store.add_event("measurement_record", "client", measurement_payload())
    summary = await uploader.upload_once()
    assert "measurements_error" in summary
    assert store.stats()["pending"] == 1


async def test_uploader_skips_requests_without_client_token(tmp_path) -> None:
    store = EventStore(tmp_path / "events.db")
    cloud = FakeCloud()
    cloud.client_token = None
    uploader = EventUploader(store, cloud, batch_size=10, interval_ms=100)
    store.add_event("measurement_record", "client", measurement_payload())

    assert await uploader.upload_once() is None
    assert cloud.measurement_batches == []
    # The record is retained for when a client token becomes available.
    assert store.stats()["pending"] == 1


async def test_auth_failure_triggers_backoff(tmp_path) -> None:
    store = EventStore(tmp_path / "events.db")

    class UnauthorizedCloud(FakeCloud):
        async def ingest_measurements(self, records):
            raise CloudError("401 Unauthorized", status_code=401)

    uploader = EventUploader(store, UnauthorizedCloud(), batch_size=10, interval_ms=100)
    store.add_event("measurement_record", "client", measurement_payload())

    summary = await uploader.upload_once()
    assert "measurements_error" in summary
    assert uploader.consecutive_failures == 1
    assert uploader.backoff_s >= 2.0
    assert uploader._next_attempt_at > time.monotonic()
    assert store.stats()["pending"] == 1


async def test_uploader_handles_duplicates_as_acknowledged(tmp_path) -> None:
    store = EventStore(tmp_path / "events.db")

    class DuplicateCloud(FakeCloud):
        async def ingest_measurements(self, records):
            return BatchIngestionResult(
                records_received=len(records),
                updates_created=0,
                decisions_created=0,
                transmissions_created=0,
                receptions_created=0,
                duplicates_skipped=len(records),
            )

    uploader = EventUploader(store, DuplicateCloud(), batch_size=10, interval_ms=100)
    store.add_event("measurement_record", "client", measurement_payload())
    await uploader.upload_once()
    assert store.stats()["pending"] == 0
    assert store.stats()["uploaded"] == 1
