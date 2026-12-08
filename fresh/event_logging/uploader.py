"""Background batch uploader for the local event outbox.

The cloud server accepts typed records, so the outbox is drained as:

* ``measurement_record`` events -> ``POST /measurements/batch``
  (``MeasurementRecord`` combines update, decision, transmission, reception)
* ``probe`` events -> ``POST /measurements/probes/batch``

The server acknowledges batches with counters rather than per-record IDs.
A batch is considered persisted when the server reports that it received every
record; duplicate records are counted inside ``records_received`` and are
therefore also acknowledged.  Anything else stays in the outbox for retry.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from shared.cloud import CloudClient, CloudError
from shared.schemas import MeasurementRecord, ProbeObservationCreate
from shared.utils import utc_now_iso

from .event_store import EventStore

logger = logging.getLogger(__name__)


class EventUploader:
    """Uploads buffered events in idempotent batches.

    Events stay in the outbox until the cloud backend acknowledges them.
    Network failures only affect the uploader loop; FRESH execution and event
    recording continue unaffected.
    """

    def __init__(
        self,
        store: EventStore,
        cloud: CloudClient,
        batch_size: int = 200,
        interval_ms: int = 2000,
    ) -> None:
        self.store = store
        self.cloud = cloud
        self.batch_size = max(1, int(batch_size))
        self.interval_s = max(0.1, interval_ms / 1000.0)
        self._stop = asyncio.Event()
        self._wake = asyncio.Event()
        self._lock = asyncio.Lock()
        self._task: asyncio.Task | None = None

        self.batches_uploaded = 0
        self.events_uploaded = 0
        self.last_batch_size = 0
        self.last_success_at: str | None = None
        self.last_error: str | None = None
        self.last_attempt_at: str | None = None
        self.consecutive_failures = 0
        self.cloud_connected = False
        self.backoff_s = 0.0
        self.active_experiment_id: str | None = None
        self._next_attempt_at = 0.0

    async def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._loop(), name="event-uploader")

    async def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=5.0)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                self._task.cancel()
            self._task = None

    def notify(self) -> None:
        self._wake.set()

    def _record_success(self, count: int) -> None:
        self.batches_uploaded += 1
        self.events_uploaded += count
        self.last_batch_size = count
        self.last_success_at = utc_now_iso()
        self.last_error = None
        self.consecutive_failures = 0
        self.cloud_connected = True
        self.backoff_s = 0.0
        self._next_attempt_at = 0.0

    def _record_failure(
        self, event_ids: list[str], message: str, status_code: int | None = None
    ) -> None:
        self.last_error = message
        self.consecutive_failures += 1
        self.cloud_connected = False
        self.store.record_upload_attempt(event_ids, message)
        if status_code in {401, 403}:
            # An invalid/expired client token will not fix itself on the next
            # tick; back off instead of hammering the server every interval.
            self.backoff_s = min(60.0, max(2.0, self.backoff_s * 2.0))
        else:
            self.backoff_s = min(30.0, max(1.0, self.backoff_s * 1.5))
        self._next_attempt_at = time.monotonic() + self.backoff_s

    async def upload_once(self) -> dict[str, Any] | None:
        """Upload at most one batch of each record kind.  Returns a summary."""

        if not self.cloud.client_token:
            # Nothing can be ingested before a client is registered for an
            # experiment; leave the outbox untouched (no requests, no 401s).
            return None

        async with self._lock:
            pending = self.store.pending(
                self.batch_size, experiment_id=self.active_experiment_id
            )
            if not pending:
                return None

            measurements = [e for e in pending if e.event_type.value == "measurement_record"]
            probes = [e for e in pending if e.event_type.value == "probe"]
            if not measurements and not probes:
                # Defensive: unknown uploadable types would block the queue.
                self.store.mark_uploaded([e.event_id for e in pending])
                return {"skipped": len(pending)}

            self.last_attempt_at = utc_now_iso()
            summary: dict[str, Any] = {}

            if measurements:
                ids = [event.event_id for event in measurements]
                try:
                    records = [
                        MeasurementRecord.model_validate(event.payload)
                        for event in measurements
                    ]
                    result = await self.cloud.ingest_measurements(records)
                except CloudError as exc:
                    self._record_failure(ids, str(exc), exc.status_code)
                    logger.warning("Measurement upload failed: %s", exc)
                    summary["measurements_error"] = str(exc)
                except Exception as exc:
                    message = f"{type(exc).__name__}: {exc}"
                    self._record_failure(ids, message)
                    logger.exception("Unexpected measurement upload failure")
                    summary["measurements_error"] = message
                else:
                    if result.records_received >= len(records):
                        self.store.mark_uploaded(ids)
                        self._record_success(len(ids))
                        summary["measurements"] = result.model_dump()
                    else:
                        message = (
                            f"server received {result.records_received} of "
                            f"{len(records)} measurement records"
                        )
                        self._record_failure(ids, message)
                        summary["measurements_error"] = message

            if probes:
                ids = [event.event_id for event in probes]
                try:
                    observations = [
                        ProbeObservationCreate.model_validate(event.payload)
                        for event in probes
                    ]
                    result = await self.cloud.ingest_probes(observations)
                except CloudError as exc:
                    self._record_failure(ids, str(exc), exc.status_code)
                    logger.warning("Probe upload failed: %s", exc)
                    summary["probes_error"] = str(exc)
                except Exception as exc:
                    message = f"{type(exc).__name__}: {exc}"
                    self._record_failure(ids, message)
                    logger.exception("Unexpected probe upload failure")
                    summary["probes_error"] = message
                else:
                    if result.records_received >= len(observations):
                        self.store.mark_uploaded(ids)
                        self._record_success(len(ids))
                        summary["probes"] = result.model_dump()
                    else:
                        message = (
                            f"server received {result.records_received} of "
                            f"{len(observations)} probe observations"
                        )
                        self._record_failure(ids, message)
                        summary["probes_error"] = message

            return summary

    async def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                if time.monotonic() >= self._next_attempt_at:
                    await self.upload_once()
            except Exception:  # pragma: no cover - defensive
                logger.exception("Uploader loop error")
            try:
                self._wake.clear()
                wait_s = max(self.interval_s, self._next_attempt_at - time.monotonic())
                await asyncio.wait_for(self._wake.wait(), timeout=max(0.1, wait_s))
            except asyncio.TimeoutError:
                pass

    def status(self) -> dict[str, Any]:
        stats = self.store.stats()
        return {
            "running": self._task is not None and not self._task.done(),
            "pending": stats["pending"],
            "uploaded": stats["uploaded"],
            "total_events": stats["total"],
            "oldest_pending_at": stats["oldest_pending_at"],
            "last_success_at": self.last_success_at,
            "last_attempt_at": self.last_attempt_at,
            "last_error": self.last_error,
            "consecutive_failures": self.consecutive_failures,
            "cloud_connected": self.cloud_connected,
            "batches_uploaded": self.batches_uploaded,
            "events_uploaded": self.events_uploaded,
            "last_batch_size": self.last_batch_size,
            "batch_size": self.batch_size,
            "interval_ms": int(self.interval_s * 1000),
            "backoff_ms": int(self.backoff_s * 1000),
            "active_experiment_id": self.active_experiment_id,
            "client_token_configured": bool(self.cloud.client_token),
        }
