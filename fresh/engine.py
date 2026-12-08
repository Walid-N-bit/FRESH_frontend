"""The persistent FRESH engine.

The engine owns path discovery, probing, measurement history, update
generation, heuristic execution, transmission, and the local event outbox.  It
runs independently of the browser and of any individual HTTP request.

One experiment at a time is executed.  The experiment is created and started on
the cloud server by the local backend; FRESH receives a
:class:`FreshExperimentSpec` containing the server experiment UUID, the client
UUID and token, and the mapping from local path identifiers to server path UUIDs.
"""

from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import dataclass, field
from typing import Any

from shared.cloud import CloudClient
from shared.configuration import AppConfig
from shared.schemas import (
    Decision,
    EventType,
    ExperimentStatus,
    FreshExperimentSpec,
    HeuristicConfig,
    HeuristicResult,
    PathMeasurement,
    ProbeObservation,
    ProbeObservationCreate,
)
from shared.utils import monotonic_ns, utc_now_iso

from .event_logging import EventStore, EventUploader, event_to_dict
from .generation import GeneratedUpdate, UpdateGenerator
from .networking import NetworkPath, PathManager, PathProber
from .probing import ProbeHistory
from .transmission import PathBoundTransport, SchedulingService, UpdateExecution

logger = logging.getLogger(__name__)


def _initial_counters() -> dict[str, int]:
    return {
        "updates_generated": 0,
        "decisions_drop": 0,
        "decisions_send": 0,
        "decisions_replicate": 0,
        "transmission_attempts": 0,
        "transmissions": 0,
        "transmissions_success": 0,
        "transmissions_failed": 0,
        "transmission_errors": 0,
        "receptions": 0,
        "bytes_transmitted": 0,
        "probes": 0,
        "probe_failures": 0,
        "measurement_uploaded": 0,
        "probe_uploaded": 0,
    }


@dataclass
class RunningExperiment:
    spec: FreshExperimentSpec
    state: ExperimentStatus = ExperimentStatus.RUNNING
    started_at: str = field(default_factory=utc_now_iso)
    started_monotonic_ns: int = field(default_factory=monotonic_ns)
    stopped_at: str | None = None
    final_elapsed_s: float | None = None
    error: str | None = None
    stop_event: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task | None = None
    counters: dict[str, int] = field(default_factory=_initial_counters)


