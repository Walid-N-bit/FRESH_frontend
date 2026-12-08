"""Pydantic models mirroring the cloud server's OpenAPI schemas.

Field names, types, and optionality follow ``server_api.json``.  UUID fields
are kept as strings: the client generates canonical UUID4 strings and the
server performs the authoritative validation.
"""

from __future__ import annotations

from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class ServerModel(BaseModel):
    """Base for cloud API models.

    Extra fields are ignored on input (so newer server responses still parse)
    and nothing is sent unless it is part of the declared schema.
    """

    model_config = ConfigDict(extra="ignore")


# --------------------------------------------------------------------- enums


class DecisionValue(str, Enum):
    SEND = "SEND"
    REPLICATE = "REPLICATE"
    DROP = "DROP"


# ---------------------------------------------------------------------- auth


class UserCreate(ServerModel):
    username: str = Field(min_length=3, max_length=32)
    password: str = Field(min_length=8, max_length=128)


class UserUpdate(ServerModel):
    username: str | None = Field(default=None, min_length=3, max_length=32)
    password: str | None = Field(default=None, min_length=8, max_length=128)


class UserRead(ServerModel):
    id: str
    username: str
    created_at: str
    is_active: bool


class Token(ServerModel):
    access_token: str
    token_type: str = "bearer"


class LoginRequest(ServerModel):
    """Form fields accepted by ``POST /users/login``."""

    username: str
    password: str
    grant_type: str | None = "password"
    scope: str = ""
    client_id: str | None = None
    client_secret: str | None = None


# ------------------------------------------------------------------- clients


class ClientRegister(ServerModel):
    experiment_id: str
    client_name: str = Field(min_length=1, max_length=128)
    os_name: str | None = Field(default=None, max_length=64)
    os_version: str | None = Field(default=None, max_length=64)
    client_version: str | None = Field(default=None, max_length=64)


class ClientUpdate(ServerModel):
    client_name: str | None = Field(default=None, min_length=1, max_length=128)
    os_name: str | None = Field(default=None, max_length=64)
    os_version: str | None = Field(default=None, max_length=64)
    client_version: str | None = Field(default=None, max_length=64)


class ClientRead(ServerModel):
    id: str
    experiment_id: str
    client_name: str
    os_name: str | None
    os_version: str | None
    client_version: str | None
    registered_at: str


class ClientRegistered(ServerModel):
    client: ClientRead
    client_token: str


# --------------------------------------------------------------------- paths


class PathCreate(ServerModel):
    path_identifier: str = Field(min_length=1, max_length=64)
    interface_name: str | None = Field(default=None, max_length=64)
    technology: str | None = Field(default=None, max_length=32)
    source_address: str | None = Field(default=None, max_length=64)


class PathUpdate(ServerModel):
    path_identifier: str | None = Field(default=None, min_length=1, max_length=64)
    interface_name: str | None = Field(default=None, max_length=64)
    technology: str | None = Field(default=None, max_length=32)
    source_address: str | None = Field(default=None, max_length=64)


class PathRead(ServerModel):
    id: str
    client_id: str
    path_identifier: str
    interface_name: str | None
    technology: str | None
    source_address: str | None
    created_at: str


# --------------------------------------------------------------- experiments


class ExperimentCreate(ServerModel):
    name: str = Field(min_length=1, max_length=128)
    description: str | None = Field(default=None, max_length=4096)
    configuration: dict[str, Any] = Field(default_factory=dict)
    algorithm_version: str | None = Field(default=None, max_length=64)


