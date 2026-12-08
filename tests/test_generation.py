from __future__ import annotations

import hashlib

from fresh.generation import UpdateGenerator
from shared.utils import is_uuid


def generator(**overrides) -> UpdateGenerator:
    options = dict(
        experiment_id="6db22a41-b882-4d31-92b6-e1cd899927a9",
        client_id="05c0aa90-2250-4620-837d-81c596ba91c5",
        payload_size_bytes=64,
        deadline_ms=500,
    )
    options.update(overrides)
    return UpdateGenerator(**options)


def test_payload_has_exactly_configured_size() -> None:
    update = generator(payload_size_bytes=257).generate()
    assert len(update.payload) == 257
    assert update.payload_size_bytes == 257
    assert hashlib.sha256(update.payload).hexdigest() == update.payload_sha256


def test_updates_have_unique_uuids_and_metadata() -> None:
    source = generator()
    first = source.generate()
    second = source.generate()
    assert first.update_id != second.update_id
    assert is_uuid(first.update_id)
    assert first.experiment_id == "6db22a41-b882-4d31-92b6-e1cd899927a9"
    assert first.client_id == "05c0aa90-2250-4620-837d-81c596ba91c5"
    assert first.deadline_ms == 500
    assert first.generated_at_utc.endswith("Z")
    assert first.payload != second.payload  # random payloads


def test_update_sequence_increments() -> None:
    source = generator()
    sequences = [source.generate().update_sequence for _ in range(4)]
    assert sequences == [0, 1, 2, 3]


def test_replication_can_reuse_the_same_payload_bytes() -> None:
    update = generator(payload_size_bytes=1024).generate()
    copies = [update.payload, update.payload]
    assert copies[0] is copies[1]
    assert len(copies[0]) == 1024