class FreshEngine:
    def __init__(
        self,
        config: AppConfig,
        store: EventStore,
        cloud: CloudClient,
        transport: PathBoundTransport | None = None,
    ) -> None:
        self.config = config
        self.client_id = config.client.id
        self.store = store
        self.cloud = cloud
        self.transport = transport or PathBoundTransport(config.cloud.request_timeout_ms)
        self.path_manager = PathManager(config)
        self.paths: dict[str, NetworkPath] = {}
        self.histories: dict[str, ProbeHistory] = {}
        self.prober = PathProber(config.paths.probe_timeout_ms)
        self.scheduler = SchedulingService(config, store, self.transport)
        self.uploader = EventUploader(
            store,
            cloud,
            batch_size=config.cloud.upload_batch_size,
            interval_ms=config.cloud.upload_interval_ms,
        )
        self.started_at = utc_now_iso()
        self.started_monotonic_ns = monotonic_ns()
        self._started = False
        self._shutdown = asyncio.Event()
        self._probe_task: asyncio.Task | None = None
        self._background: set[asyncio.Task] = set()
        self._active: RunningExperiment | None = None
        self._start_lock = asyncio.Lock()
        self._probe_sequences: dict[str, int] = {}

    # ------------------------------------------------------------------ lifecycle

    async def start(self) -> None:
        if self._started:
            return
        self._discover_paths()
        discarded = self.store.discard_unscoped_pending_probes()
        if discarded:
            logger.info("Discarded %s probe records captured outside an experiment", discarded)
        self.store.add_event(
            EventType.SYSTEM,
            self.client_id,
            {
                "event": "fresh_started",
                "pid": os.getpid(),
                "started_at": self.started_at,
                "paths": [path.to_info().model_dump(mode="json") for path in self.paths.values()],
            },
        )
        await self.uploader.start()
        self._probe_task = asyncio.create_task(self._probe_loop(), name="probe-loop")
        self._started = True

    def _discover_paths(self) -> None:
        discovered = self.path_manager.discover()
        self.paths = {path.path_id: path for path in discovered}
        for path_id in list(self.histories):
            if path_id not in self.paths:
                del self.histories[path_id]

    def _history(self, path_id: str) -> ProbeHistory:
        history = self.histories.get(path_id)
        if history is None:
            defaults = HeuristicConfig()
            history = ProbeHistory(defaults.history_size, defaults.ewma_alpha)
            self.histories[path_id] = history
        return history

    async def shutdown(self) -> None:
        if self._shutdown.is_set():
            return
        self._shutdown.set()
        await self.stop_experiment(reason="client shutdown", wait=True)
        if self._probe_task is not None:
            self._probe_task.cancel()
            try:
                await self._probe_task
            except (asyncio.CancelledError, Exception):
                pass
            self._probe_task = None
        for task in list(self._background):
            task.cancel()
        if self._background:
            await asyncio.gather(*self._background, return_exceptions=True)
        # Best-effort final drain; anything left stays safely in the outbox for
        # the next start.
        for _ in range(5):
            if self.store.stats()["pending"] == 0:
                break
            try:
                await asyncio.wait_for(self.uploader.upload_once(), timeout=10.0)
            except Exception:
                break
        await self.uploader.stop()
        self.store.add_event(
            EventType.SYSTEM,
            self.client_id,
            {"event": "fresh_stopped", "stopped_at": utc_now_iso()},
        )
        await self.cloud.close()
        self._started = False

    # ------------------------------------------------------------------ probing

    def _server_path_id(self, path_id: str) -> str | None:
        if self._active is None:
            return None
        return self._active.spec.path_ids.get(path_id)

    async def probe_all_paths(self) -> list[ProbeObservation]:
        paths = list(self.paths.values())
        if not paths:
            return []
        observations = await asyncio.gather(
            *(self.prober.probe(path) for path in paths), return_exceptions=True
        )
        clean: list[ProbeObservation] = []
        for observation in observations:
            if isinstance(observation, BaseException):
                logger.error("Probe task failed: %s", observation)
                continue
            clean.append(observation)
        experiment_id = self._running_experiment_id()
        client_id = self._active.spec.client_id if self._active else self.client_id
        for observation in clean:
            path = self.paths.get(observation.path_id)
            if path is None:
                continue
            history = self._history(observation.path_id)
            history.add(
                observation.success,
                observation.rtt_ms,
                observation.timestamp_utc,
                observation.error,
            )
            path.available = observation.success
            path.last_error = observation.error if not observation.success else None
            # Probe records are experimental data: they are only persisted (and
            # uploaded) while an experiment with a registered client is active.
            # Idle probing still updates the in-memory history for the UI.
            if experiment_id is None:
                continue
            sequence = self._probe_sequences.get(observation.path_id, 0)
            self._probe_sequences[observation.path_id] = sequence + 1
            timeout = bool(
                observation.error and "timeout" in observation.error.lower()
            )
            payload = ProbeObservationCreate(
                path_id=self._server_path_id(observation.path_id),
                path_identifier=observation.path_id,
                event_id=observation.observation_id,
                probe_sequence=sequence,
                sent_at=observation.sent_at_utc,
                received_at=observation.timestamp_utc if observation.success else None,
                rtt_ms=observation.rtt_ms,
                success=observation.success,
                timeout=timeout,
            ).model_dump(mode="json", exclude_none=True)
            # Extra local-only diagnostics; stripped when uploading because the
            # uploader re-validates the payload against the server schema.
            payload.update(
                {
                    "interface": path.interface,
                    "source_ip": path.source_ip,
                    "target_host": path.target_host,
                    "target_port": path.target_port,
                    "error": observation.error,
                    "monotonic_ns": observation.monotonic_ns,
                    "probe_bytes": observation.probe_bytes,
                    "ewma_rtt_ms": history.rtt_ewma.value,
                    "success_probability": history.success_ewma.value,
                }
            )
            self.store.add_event(
                EventType.PROBE,
                client_id,
                payload,
                experiment_id=experiment_id,
            )
        if self._active is not None:
            self._active.counters["probes"] += len(clean)
            self._active.counters["probe_failures"] += sum(
                1 for observation in clean if not observation.success
            )
        return clean

    async def _probe_loop(self) -> None:
        interval_s = self.config.paths.probe_interval_ms / 1000.0
        while not self._shutdown.is_set():
            try:
                await self.probe_all_paths()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Probe loop iteration failed")
            try:
                await asyncio.wait_for(self._shutdown.wait(), timeout=interval_s)
            except asyncio.TimeoutError:
                pass

    # ------------------------------------------------------------------ state

    def measurements(self) -> dict[str, PathMeasurement]:
        result: dict[str, PathMeasurement] = {}
        for path_id, path in self.paths.items():
            measurement = self._history(path_id).measurement(
                path_id, path.available, path.last_error
            )
            measurement.server_path_id = self._server_path_id(path_id)
            result[path_id] = measurement
        return result

    def path_infos(self) -> list[dict[str, Any]]:
        result = []
        for path in self.paths.values():
            info = path.to_info()
            info.server_path_id = self._server_path_id(path.path_id)
            result.append(info.model_dump(mode="json"))
        return result

    def _running_experiment_id(self) -> str | None:
        if self._active and self._active.state == ExperimentStatus.RUNNING:
            return self._active.spec.experiment_id
        return None

    def experiment_status(self) -> dict[str, Any]:
        run = self._active
        if run is None:
            return {
                "experiment_id": None,
                "name": None,
                "state": "idle",
                "started_at": None,
                "stopped_at": None,
                "elapsed_s": 0.0,
                "config": None,
                "counters": _initial_counters(),
                "error": None,
            }
        if run.state in {
            ExperimentStatus.RUNNING,
            ExperimentStatus.INITIALIZING,
            ExperimentStatus.STOPPING,
        }:
            elapsed = (monotonic_ns() - run.started_monotonic_ns) / 1_000_000_000.0
        elif run.final_elapsed_s is not None:
            elapsed = run.final_elapsed_s
        else:
            elapsed = 0.0
        return {
            "experiment_id": run.spec.experiment_id,
            "name": run.spec.experiment_name,
            "state": run.state.value,
            "started_at": run.started_at,
            "stopped_at": run.stopped_at,
            "elapsed_s": max(0.0, elapsed),
            "config": run.spec.model_dump(mode="json", exclude={"client_token"}),
            "counters": dict(run.counters),
            "error": run.error,
        }

    def status(self) -> dict[str, Any]:
        now = monotonic_ns()
        return {
            "process": {
                "status": "running" if self._started else "stopped",
                "pid": os.getpid(),
                "started_at": self.started_at,
                "uptime_s": (now - self.started_monotonic_ns) / 1_000_000_000.0,
                "client_id": (
                    self._active.spec.client_id if self._active else self.config.client.id
                ),
                "client_name": self.config.client.name,
                "cloud_configured": bool(self.cloud.client_token),
            },
            "paths": self.path_infos(),
            "path_count": len(self.paths),
            "available_path_count": sum(1 for path in self.paths.values() if path.available),
            "experiment": self.experiment_status(),
            "upload": self.uploader.status(),
        }

    # ------------------------------------------------------------------ experiment

    async def start_experiment(self, spec: FreshExperimentSpec) -> dict[str, Any]:
        async with self._start_lock:
            if not self._started:
                await self.start()
            if self._active and self._active.state in {
                ExperimentStatus.RUNNING,
                ExperimentStatus.INITIALIZING,
                ExperimentStatus.STOPPING,
            }:
                raise RuntimeError(
                    f"experiment {self._active.spec.experiment_id} is already {self._active.state.value}"
                )
            if not spec.experiment_id or not spec.client_token:
                raise ValueError("experiment_id and client_token are required")

            # The data plane uses the client token obtained at registration.
            self.cloud.set_client_token(spec.client_token)
            self.uploader.active_experiment_id = spec.experiment_id
            for path_id in self.paths:
                self._history(path_id).reconfigure(
                    spec.heuristic.history_size, spec.heuristic.ewma_alpha
                )

            run = RunningExperiment(spec=spec, state=ExperimentStatus.RUNNING)
            self._active = run
            self.store.add_event(
                EventType.EXPERIMENT,
                spec.client_id,
                {
                    "event": "experiment_started",
                    "experiment_id": spec.experiment_id,
                    "name": spec.experiment_name,
                    "state": ExperimentStatus.RUNNING.value,
                    "started_at": run.started_at,
                    "config": spec.model_dump(mode="json", exclude={"client_token"}),
                },
                experiment_id=spec.experiment_id,
            )
            self.uploader.notify()
            run.task = asyncio.create_task(
                self._run_experiment(run), name=f"experiment-{spec.experiment_id}"
            )
            return self.experiment_status()

    async def stop_experiment(
        self, reason: str = "user requested", wait: bool = True
    ) -> dict[str, Any]:
        run = self._active
        if run is None or run.state in {
            ExperimentStatus.COMPLETED,
            ExperimentStatus.STOPPED,
            ExperimentStatus.FAILED,
        }:
            return self.experiment_status()
        run.state = ExperimentStatus.STOPPING
        run.stop_event.set()
        self.store.add_event(
            EventType.EXPERIMENT,
            run.spec.client_id,
            {
                "event": "experiment_stopping",
                "experiment_id": run.spec.experiment_id,
                "reason": reason,
                "stopping_at": utc_now_iso(),
            },
            experiment_id=run.spec.experiment_id,
        )
        if wait and run.task is not None and run.task is not asyncio.current_task():
            try:
                await asyncio.wait_for(asyncio.shield(run.task), timeout=15.0)
            except asyncio.TimeoutError:
                run.task.cancel()
                try:
                    await run.task
                except (asyncio.CancelledError, Exception):
                    pass
        self.uploader.notify()
        return self.experiment_status()

    async def _run_experiment(self, run: RunningExperiment) -> None:
        spec = run.spec
        generator = UpdateGenerator(
            experiment_id=spec.experiment_id,
            client_id=spec.client_id,
            payload_size_bytes=spec.payload_size_bytes,
            deadline_ms=spec.deadline_ms,
        )
        interval_ns = spec.generation_interval_ms * 1_000_000
        duration_ns = int(spec.duration_s * 1_000_000_000) if spec.duration_s else None
        next_generation = monotonic_ns()
        stop_reason = "completed"

        try:
            while not run.stop_event.is_set():
                now = monotonic_ns()
                if duration_ns is not None and now - run.started_monotonic_ns >= duration_ns:
                    break

                update = generator.generate()
                run.counters["updates_generated"] += 1
                measurements = self.measurements()
                remaining = SchedulingService.remaining_lifetime_ms(update)
                result = self.scheduler.decide(spec, update, measurements, remaining)
                if result.decision == Decision.DROP:
                    run.counters["decisions_drop"] += 1
                elif result.decision == Decision.SEND:
                    run.counters["decisions_send"] += 1
                else:
                    run.counters["decisions_replicate"] += 1

                if result.decision != Decision.DROP and result.selected_path_ids:
                    task = asyncio.create_task(
                        self._transmit_update(run, update, result),
                        name=f"transmit-{update.update_id}",
                    )
                    self._background.add(task)
                    task.add_done_callback(self._background.discard)

                next_generation = max(next_generation + interval_ns, monotonic_ns())
                wait_until = next_generation
                if duration_ns is not None:
                    stop_at = run.started_monotonic_ns + duration_ns
                    wait_until = min(wait_until, stop_at)
                wait_s = max(0.0, (wait_until - monotonic_ns()) / 1_000_000_000.0)
                if wait_s > 0:
                    try:
                        await asyncio.wait_for(run.stop_event.wait(), timeout=wait_s)
                    except asyncio.TimeoutError:
                        pass
            if run.stop_event.is_set():
                stop_reason = "stopped"
        except asyncio.CancelledError:
            stop_reason = "stopped"
            run.error = "experiment task was cancelled"
            raise
        except Exception as exc:
            logger.exception("Experiment failed")
            stop_reason = "failed"
            run.error = f"{type(exc).__name__}: {exc}"
        finally:
            await self._finish_experiment(run, stop_reason)

    async def _finish_experiment(self, run: RunningExperiment, reason: str) -> None:
        pending = [task for task in self._background if not task.done()]
        if pending:
            timeout_s = max(
                1.0,
                (run.spec.deadline_ms + self.config.cloud.request_timeout_ms) / 1000.0,
            )
            if reason == "stopped":
                timeout_s = min(timeout_s, 3.0)
            _, still_pending = await asyncio.wait(pending, timeout=timeout_s)
            for task in still_pending:
                task.cancel()
            if still_pending:
                await asyncio.gather(*still_pending, return_exceptions=True)

        run.final_elapsed_s = (monotonic_ns() - run.started_monotonic_ns) / 1_000_000_000.0
        run.stopped_at = utc_now_iso()
        if reason == "failed":
            run.state = ExperimentStatus.FAILED
        elif reason == "stopped":
            run.state = ExperimentStatus.STOPPED
        else:
            run.state = ExperimentStatus.COMPLETED
        self.store.add_event(
            EventType.EXPERIMENT,
            run.spec.client_id,
            {
                "event": "experiment_finished",
                "experiment_id": run.spec.experiment_id,
                "state": run.state.value,
                "reason": reason,
                "started_at": run.started_at,
                "stopped_at": run.stopped_at,
                "elapsed_s": run.final_elapsed_s,
                "counters": dict(run.counters),
                "error": run.error,
            },
            experiment_id=run.spec.experiment_id,
        )
        self.uploader.notify()

    async def _transmit_update(
        self, run: RunningExperiment, update: GeneratedUpdate, result: HeuristicResult
    ) -> None:
        try:
            execution: UpdateExecution = await self.scheduler.execute(
                run.spec, update, result, dict(self.paths)
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Transmission task failed")
            run.counters["transmission_errors"] += 1
            return
        run.counters["transmission_attempts"] += execution.attempts
        run.counters["transmissions"] += execution.handed_off
        run.counters["transmissions_success"] += execution.successful
        run.counters["transmissions_failed"] += execution.failed
        run.counters["transmission_errors"] += execution.attempts - execution.handed_off
        run.counters["receptions"] += execution.receptions
        run.counters["bytes_transmitted"] += execution.bytes_transmitted

    # ------------------------------------------------------------------ reporting

    def upload_status(self) -> dict[str, Any]:
        return self.uploader.status()

    @staticmethod
    def _wrap(event) -> dict[str, Any]:
        return event_to_dict(event)

    def monitoring(self, limit: int = 50) -> dict[str, Any]:
        records = self.store.recent(limit=limit, event_type=EventType.MEASUREMENT_RECORD)
        updates, decisions, transmissions, receptions = [], [], [], []
        for event in records:
            payload = event.payload or {}
            if payload.get("update"):
                updates.append(self._wrap(event).copy() | {"payload": payload["update"]})
            if payload.get("decision"):
                decisions.append(self._wrap(event).copy() | {"payload": payload["decision"]})
            if payload.get("transmission"):
                transmissions.append(self._wrap(event).copy() | {"payload": payload["transmission"]})
            if payload.get("reception"):
                receptions.append(self._wrap(event).copy() | {"payload": payload["reception"]})
        return {
            "experiment": self.experiment_status(),
            "upload": self.uploader.status(),
            "updates": updates,
            "decisions": decisions,
            "transmissions": transmissions,
            "transmission_errors": [
                event_to_dict(e)
                for e in self.store.recent(limit=limit, event_type=EventType.TRANSMISSION_ERROR)
            ],
            "receptions": receptions,
            "probes": [
                event_to_dict(e)
                for e in self.store.recent(limit=limit, event_type=EventType.PROBE)
            ],
            "paths": [m.model_dump(mode="json") for m in self.measurements().values()],
        }

    def events(
        self,
        experiment_id: str | None = None,
        limit: int = 1000,
        event_type: str | None = None,
    ) -> list[dict[str, Any]]:
        if experiment_id:
            events = self.store.experiment_events(experiment_id, limit=limit)
            if event_type:
                events = [e for e in events if e.event_type.value == event_type]
            return [event_to_dict(e) for e in events]
        events = self.store.recent(limit=limit, event_type=event_type)
        return [event_to_dict(e) for e in events]
