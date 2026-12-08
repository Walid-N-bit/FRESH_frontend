"""Scheduling, decision recording, and application-data transmission."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from urllib.parse import urlencode

from shared.configuration import AppConfig
from shared.schemas import (
    Decision,
    DecisionCreate,
    EventType,
    FreshExperimentSpec,
    HeuristicResult,
    MeasurementRecord,
    PathMeasurement,
    ReceptionCreate,
    TransmissionCreate,
    UpdateCreate,
)
from shared.utils import monotonic_ns, new_event_id, new_transmission_id, utc_now_iso

from ..event_logging import EventStore
from ..generation import GeneratedUpdate
from ..heuristic import FreshHeuristic
from ..networking import NetworkPath
from .transport import PathBoundTransport

logger = logging.getLogger(__name__)


@dataclass
class TransmissionOutcome:
    transmission_id: str
    path_id: str
    handed_to_transport: bool
    success: bool
    http_status: int | None = None
    reception_recorded: bool = False
    error: str | None = None
    payload_size_bytes: int = 0


@dataclass
class UpdateExecution:
    outcomes: list[TransmissionOutcome] = field(default_factory=list)

    @property
    def attempts(self) -> int:
        return len(self.outcomes)

    @property
    def handed_off(self) -> int:
        return sum(1 for outcome in self.outcomes if outcome.handed_to_transport)

    @property
    def successful(self) -> int:
        return sum(1 for outcome in self.outcomes if outcome.success)

    @property
    def receptions(self) -> int:
        return sum(1 for outcome in self.outcomes if outcome.reception_recorded)

    @property
    def failed(self) -> int:
        return sum(1 for outcome in self.outcomes if not outcome.success)

    @property
    def bytes_transmitted(self) -> int:
        return sum(
            outcome.payload_size_bytes
            for outcome in self.outcomes
            if outcome.handed_to_transport
        )


class SchedulingService:
    """Turns generated updates into server-shaped measurement records."""

    def __init__(
        self,
        config: AppConfig,
        store: EventStore,
        transport: PathBoundTransport,
    ) -> None:
        self.config = config
        self.store = store
        self.transport = transport

    # ----------------------------------------------------------------- deciding

    def decide(
        self,
        spec: FreshExperimentSpec,
        update: GeneratedUpdate,
        measurements: dict[str, PathMeasurement],
        remaining_lifetime_ms: float,
    ) -> HeuristicResult:
        return FreshHeuristic.evaluate(measurements, remaining_lifetime_ms, spec.heuristic)

    @staticmethod
    def remaining_lifetime_ms(update: GeneratedUpdate) -> float:
        elapsed_ms = (monotonic_ns() - update.generated_monotonic_ns) / 1_000_000.0
        return max(0.0, update.deadline_ms - elapsed_ms)

    def build_update(self, update: GeneratedUpdate, spec: FreshExperimentSpec) -> UpdateCreate:
        return UpdateCreate(
            id=update.update_id,
            update_sequence=update.update_sequence,
            generation_time=update.generated_at_utc,
            payload_size=update.payload_size_bytes,
            deadline_ms=update.deadline_ms,
            clock_offset_ms=spec.clock_offset_ms,
            clock_uncertainty_ms=spec.clock_uncertainty_ms,
        )

    def build_decision(
        self,
        spec: FreshExperimentSpec,
        update: GeneratedUpdate,
        result: HeuristicResult,
    ) -> DecisionCreate:
        best_path_id = None
        if result.estimates and result.estimates[0].path_id in spec.path_ids:
            best_path_id = spec.path_ids[result.estimates[0].path_id]
        return DecisionCreate(
            update_id=update.update_id,
            decision_time=utc_now_iso(),
            remaining_lifetime_ms=max(0, int(round(result.remaining_lifetime_ms))),
            best_path_id=best_path_id,
            best_probability=max(0.0, min(1.0, result.best_probability)),
            selected_paths=list(result.selected_path_ids),
            path_probabilities={
                estimate.path_id: estimate.delivery_probability for estimate in result.estimates
            },
            path_rtt_estimates={
                estimate.path_id: estimate.ewma_rtt_ms for estimate in result.estimates
            },
            candidate_gains=dict(result.candidate_gains),
            history_sizes=dict(result.history_sizes),
            decision=result.decision.to_server(),
        )

    # -------------------------------------------------------------- transmitting

    def _data_url(
        self, update_id: str, transmission_id: str, path_identifier: str, checksum: str
    ) -> str:
        query = urlencode(
            {
                "update_id": update_id,
                "transmission_id": transmission_id,
                "path_identifier": path_identifier,
                "checksum_sha256": checksum,
            }
        )
        return f"{self.config.cloud.base_url}/data?{query}"

    async def _transmit_one(
        self,
        spec: FreshExperimentSpec,
        update: GeneratedUpdate,
        update_create: UpdateCreate,
        decision_create: DecisionCreate,
        path: NetworkPath,
        remaining_lifetime_ms: float,
    ) -> TransmissionOutcome:
        transmission_id = new_transmission_id()
        event_id = new_event_id()
        url = self._data_url(
            update.update_id, transmission_id, path.path_id, update.payload_sha256
        )
        headers = {
            "Authorization": f"Bearer {spec.client_token}",
            "Content-Type": "application/octet-stream",
            "Accept": "application/json",
        }
        timeout_ms = int(
            max(
                100.0,
                min(
                    remaining_lifetime_ms if remaining_lifetime_ms > 0 else 100.0,
                    float(self.config.cloud.request_timeout_ms),
                ),
            )
        )
        result = await self.transport.post_bytes(
            path, url, headers, update.payload, timeout_ms=timeout_ms
        )

        if not result.handed_to_transport:
            self.store.add_event(
                EventType.TRANSMISSION_ERROR,
                spec.client_id,
                {
                    "transmission_id": transmission_id,
                    "update_id": update.update_id,
                    "path_id": path.path_id,
                    "path_identifier": path.path_id,
                    "payload_size": update.payload_size_bytes,
                    "error": result.error,
                    "completed_at": result.completed_at_utc,
                    "duration_ms": result.duration_ms,
                    "remaining_lifetime_ms": remaining_lifetime_ms,
                },
                experiment_id=spec.experiment_id,
            )
            return TransmissionOutcome(
                transmission_id=transmission_id,
                path_id=path.path_id,
                handed_to_transport=False,
                success=False,
                error=result.error,
                payload_size_bytes=update.payload_size_bytes,
            )

        server_path_id = spec.path_ids.get(path.path_id)
        transmission = TransmissionCreate(
            path_id=server_path_id,
            path_identifier=path.path_id,
            id=transmission_id,
            event_id=event_id,
            update_id=update.update_id,
            transmission_time=result.sent_at_utc or utc_now_iso(),
            payload_size=update.payload_size_bytes,
            status="sent" if result.success else "error",
        )

        reception = None
        if result.success and result.response_json is not None:
            server = result.response_json
            reception = ReceptionCreate(
                event_id=new_event_id(),
                update_id=update.update_id,
                transmission_id=transmission_id,
                path_id=server_path_id,
                path_identifier=str(server.get("path_identifier") or path.path_id)[:64],
                reception_time=str(server.get("server_received_at") or utc_now_iso()),
                payload_size=int(
                    server.get("received_payload_size", update.payload_size_bytes)
                ),
                integrity_valid=server.get("integrity_valid"),
            )

        record = MeasurementRecord(
            update=update_create,
            decision=decision_create,
            transmission=transmission,
            reception=reception,
        )
        self.store.add_event(
            EventType.MEASUREMENT_RECORD,
            spec.client_id,
            record.model_dump(mode="json", exclude_none=True),
            experiment_id=spec.experiment_id,
        )
        return TransmissionOutcome(
            transmission_id=transmission_id,
            path_id=path.path_id,
            handed_to_transport=True,
            success=result.success,
            http_status=result.http_status,
            reception_recorded=reception is not None,
            error=result.error,
            payload_size_bytes=update.payload_size_bytes,
        )

    async def execute(
        self,
        spec: FreshExperimentSpec,
        update: GeneratedUpdate,
        result: HeuristicResult,
        paths: dict[str, NetworkPath],
    ) -> UpdateExecution:
        if result.decision == Decision.DROP:
            return UpdateExecution()

        selected_paths = [
            paths[path_id] for path_id in result.selected_path_ids if path_id in paths
        ]
        for path_id in result.selected_path_ids:
            if path_id not in paths:
                logger.warning("Heuristic selected unknown path %s", path_id)
        if not selected_paths:
            return UpdateExecution()

        update_create = self.build_update(update, spec)
        decision_create = self.build_decision(spec, update, result)
        remaining = self.remaining_lifetime_ms(update)

        results = await asyncio.gather(
            *(
                self._transmit_one(
                    spec, update, update_create, decision_create, path, remaining
                )
                for path in selected_paths
            ),
            return_exceptions=True,
        )
        outcomes: list[TransmissionOutcome] = []
        for item in results:
            if isinstance(item, BaseException):
                logger.error("Transmission task failed: %s", item)
                continue
            outcomes.append(item)
        return UpdateExecution(outcomes=outcomes)
