from __future__ import annotations

from shared.schemas import EventType, StoredEvent
from fresh.event_logging import EventStore


def test_event_is_buffered_until_acknowledged(tmp_path) -> None:
    store = EventStore(tmp_path / "events.db")
    event_id = store.add_event(
        EventType.MEASUREMENT_RECORD,
        "client_a",
        {"update": {"id": "u1"}, "transmission": {"id": "t1"}},
        experiment_id="exp_1",
    )
    pending = store.pending()
    assert len(pending) == 1
    assert pending[0].event_id == event_id
    assert pending[0].event_type == EventType.MEASUREMENT_RECORD

    stats = store.stats()
    assert stats["pending"] == 1
    assert stats["uploaded"] == 0

    store.mark_uploaded([event_id])
    assert store.pending() == []
    stats = store.stats()
    assert stats["pending"] == 0
    assert stats["uploaded"] == 1
    assert stats["last_uploaded_at"]
    assert store.pending_for_experiment("exp_1") == []


def test_local_only_events_are_not_pending(tmp_path) -> None:
    store = EventStore(tmp_path / "events.db")
    store.add_event(EventType.EXPERIMENT, "client_a", {"event": "started"})
    store.add_event(EventType.SYSTEM, "client_a", {"event": "started"})
    store.add_event(EventType.TRANSMISSION_ERROR, "client_a", {"error": "timeout"})
    assert store.pending() == []
    stats = store.stats()
    assert stats["total"] == 3
    assert stats["pending"] == 0
    assert stats["uploaded"] == 3
    # They remain readable for monitoring.
    assert len(store.recent()) == 3


def test_duplicate_event_id_is_idempotent(tmp_path) -> None:
    store = EventStore(tmp_path / "events.db")
    store.add_event(EventType.PROBE, "client_a", {"rtt_ms": 1.0}, event_id="evt_same")
    store.add_event(EventType.PROBE, "client_a", {"rtt_ms": 2.0}, event_id="evt_same")
    events = store.recent()
    assert len(events) == 1
    assert events[0].payload == {"rtt_ms": 1.0}
    assert store.stats()["total"] == 1


def test_pending_order_and_limit(tmp_path) -> None:
    store = EventStore(tmp_path / "events.db")
    for index in range(5):
        store.add_event(
            EventType.PROBE,
            "client_a",
            {"index": index},
            created_at=f"2026-01-01T00:00:0{index}.000Z",
        )
    pending = store.pending(limit=3)
    assert [event.payload["index"] for event in pending] == [0, 1, 2]


def test_upload_attempt_counter_and_error_are_recorded(tmp_path) -> None:
    store = EventStore(tmp_path / "events.db")
    event_id = store.add_event(EventType.PROBE, "client_a", {})
    store.record_upload_attempt([event_id], "network down")
    store.record_upload_attempt([event_id], "still down")
    with store._connect() as conn:
        row = conn.execute(
            "SELECT upload_attempts, last_upload_error FROM events WHERE event_id = ?",
            (event_id,),
        ).fetchone()
    assert row["upload_attempts"] == 2
    assert row["last_upload_error"] == "still down"


def test_pending_can_be_scoped_to_an_experiment(tmp_path) -> None:
    store = EventStore(tmp_path / "events.db")
    store.add_event(EventType.PROBE, "c", {"i": 1}, experiment_id="exp_1")
    store.add_event(EventType.PROBE, "c", {"i": 2}, experiment_id="exp_2")
    store.add_event(EventType.PROBE, "c", {"i": 3})  # no association
    scoped = store.pending(experiment_id="exp_1")
    assert sorted(event.payload["i"] for event in scoped) == [1, 3]
    assert len(store.pending()) == 3


def test_discard_unscoped_pending_probes(tmp_path) -> None:
    store = EventStore(tmp_path / "events.db")
    store.add_event(EventType.PROBE, "c", {"i": 1})
    store.add_event(EventType.PROBE, "c", {"i": 2}, experiment_id="exp_1")
    store.add_event(EventType.MEASUREMENT_RECORD, "c", {"i": 3})
    assert store.discard_unscoped_pending_probes() == 1
    remaining = store.pending()
    assert len(remaining) == 2
    assert {event.payload["i"] for event in remaining} == {2, 3}
    assert store.discard_unscoped_pending_probes() == 0


def test_add_many_and_experiment_filtering(tmp_path) -> None:
    store = EventStore(tmp_path / "events.db")
    events = [
        StoredEvent(
            event_id=f"evt_{index}",
            event_type=EventType.PROBE,
            experiment_id="exp_1" if index < 2 else "exp_2",
            client_id="client_a",
            created_at=f"2026-01-01T00:00:0{index}.000Z",
            payload={"index": index},
        )
        for index in range(3)
    ]
    assert store.add_many(events) == 3
    assert len(store.pending()) == 3
    experiment_events = store.experiment_events("exp_1")
    assert [event.event_id for event in experiment_events] == ["evt_0", "evt_1"]
    assert len(store.recent(event_type=EventType.PROBE)) == 3
