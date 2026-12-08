"""Application-level models shared by the local backend and the FRESH process."""

from __future__ import annotations

from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from .server import DecisionValue, MeasurementRecord


class ExperimentStatus(str, Enum):
    """Lifecycle state tracked by the client.

    The cloud server stores a free-form status string; the client mirrors it
    into these values for display.
    """

    CONFIGURED = "configured"
    INITIALIZING = "initializing"
    RUNNING = "running"
    STOPPING = "stopping"
    STOPPED = "stopped"
    COMPLETED = "completed"
    FAILED = "failed"


class EventType(str, Enum):
    """Kinds of records kept in the local outbox."""

    MEASUREMENT_RECORD = "measurement_record"
    PROBE = "probe"
    TRANSMISSION_ERROR = "transmission_error"
    EXPERIMENT = "experiment"
    SYSTEM = "system"


# Local events that are never uploaded to the cloud (no server representation).
LOCAL_ONLY_EVENT_TYPES = {
    EventType.EXPERIMENT,
    EventType.SYSTEM,
    EventType.TRANSMISSION_ERROR,
}


class Decision(str, Enum):
    DROP = "DROP"
    SEND = "SEND"
    REPLICATE = "REPLICATE"

    def to_server(self) -> DecisionValue:
        return DecisionValue(self.value)


class HeuristicConfig(BaseModel):
    """Tunable parameters of the FRESH heuristic.

    ``history_size`` is the number of most recent probe observations retained
    per path (M = 30 by default).  ``ewma_alpha`` is the weight of the newest
    observation in the exponentially weighted moving average.
    """

    model_config = ConfigDict(extra="forbid")

    history_size: int = Field(default=30, ge=2, le=10_000)
    ewma_alpha: float = Field(default=0.3, gt=0.0, le=1.0)
    drop_threshold: float = Field(default=0.10, ge=0.0, le=1.0)
    marginal_gain_threshold: float = Field(default=0.05, ge=0.0, le=1.0)
    min_samples: int = Field(default=1, ge=1)
    delay_model: str = "exponential"


class ExperimentConfig(BaseModel):
    """Complete, self-contained description of one experimental run.

    ``experiment_id`` is the cloud server's experiment UUID.  The configuration
    is snapshotted by the local backend and stored both locally and in the
    server's ``configuration`` field so the conditions can be reconstructed.
    """

    model_config = ConfigDict(extra="forbid")

    experiment_id: str = ""
    name: str = Field(default="Untitled experiment", min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=4096)
    payload_size_bytes: int = Field(default=1024, ge=1, le=50_000_000)
    generation_interval_ms: int = Field(default=500, ge=1, le=3_600_000)
    deadline_ms: int = Field(default=2000, ge=1, le=3_600_000)
    duration_s: float | None = Field(default=None, gt=0.0, le=86400.0)
    heuristic: HeuristicConfig = Field(default_factory=HeuristicConfig)


class ClientCreateExperiment(BaseModel):
    """Request body accepted by the local backend for a new experiment."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(default="Untitled experiment", min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=4096)
    payload_size_bytes: int = Field(default=1024, ge=1, le=50_000_000)
    generation_interval_ms: int = Field(default=500, ge=1, le=3_600_000)
    deadline_ms: int = Field(default=2000, ge=1, le=3_600_000)
    duration_s: float | None = Field(default=None, gt=0.0, le=86400.0)
    heuristic: HeuristicConfig = Field(default_factory=HeuristicConfig)


class ExperimentRecord(BaseModel):
    """Backend record of an experiment, including its configuration snapshot."""

    experiment_id: str
    client_id: str
    name: str
    status: ExperimentStatus
    config: ExperimentConfig
    created_at: str
    started_at: str | None = None
    stopped_at: str | None = None
    error: str | None = None


class PathInfo(BaseModel):
    path_id: str
    name: str
    interface: str | None = None
    source_ip: str | None = None
    target_host: str
    target_port: int
    available: bool = True
    last_error: str | None = None
    server_path_id: str | None = None


class ProbeObservation(BaseModel):
    observation_id: str
    path_id: str
    success: bool
    rtt_ms: float | None = None
    timestamp_utc: str
    monotonic_ns: int
    error: str | None = None
    probe_bytes: int = 0
    sent_at_utc: str | None = None


class PathMeasurement(BaseModel):
    """Current, heuristic-ready statistics of one communication path."""

    path_id: str
    available: bool = False
    ewma_rtt_ms: float | None = None
    success_probability: float = 0.0
    sample_count: int = 0
    success_count: int = 0
    failure_count: int = 0
    last_probe_utc: str | None = None
    last_rtt_ms: float | None = None
    last_error: str | None = None
    recent_rtt_ms: list[float] = Field(default_factory=list)
    server_path_id: str | None = None


class PathEstimate(BaseModel):
    path_id: str
    success_probability: float
    on_time_probability: float
    delivery_probability: float
    ewma_rtt_ms: float | None = None
    sample_count: int = 0


class HeuristicResult(BaseModel):
    decision: Decision
    selected_path_ids: list[str] = Field(default_factory=list)
    estimates: list[PathEstimate] = Field(default_factory=list)
    combined_probability: float = 0.0
    remaining_lifetime_ms: float = 0.0
    reason: str = ""
    drop_threshold: float = 0.0
    marginal_gain_threshold: float = 0.0
    best_probability: float = 0.0
    candidate_gains: dict[str, float] = Field(default_factory=dict)
    history_sizes: dict[str, int] = Field(default_factory=dict)


class FreshExperimentSpec(BaseModel):
    """Everything FRESH needs to execute one server-registered experiment."""

    experiment_id: str
    experiment_name: str = ""
    client_id: str
    client_token: str
    payload_size_bytes: int
    generation_interval_ms: int
    deadline_ms: int
    duration_s: float | None = None
    heuristic: HeuristicConfig = Field(default_factory=HeuristicConfig)
    # Maps the local path identifier to the cloud-assigned path UUID.
    path_ids: dict[str, str] = Field(default_factory=dict)
    clock_offset_ms: float = 0.0
    clock_uncertainty_ms: float | None = None


class StoredEvent(BaseModel):
    event_id: str
    event_type: EventType
    experiment_id: str | None = None
    client_id: str
    created_at: str
    payload: dict[str, Any]


class MeasurementBatch(BaseModel):
    """An uploadable batch of combined measurement records."""

    records: list[MeasurementRecord]
