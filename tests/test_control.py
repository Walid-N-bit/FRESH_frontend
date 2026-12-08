"""The control protocol between the local backend and the FRESH process."""

from __future__ import annotations

import asyncio

from shared.cloud import CloudClient
from shared.configuration import AppConfig
from fresh.control import ControlServer
from fresh.engine import FreshEngine
from fresh.event_logging import EventStore
from local_backend.services.fresh_manager import FreshManager


def make_config(data_dir) -> AppConfig:
    return AppConfig.model_validate(
        {
            "client": {"id": "client_ctl", "name": "control-test"},
            "paths": {"auto_discover": False},
            "storage": {"data_dir": str(data_dir)},
        }
    )


async def test_idle_probing_is_not_recorded_as_experimental_data(tmp_path) -> None:
    config = make_config(tmp_path)
    store = EventStore(tmp_path / "events.db")
    cloud = CloudClient(config.cloud)
    engine = FreshEngine(config, store, cloud)
    await engine.start()

    await engine.probe_all_paths()

    assert store.recent(event_type="probe") == []
    # Measurements are still available in memory for the dashboard.
    measurement = next(iter(engine.measurements().values()))
    assert measurement.sample_count >= 1

    await engine.shutdown()
    await cloud.close()


async def test_ping_and_status_round_trip(tmp_path) -> None:
    config = make_config(tmp_path)
    store = EventStore(tmp_path / "events.db")
    cloud = CloudClient(config.cloud)
    engine = FreshEngine(config, store, cloud)
    await engine.start()

    server = ControlServer(engine, host="127.0.0.1", port=0)
    await server.start()
    port = server.bound_port
    assert port > 0

    manager = FreshManager(config, tmp_path / "config.json")
    manager.host, manager.port, manager.control_ready = "127.0.0.1", port, True

    pong = await manager.call("ping")
    assert pong["pong"] is True
    assert pong["client_id"] == "client_ctl"

    status = await manager.get_status()
    assert status["process"]["client_id"] == "client_ctl"
    assert status["paths"][0]["path_id"] == "default"

    await server.close()
    await engine.shutdown()
    await cloud.close()


async def test_monitoring_command_returns_recent_records(tmp_path) -> None:
    config = make_config(tmp_path)
    store = EventStore(tmp_path / "events.db")
    cloud = CloudClient(config.cloud)
    engine = FreshEngine(config, store, cloud)
    await engine.start()
    store.add_event(
        "measurement_record",
        "client_ctl",
        {
            "update": {"id": "u1", "update_sequence": 0},
            "transmission": {"id": "t1"},
            "reception": {"event_id": "r1"},
        },
    )
    store.add_event("probe", "client_ctl", {"path_identifier": "default"})
    store.add_event("transmission_error", "client_ctl", {"error": "refused"})

    server = ControlServer(engine, host="127.0.0.1", port=0)
    await server.start()
    manager = FreshManager(config, tmp_path / "config.json")
    manager.host, manager.port, manager.control_ready = "127.0.0.1", server.bound_port, True

    payload = await manager.get_monitoring(limit=10)
    assert len(payload["updates"]) == 1
    assert payload["updates"][0]["payload"]["id"] == "u1"
    assert len(payload["transmissions"]) == 1
    assert len(payload["receptions"]) == 1
    assert len(payload["probes"]) == 1
    assert len(payload["transmission_errors"]) == 1
    assert "upload" in payload and "paths" in payload

    await server.close()
    await engine.shutdown()
    await cloud.close()


async def test_unknown_command_returns_error(tmp_path) -> None:
    config = make_config(tmp_path)
    store = EventStore(tmp_path / "events.db")
    cloud = CloudClient(config.cloud)
    engine = FreshEngine(config, store, cloud)
    await engine.start()
    server = ControlServer(engine, host="127.0.0.1", port=0)
    await server.start()
    manager = FreshManager(config, tmp_path / "config.json")
    manager.host, manager.port, manager.control_ready = "127.0.0.1", server.bound_port, True
    try:
        await manager.call("does_not_exist")
    except Exception as exc:
        assert "unknown command" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("expected an error for an unknown command")
    await server.close()
    await engine.shutdown()
    await cloud.close()


async def test_large_response_exceeding_default_stream_limit(tmp_path) -> None:
    """Event listings can be far larger than asyncio's 64 KiB default line limit."""

    config = make_config(tmp_path)
    store = EventStore(tmp_path / "events.db")
    cloud = CloudClient(config.cloud)
    engine = FreshEngine(config, store, cloud)
    await engine.start()
    for index in range(1200):
        store.add_event("probe", "client_ctl", {"index": index, "blob": "x" * 200})

    server = ControlServer(engine, host="127.0.0.1", port=0)
    await server.start()
    manager = FreshManager(config, tmp_path / "config.json")
    manager.host, manager.port, manager.control_ready = "127.0.0.1", server.bound_port, True

    events = await manager.get_events(limit=5000, event_type="probe")
    ours = [event for event in events if event["payload"].get("blob") == "x" * 200]
    assert len(ours) == 1200
    assert ours[0]["payload"]["index"] == 1199

    await server.close()
    await engine.shutdown()
    await cloud.close()
