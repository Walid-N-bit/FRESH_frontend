"""Application-update generation."""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass

from shared.utils import monotonic_ns, new_update_id, utc_now_iso


@dataclass(frozen=True)
class GeneratedUpdate:
    update_id: str
    update_sequence: int
    experiment_id: str
    client_id: str
    generated_at_utc: str
    generated_monotonic_ns: int
    payload: bytes
    deadline_ms: int

    @property
    def payload_size_bytes(self) -> int:
        return len(self.payload)

    @property
    def payload_sha256(self) -> str:
        return hashlib.sha256(self.payload).hexdigest()


class UpdateGenerator:
    """Generates uniquely identified updates with exact-size random payloads.

    The payload is generated exactly once per update and is retained on the
    update object, so replicated transmissions reuse the identical bytes.
    IDs are canonical UUIDs because they are persisted by the cloud server.
    """

    def __init__(
        self,
        *,
        experiment_id: str,
        client_id: str,
        payload_size_bytes: int,
        deadline_ms: int,
        start_sequence: int = 0,
    ) -> None:
        self.experiment_id = experiment_id
        self.client_id = client_id
        self.payload_size_bytes = payload_size_bytes
        self.deadline_ms = deadline_ms
        self._next_sequence = start_sequence

    def generate(self) -> GeneratedUpdate:
        payload = secrets.token_bytes(self.payload_size_bytes)
        if len(payload) != self.payload_size_bytes:  # pragma: no cover - defensive
            raise RuntimeError("payload generator produced an incorrect number of bytes")
        update = GeneratedUpdate(
            update_id=new_update_id(),
            update_sequence=self._next_sequence,
            experiment_id=self.experiment_id,
            client_id=self.client_id,
            generated_at_utc=utc_now_iso(),
            generated_monotonic_ns=monotonic_ns(),
            payload=payload,
            deadline_ms=self.deadline_ms,
        )
        self._next_sequence += 1
        return update
