from __future__ import annotations

from shared.configuration import AppConfig
from fresh.networking import PathManager


def app_config(**paths_overrides) -> AppConfig:
    return AppConfig.model_validate(
        {
            "client": {"id": "client_test", "name": "test"},
            "cloud": {"base_url": "http://10.0.0.5:9000"},
            "paths": {
                "auto_discover": False,
                **paths_overrides,
            },
        }
    )


def test_manual_paths_are_used_and_target_resolved() -> None:
    config = app_config(
        manual=[
            {"path_id": "wifi", "name": "Wi-Fi", "source_ip": "192.168.1.10"},
            {
                "path_id": "lte",
                "source_ip": "10.20.0.2",
                "target_host": "203.0.113.7",
                "target_port": 443,
            },
        ]
    )
    paths = PathManager(config).discover()
    assert {path.path_id for path in paths} == {"wifi", "lte"}
    wifi = next(path for path in paths if path.path_id == "wifi")
    lte = next(path for path in paths if path.path_id == "lte")
    assert wifi.target_host == "10.0.0.5"
    assert wifi.target_port == 9000
    assert lte.target_host == "203.0.113.7"
    assert lte.target_port == 443


def test_fallback_path_when_nothing_configured() -> None:
    paths = PathManager(app_config()).discover()
    assert len(paths) == 1
    assert paths[0].path_id == "default"
    assert paths[0].source_ip is None
    assert paths[0].target_host == "10.0.0.5"


def test_manual_path_state_is_preserved_between_discoveries() -> None:
    config = app_config(manual=[{"path_id": "wifi", "source_ip": "192.168.1.10"}])
    manager = PathManager(config)
    manager.discover()
    manager.get("wifi").available = False
    manager.get("wifi").last_error = "timeout"
    manager.discover()
    assert manager.get("wifi").available is False
    assert manager.get("wifi").last_error == "timeout"


def test_disabled_manual_path_is_ignored() -> None:
    paths = PathManager(
        app_config(manual=[{"path_id": "wifi", "enabled": False}])
    ).discover()
    assert [path.path_id for path in paths] == ["default"]
