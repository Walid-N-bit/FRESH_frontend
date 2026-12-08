"""Integration tests: FRESH engine <-> transport <-> event outbox <-> cloud.

A real HTTP instance of the mock cloud backend runs in a background thread, so
path-bound sockets, application-data reception, measurement/probe ingestion,
and the idempotent outbox are exercised end to end.
"""

from __future__ import annotations

import asyncio
import uuid

from shared.cloud import CloudClient
from shared.configuration import AppConfig
from shared.schemas import FreshExperimentSpec, HeuristicConfig, PathCreate
from fresh.engine import FreshEngine
from fresh.event_logging import EventStore


def make_config(cloud_url: str, data_dir) -> AppConfig:
    return AppConfig.model_validate(
        {
            "client": {"id": "client_it", "name": "integration"},
            "cloud": {
                "base_url": cloud_url,
                "request_timeout_ms": 2000,
                "upload_batch_size": 50,
                "upload_interval_ms": 100,
            },
            "paths": {
                "auto_discover": False,
                "probe_interval_ms": 100,
                "probe_timeout_ms": 1000,
                "manual": [{"path_id": "loopback", "name": "Loopback", "source_ip": None}],
            },
            "storage": {"data_dir": str(data_dir)},
        }
    )


async def register(cloud: CloudClient) -> tuple[str, str, str, str]:
    """Register a user, experiment, client, and path; return the needed IDs."""

    username = f"it_{uuid.uuid4().hex[:8]}"
    await cloud.register_user(username, "correct-horse")
    await cloud.login(username, "correct-horse")
    experiment = await cloud.create_experiment("integration", configuration={"x": 1})
    registered = await cloud.register_client(experiment.id, "integration-laptop")
    path = await cloud.create_path(
        PathCreate(
            path_identifier="loopback", interface_name="lo", source_address="127.0.0.1"
        )
    )
    return experiment.id, registered.client.id, registered.client_token, path.id


async def wait_for_completion(engine: FreshEngine, timeout_s: float = 15.0) -> dict:
    deadline = asyncio.get_running_loop().time() + timeout_s
    while asyncio.get_running_loop().time() < deadline:
        status = engine.experiment_status()
        if status["state"] in {"completed", "failed", "stopped"}:
            return status
        await asyncio.sleep(0.05)
    raise AssertionError(f"experiment did not finish: {engine.experiment_status()}")


async def drain_uploader(engine: FreshEngine, max_rounds: int = 60) -> None:
    for _ in range(max_rounds):
        if engine.store.stats()["pending"] == 0:
            return
        await engine.uploader.upload_once()


async def test_engine_runs_experiment_and_records_all_stages(
    cloud_server, tmp_path
) -> None:
    config = make_config(cloud_server, tmp_path / "data")
    store = EventStore(tmp_path / "data" / "events.db")
    cloud = CloudClient(config.cloud)
    engine = FreshEngine(config, store, cloud)

    experiment_id, client_id, client_token, path_id = await register(cloud)

    await engine.start()
    spec = FreshExperimentSpec(
        experiment_id=experiment_id,
        experiment_name="integration",
        client_id=client_id,
        client_token=client_token,
        payload_size_bytes=333,
        generation_interval_ms=80,
        deadline_ms=1500,
        duration_s=0.8,
        heuristic=HeuristicConfig(
            history_size=10,
            ewma_alpha=0.5,
            drop_threshold=0.01,
            marginal_gain_threshold=0.9,
        ),
        path_ids={"loopback": path_id},
    )
    runtime = await engine.start_experiment(spec)
    assert runtime["state"] == "running"

    status = await wait_for_completion(engine)
    assert status["state"] == "completed", status
    counters = status["counters"]
    assert counters["updates_generated"] > 0
    assert counters["transmissions"] > 0
    assert counters["receptions"] > 0
    assert counters["transmission_errors"] == 0

    await drain_uploader(engine)
    stats = store.stats()
    assert stats["pending"] == 0
    assert stats["uploaded"] > 0

    events = await cloud.get_experiment_events(experiment_id)
    assert len(events.updates) > 0
    assert len(events.transmissions) > 0
    assert len(events.receptions) > 0
    assert len(events.probe_observations) > 0
    # The received volume equals the sum of unique delivered payloads.
    assert all(update.payload_size == 333 for update in events.updates)
    results = await cloud.get_experiment_results(experiment_id)
    assert results.counts.transmissions == len(events.transmissions)
    assert results.totals.received_payload_bytes > 0

    await engine.shutdown()
    await cloud.close()


async def test_drop_decision_is_not_recorded_as_transmission(
    cloud_server, tmp_path
) -> None:
    config = make_config(cloud_server, tmp_path / "data")
    store = EventStore(tmp_path / "data" / "events.db")
    cloud = CloudClient(config.cloud)
    engine = FreshEngine(config, store, cloud)
    experiment_id, client_id, client_token, path_id = await register(cloud)

    await engine.start()
    spec = FreshExperimentSpec(
        experiment_id=experiment_id,
        experiment_name="drop-everything",
        client_id=client_id,
        client_token=client_token,
        payload_size_bytes=64,
        generation_interval_ms=60,
        deadline_ms=50,
        duration_s=0.4,
        heuristic=HeuristicConfig(drop_threshold=0.1, min_samples=1000),
        path_ids={"loopback": path_id},
    )
    await engine.start_experiment(spec)
    status = await wait_for_completion(engine)
    assert status["counters"]["updates_generated"] > 0
    assert status["counters"]["transmissions"] == 0
    assert status["counters"]["decisions_drop"] == status["counters"]["updates_generated"]

    measurement_records = store.recent(event_type="measurement_record", limit=100)
    assert measurement_records == [], "a DROP decision must not create a transmission"

    await engine.shutdown()
    await cloud.close()
