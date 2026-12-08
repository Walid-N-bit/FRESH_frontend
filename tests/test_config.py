from __future__ import annotations

import json

import pytest
from pydantic import ValidationError

from shared.configuration import CredentialStore, load_or_create_config


def test_config_is_created_with_generated_client_identity(tmp_path) -> None:
    path = tmp_path / "config.json"
    config = load_or_create_config(path)
    assert config.client.id.startswith("client_")
    assert config.client.name
    assert path.exists()

    raw = json.loads(path.read_text())
    assert raw["client"]["id"] == config.client.id

    reloaded = load_or_create_config(path)
    assert reloaded.client.id == config.client.id


def test_defaults_and_probe_target(tmp_path) -> None:
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps(
            {
                "client": {"id": "client_x", "name": "x"},
                "cloud": {"base_url": "https://cloud.example.test"},
                "paths": {"target_host": "203.0.113.9", "target_port": 8443},
                "experiment_defaults": {
                    "payload_size_bytes": 2048,
                    "generation_interval_ms": 250,
                    "deadline_ms": 1500,
                },
            }
        )
    )
    config = load_or_create_config(path)
    assert config.probe_target() == ("203.0.113.9", 8443)
    assert config.experiment_defaults.payload_size_bytes == 2048
    assert config.cloud.host == "cloud.example.test"
    assert config.cloud.port == 443
    # The UI defaults to 8080 so it does not collide with a server on 8000.
    assert config.backend.port == 8080


def test_invalid_cloud_url_is_rejected(tmp_path) -> None:
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps({"client": {"id": "c", "name": "c"}, "cloud": {"base_url": "not-a-url"}})
    )
    with pytest.raises(ValidationError):
        load_or_create_config(path)


def test_credentials_are_persisted_with_owner_only_permissions(tmp_path) -> None:
    store = CredentialStore(tmp_path / "credentials.json")
    assert store.user_token is None

    store.set_user("user-token", "alice")
    store.set_client("exp-1", "client-1", "client-token", "laptop", "2026-01-01T00:00:00Z")
    reloaded = CredentialStore(tmp_path / "credentials.json")
    assert reloaded.user_token == "user-token"
    assert reloaded.username == "alice"
    client = reloaded.get_client("exp-1")
    assert client is not None
    assert client.client_token == "client-token"
    assert client.client_id == "client-1"
    assert reloaded.client_ids() == ["exp-1"]
    assert oct((tmp_path / "credentials.json").stat().st_mode)[-3:] == "600"

    reloaded.remove_client("exp-1")
    assert CredentialStore(tmp_path / "credentials.json").get_client("exp-1") is None