class ExperimentUpdate(ServerModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    description: str | None = Field(default=None, max_length=4096)
    configuration: dict[str, Any] | None = None
    algorithm_version: str | None = Field(default=None, max_length=64)


class ExperimentRead(ServerModel):
    id: str
    user_id: str
    name: str
    description: str | None
    status: str
    configuration: dict[str, Any]
    algorithm_version: str | None
    started_at: str | None
    ended_at: str | None
    created_at: str


class ExperimentStatusRead(ServerModel):
    id: str
    status: str
    started_at: str | None
    ended_at: str | None


class ExperimentCounts(ServerModel):
    clients: int
    paths: int
    updates: int
    decisions: int
    transmissions: int
    receptions: int
    probe_observations: int


class ExperimentTotals(ServerModel):
    transmitted_payload_bytes: int
    received_payload_bytes: int


class ExperimentResults(ServerModel):
    experiment: ExperimentRead
    counts: ExperimentCounts
    totals: ExperimentTotals


# ------------------------------------------------------------------- records


class UpdateCreate(ServerModel):
    id: str | None = None
    update_sequence: int = Field(ge=0)
    generation_time: str
    payload_size: int = Field(gt=0)
    deadline_ms: int = Field(ge=0)
    clock_offset_ms: float | None = None
    clock_uncertainty_ms: float | None = Field(default=None, ge=0)


class UpdateRead(ServerModel):
    id: str
    client_id: str
    update_sequence: int
    generation_time: str
    payload_size: int
    deadline_ms: int
    clock_offset_ms: float | None
    clock_uncertainty_ms: float | None
    created_at: str


class DecisionCreate(ServerModel):
    update_id: str
    decision_time: str
    remaining_lifetime_ms: int
    best_path_id: str | None = None
    best_probability: float = Field(ge=0, le=1)
    selected_paths: list[str] = Field(default_factory=list)
    path_probabilities: dict[str, float] = Field(default_factory=dict)
    path_rtt_estimates: dict[str, float | None] = Field(default_factory=dict)
    candidate_gains: dict[str, float] = Field(default_factory=dict)
    history_sizes: dict[str, int] = Field(default_factory=dict)
    decision: DecisionValue


class DecisionRead(ServerModel):
    id: str
    update_id: str
    decision_time: str
    remaining_lifetime_ms: int
    best_path_id: str | None
    best_probability: float
    selected_paths: list[Any]
    path_probabilities: dict[str, Any]
    path_rtt_estimates: dict[str, Any]
    candidate_gains: dict[str, Any]
    history_sizes: dict[str, Any]
    decision: str


class TransmissionCreate(ServerModel):
    path_id: str | None = None
    path_identifier: str | None = Field(default=None, min_length=1, max_length=64)
    id: str | None = None
    event_id: str
    update_id: str
    transmission_time: str
    payload_size: int = Field(gt=0)
    status: str | None = Field(default=None, max_length=32)


class TransmissionRead(ServerModel):
    id: str
    event_id: str
    update_id: str
    path_id: str | None
    path_identifier: str | None
    transmission_time: str
    payload_size: int
    status: str | None
    server_received_at: str


class ReceptionCreate(ServerModel):
    id: str | None = None
    event_id: str
    update_id: str
    transmission_id: str | None = None
    path_id: str | None = None
    path_identifier: str = Field(min_length=1, max_length=64)
    reception_time: str
    payload_size: int = Field(ge=0)
    integrity_valid: bool | None = None


class ReceptionRead(ServerModel):
    id: str
    event_id: str
    update_id: str
    client_id: str
    transmission_id: str | None
    path_id: str | None
    path_identifier: str
    reception_time: str
    payload_size: int
    integrity_valid: bool | None
    server_received_at: str


class ProbeObservationCreate(ServerModel):
    path_id: str | None = None
    path_identifier: str | None = Field(default=None, min_length=1, max_length=64)
    event_id: str
    probe_sequence: int = Field(ge=0)
    sent_at: str | None = None
    received_at: str | None = None
    rtt_ms: float | None = Field(default=None, ge=0)
    success: bool = False
    timeout: bool = False


class ProbeObservationRead(ServerModel):
    id: str
    event_id: str
    client_id: str
    path_id: str
    probe_sequence: int
    sent_at: str | None
    received_at: str | None
    rtt_ms: float | None
    success: bool
    timeout: bool
    server_received_at: str


class MeasurementRecord(ServerModel):
    update: UpdateCreate
    decision: DecisionCreate | None = None
    transmission: TransmissionCreate
    reception: ReceptionCreate | None = None


class MeasurementRecordRead(ServerModel):
    update: UpdateRead
    decision: DecisionRead | None
    transmission: TransmissionRead
    reception: ReceptionRead | None


# -------------------------------------------------------------- data & acks


class DataReceptionResponse(ServerModel):
    status: Literal["received"] = "received"
    update_id: str
    transmission_id: str
    path_identifier: str
    server_received_at: str
    received_payload_size: int
    integrity_valid: bool | None = None
    checksum_sha256: str | None = None


class BatchIngestionResult(ServerModel):
    records_received: int
    updates_created: int
    decisions_created: int
    transmissions_created: int
    receptions_created: int
    duplicates_skipped: int


class ProbeBatchResult(ServerModel):
    records_received: int
    created: int
    duplicates_skipped: int


# ----------------------------------------------------------------- aggregates


class ExperimentEvents(ServerModel):
    updates: list[UpdateRead] = Field(default_factory=list)
    decisions: list[DecisionRead] = Field(default_factory=list)
    transmissions: list[TransmissionRead] = Field(default_factory=list)
    receptions: list[ReceptionRead] = Field(default_factory=list)
    probe_observations: list[ProbeObservationRead] = Field(default_factory=list)


class ExperimentExport(ServerModel):
    experiment: ExperimentRead
    clients: list[ClientRead] = Field(default_factory=list)
    paths: list[PathRead] = Field(default_factory=list)
    updates: list[UpdateRead] = Field(default_factory=list)
    decisions: list[DecisionRead] = Field(default_factory=list)
    transmissions: list[TransmissionRead] = Field(default_factory=list)
    receptions: list[ReceptionRead] = Field(default_factory=list)
    probe_observations: list[ProbeObservationRead] = Field(default_factory=list)


class ValidationErrorItem(ServerModel):
    loc: list[str | int]
    msg: str
    type: str
    input: Any = None
    ctx: dict[str, Any] | None = None


class HTTPValidationError(ServerModel):
    detail: list[ValidationErrorItem] = Field(default_factory=list)
