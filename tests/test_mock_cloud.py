from __future__ import annotations

import hashlib

import httpx
import pytest

from tools.mock_cloud import create_app


@pytest.fixture()
def cloud_app(tmp_path):
    return create_app(tmp_path / "cloud.db")


@pytest.fixture()
async def cloud_client(cloud_app):
    transport = httpx.ASGITransport(app=cloud_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://cloud.test") as client:
        yield client


async def register_and_login(client: httpx.AsyncClient, username="alice") -> dict[str, str]:
    response = await client.post(
        "/users/register", json={"username": username, "password": "correct-horse"}
    )
    assert response.status_code == 201, response.text
    login = await client.post(
        "/users/login", data={"username": username, "password": "correct-horse"}
    )
    assert login.status_code == 200
    return {"Authorization": f"Bearer {login.json()['access_token']}"}


async def create_experiment(client: httpx.AsyncClient, headers: dict[str, str]) -> dict:
    response = await client.post(
        "/experiments",
        json={"name": "e2e", "configuration": {"payload_size_bytes": 64}},
        headers=headers,
    )
    assert response.status_code == 201, response.text
    return response.json()


async def register_client(
    client: httpx.AsyncClient, experiment_id: str, name="laptop"
) -> dict:
    response = await client.post(
        "/clients/register",
        json={"experiment_id": experiment_id, "client_name": name, "os_name": "Linux"},
    )
    assert response.status_code == 201, response.text
    return response.json()


async def create_path(client: httpx.AsyncClient, client_token: str) -> dict:
    response = await client.post(
        "/paths",
        json={"path_identifier": "wifi", "interface_name": "wlan0", "source_address": "10.0.0.2"},
        headers={"Authorization": f"Bearer {client_token}"},
    )
    assert response.status_code == 201, response.text
    return response.json()


async def test_health_and_root(cloud_client: httpx.AsyncClient) -> None:
    health = await cloud_client.get("/health")
    assert health.status_code == 200
    assert health.json()["status"] == "ok"
    root = await cloud_client.get("/")
    assert root.json()["service"] == "fresh-mock-cloud"


async def test_user_registration_login_and_me(cloud_client: httpx.AsyncClient) -> None:
    headers = await register_and_login(cloud_client)
    me = await cloud_client.get("/users/me", headers=headers)
    assert me.status_code == 200
    assert me.json()["username"] == "alice"

    bad = await cloud_client.post(
        "/users/login", data={"username": "alice", "password": "wrong-password"}
    )
    assert bad.status_code == 401
    anonymous = await cloud_client.get("/users/me")
    assert anonymous.status_code == 401


async def test_experiment_lifecycle(cloud_client: httpx.AsyncClient) -> None:
    headers = await register_and_login(cloud_client)
    experiment = await create_experiment(cloud_client, headers)
    assert experiment["status"] == "created"

    started = await cloud_client.post(
        f"/experiments/{experiment['id']}/start", headers=headers
    )
    assert started.status_code == 200
    assert started.json()["status"] == "running"

    status = await cloud_client.get(
        f"/experiments/{experiment['id']}/status", headers=headers
    )
    assert status.json()["status"] == "running"

    stopped = await cloud_client.post(
        f"/experiments/{experiment['id']}/stop", headers=headers
    )
    assert stopped.json()["status"] == "stopped"


async def test_data_reception_and_measurement_ingestion(
    cloud_client: httpx.AsyncClient,
) -> None:
    headers = await register_and_login(cloud_client)
    experiment = await create_experiment(cloud_client, headers)
    registered = await register_client(cloud_client, experiment["id"])
    client_headers = {"Authorization": f"Bearer {registered['client_token']}"}
    path = await create_path(cloud_client, registered["client_token"])

    payload = b"hello-fresh"
    update_id, transmission_id = (
        "ac56bfee-93c8-44da-ac5d-be99f116f44c",
        "e182854c-e090-4408-9bf0-2bbe27e0589a",
    )
    digest = hashlib.sha256(payload).hexdigest()
    response = await cloud_client.post(
        "/data",
        params={
            "update_id": update_id,
            "transmission_id": transmission_id,
            "path_identifier": "wifi",
            "checksum_sha256": digest,
        },
        content=payload,
        headers=client_headers,
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "received"
    assert body["received_payload_size"] == len(payload)
    assert body["integrity_valid"] is True
    assert body["path_identifier"] == "wifi"

    bad = await cloud_client.post(
        "/data",
        params={
            "update_id": update_id,
            "transmission_id": transmission_id,
            "path_identifier": "wifi",
            "checksum_sha256": "deadbeef",
        },
        content=payload,
        headers=client_headers,
    )
    assert bad.status_code == 422

    record = {
        "update": {
            "id": update_id,
            "update_sequence": 0,
            "generation_time": "2026-01-01T00:00:00.000Z",
            "payload_size": len(payload),
            "deadline_ms": 1000,
        },
        "transmission": {
            "id": transmission_id,
            "event_id": "0b522b84-717c-4e45-b800-040139571c2b",
            "update_id": update_id,
            "path_id": path["id"],
            "path_identifier": "wifi",
            "transmission_time": "2026-01-01T00:00:00.100Z",
            "payload_size": len(payload),
            "status": "sent",
        },
        "reception": {
            "event_id": "6db22a41-b882-4d31-92b6-e1cd899927a9",
            "update_id": update_id,
            "transmission_id": transmission_id,
            "path_id": path["id"],
            "path_identifier": "wifi",
            "reception_time": "2026-01-01T00:00:00.200Z",
            "payload_size": len(payload),
            "integrity_valid": True,
        },
    }
    ack = await cloud_client.post(
        "/measurements/batch", json=[record], headers=client_headers
    )
    assert ack.status_code == 201, ack.text
    assert ack.json()["updates_created"] == 1
    assert ack.json()["transmissions_created"] == 1
    again = await cloud_client.post(
        "/measurements/batch", json=[record], headers=client_headers
    )
    assert again.json()["records_received"] == 1
    assert again.json()["duplicates_skipped"] >= 1

    probe = {
        "path_id": path["id"],
        "path_identifier": "wifi",
        "event_id": "d54b1b3c-1111-4f2e-8f0e-111111111111",
        "probe_sequence": 0,
        "success": True,
        "rtt_ms": 12.5,
    }
    probe_ack = await cloud_client.post(
        "/measurements/probes/batch", json=[probe], headers=client_headers
    )
    assert probe_ack.status_code == 201
    assert probe_ack.json()["created"] == 1
    duplicate_probe = await cloud_client.post(
        "/measurements/probes/batch", json=[probe], headers=client_headers
    )
    assert duplicate_probe.json()["duplicates_skipped"] == 1


async def test_events_results_and_export(cloud_client: httpx.AsyncClient) -> None:
    headers = await register_and_login(cloud_client)
    experiment = await create_experiment(cloud_client, headers)
    registered = await register_client(cloud_client, experiment["id"])
    client_headers = {"Authorization": f"Bearer {registered['client_token']}"}
    path = await create_path(cloud_client, registered["client_token"])

    update_id = "ac56bfee-93c8-44da-ac5d-be99f116f44c"
    record = {
        "update": {
            "id": update_id,
            "update_sequence": 0,
            "generation_time": "2026-01-01T00:00:00.000Z",
            "payload_size": 10,
            "deadline_ms": 1000,
        },
        "transmission": {
            "event_id": "0b522b84-717c-4e45-b800-040139571c2b",
            "update_id": update_id,
            "path_id": path["id"],
            "path_identifier": "wifi",
            "transmission_time": "2026-01-01T00:00:00.100Z",
            "payload_size": 10,
        },
    }
    await cloud_client.post("/measurements/batch", json=[record], headers=client_headers)

    events = await cloud_client.get(
        f"/experiments/{experiment['id']}/events", headers=headers
    )
    assert events.status_code == 200
    body = events.json()
    assert len(body["updates"]) == 1
    assert len(body["transmissions"]) == 1

    results = await cloud_client.get(
        f"/experiments/{experiment['id']}/results", headers=headers
    )
    assert results.json()["counts"]["updates"] == 1
    assert results.json()["totals"]["transmitted_payload_bytes"] == 10

    export = await cloud_client.get(
        f"/experiments/{experiment['id']}/export", headers=headers
    )
    assert export.status_code == 200
    assert export.json()["experiment"]["id"] == experiment["id"]
