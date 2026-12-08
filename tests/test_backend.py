from __future__ import annotations

import json

from fastapi.testclient import TestClient

from local_backend.main import create_app


def make_config(tmp_path, cloud_url: str) -> dict:
    return {
        "client": {"id": "client_test", "name": "test-client"},
        "cloud": {"base_url": cloud_url, "request_timeout_ms": 3000},
        "backend": {"host": "127.0.0.1", "port": 8001, "open_browser": False},
        "fresh": {"auto_start": False, "control_port": 8911},
        "paths": {"auto_discover": False},
        "storage": {"data_dir": str(tmp_path / "data")},
    }


def test_backend_serves_frontend_and_reports_status(tmp_path, cloud_server) -> None:
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(make_config(tmp_path, cloud_server)))
    app = create_app(config_path)
    with TestClient(app) as client:
        index = client.get("/")
        assert index.status_code == 200
        assert "FRESH" in index.text

        health = client.get("/api/health")
        assert health.status_code == 200
        assert health.json()["status"] == "ok"

        info = client.get("/api/client")
        assert info.status_code == 200
        assert info.json()["client"]["id"] == "client_test"
        assert "token" not in json.dumps(info.json()).lower()

        status = client.get("/api/status")
        assert status.status_code == 200
        body = status.json()
        assert body["client"]["id"] == "client_test"
        assert body["experiment"] is None
        assert body["cloud"]["connected"] is True

        anonymous = client.get("/api/auth/me")
        assert anonymous.status_code == 401


def test_auth_and_experiment_lifecycle(tmp_path, cloud_server) -> None:
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(make_config(tmp_path, cloud_server)))
    app = create_app(config_path)
    with TestClient(app) as client:
        # Experiments require a signed-in cloud user.
        unauthorized = client.post(
            "/api/experiments", json={"name": "blocked"}
        )
        assert unauthorized.status_code == 401

        registered = client.post(
            "/api/auth/register",
            json={"username": "alice", "password": "correct-horse"},
        )
        assert registered.status_code == 200, registered.text
        assert registered.json()["user"]["username"] == "alice"

        me = client.get("/api/auth/me")
        assert me.status_code == 200
        assert me.json()["username"] == "alice"

        created = client.post(
            "/api/experiments",
            json={
                "name": "integration test",
                "payload_size_bytes": 512,
                "generation_interval_ms": 100,
                "deadline_ms": 800,
                "duration_s": 5,
                "heuristic": {
                    "history_size": 20,
                    "ewma_alpha": 0.4,
                    "drop_threshold": 0.2,
                    "marginal_gain_threshold": 0.03,
                },
            },
        )
        assert created.status_code == 201, created.text
        record = created.json()
        assert record["status"] == "configured"
        assert record["config"]["heuristic"]["history_size"] == 20
        experiment_id = record["experiment_id"]

        listing = client.get("/api/experiments")
        assert listing.status_code == 200
        assert len(listing.json()["experiments"]) == 1

        detail = client.get(f"/api/experiments/{experiment_id}")
        assert detail.status_code == 200
        assert detail.json()["experiment_id"] == experiment_id

        # The server holds the configuration snapshot too.
        cloud_experiment = client.app.state.cloud_client
        events = client.get(f"/api/experiments/{experiment_id}/results")
        assert events.status_code == 200
        assert events.json()["source"] == "cloud"
        assert events.json()["event_count"] == 0

        # FRESH is not running in this test, so starting must fail clearly.
        start = client.post(f"/api/experiments/{experiment_id}/start")
        assert start.status_code == 503
        detail = client.get(f"/api/experiments/{experiment_id}")
        assert detail.json()["status"] == "failed"

        deleted = client.delete(f"/api/experiments/{experiment_id}")
        assert deleted.status_code == 200
        assert client.get(f"/api/experiments/{experiment_id}").status_code == 404

        client.post("/api/auth/logout")
        assert client.get("/api/auth/me").status_code == 401
        blocked = client.post("/api/experiments", json={"name": "blocked again"})
        assert blocked.status_code == 401
        del cloud_experiment
