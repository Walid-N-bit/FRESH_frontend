"""FRESH process configuration helpers.

The client configuration is shared with the local backend; this package
contains FRESH-specific resolution helpers and re-exports the shared models.
"""

from __future__ import annotations

from pathlib import Path

from shared.configuration import AppConfig, load_or_create_config
from shared.configuration.client_config import PROJECT_ROOT


def event_database_path(config: AppConfig) -> Path:
    return config.data_dir() / "fresh_events.db"


def project_root() -> Path:
    return PROJECT_ROOT


__all__ = ["AppConfig", "event_database_path", "load_or_create_config", "project_root"]
