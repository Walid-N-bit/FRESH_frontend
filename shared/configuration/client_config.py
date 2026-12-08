"""Client configuration models and loading logic."""

from __future__ import annotations

import json
import os
import socket
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, field_validator

from shared.utils.ids import new_id


PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config.json"
EXAMPLE_CONFIG_PATH = PROJECT_ROOT / "config.example.json"


class ClientIdentity(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: str = ""
    name: str = ""

    @field_validator("id", "name")
    @classmethod
    def _strip(cls, value: str) -> str:
        return value.strip()


class CloudConfig(BaseModel):
    """Cloud server connection settings.

    Endpoint paths are fixed by the server's API and live in the cloud client.
    """

    model_config = ConfigDict(extra="ignore")

    base_url: str = "http://127.0.0.1:8000"
    request_timeout_ms: int = Field(default=5000, ge=100, le=120_000)
    upload_batch_size: int = Field(default=200, ge=1, le=5000)
    upload_interval_ms: int = Field(default=2000, ge=100, le=120_000)
    verify_tls: bool = True

    @field_validator("base_url")
    @classmethod
    def _validate_base_url(cls, value: str) -> str:
        value = value.strip().rstrip("/")
        parsed = urlparse(value)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("cloud.base_url must be an absolute http(s) URL")
        return value

    def url(self, path: str) -> str:
        return f"{self.base_url}{path}"

    @property
    def host(self) -> str:
        return urlparse(self.base_url).hostname or "127.0.0.1"

    @property
    def port(self) -> int:
        parsed = urlparse(self.base_url)
        if parsed.port:
            return parsed.port
        return 443 if parsed.scheme == "https" else 80


class BackendConfig(BaseModel):
    """Local UI server settings.

    The default port is 8080 because the cloud server commonly occupies 8000.
    """

    model_config = ConfigDict(extra="ignore")

    host: str = "127.0.0.1"
    port: int = Field(default=8080, ge=1, le=65535)
    open_browser: bool = True


class FreshProcessConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    control_host: str = "127.0.0.1"
    control_port: int = Field(default=8100, ge=0, le=65535)
    auto_start: bool = True
    startup_timeout_s: float = Field(default=15.0, gt=0.0, le=120.0)
    shutdown_timeout_s: float = Field(default=5.0, gt=0.0, le=60.0)


class ManualPathConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    path_id: str
    name: str = ""
    interface: str | None = None
    source_ip: str | None = None
    target_host: str | None = None
    target_port: int | None = Field(default=None, ge=1, le=65535)
    technology: str | None = None
    enabled: bool = True

    @field_validator("path_id")
    @classmethod
    def _path_id(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("manual path requires a non-empty path_id")
        if len(value) > 64:
            raise ValueError("path_id must be at most 64 characters (server limit)")
        return value


class PathsConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    auto_discover: bool = True
    include_interfaces: list[str] = Field(default_factory=list)
    exclude_interfaces: list[str] = Field(default_factory=list)
    target_host: str | None = None
    target_port: int | None = Field(default=None, ge=1, le=65535)
    probe_interval_ms: int = Field(default=1000, ge=50, le=3_600_000)
    probe_timeout_ms: int = Field(default=1000, ge=10, le=60_000)
    manual: list[ManualPathConfig] = Field(default_factory=list)


class StorageConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    data_dir: str = "data"


class TimeConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    clock_offset_ms: float = 0.0
    clock_offset_uncertainty_ms: float | None = None


class ExperimentDefaults(BaseModel):
    model_config = ConfigDict(extra="ignore")

    payload_size_bytes: int = Field(default=1024, ge=1)
    generation_interval_ms: int = Field(default=500, ge=1)
    deadline_ms: int = Field(default=2000, ge=1)
    duration_s: float | None = Field(default=None, gt=0.0)


class AppConfig(BaseModel):
    """Top-level configuration shared by the backend and FRESH process."""

    model_config = ConfigDict(extra="ignore")

    client: ClientIdentity = Field(default_factory=ClientIdentity)
    cloud: CloudConfig = Field(default_factory=CloudConfig)
    backend: BackendConfig = Field(default_factory=BackendConfig)
    fresh: FreshProcessConfig = Field(default_factory=FreshProcessConfig)
    paths: PathsConfig = Field(default_factory=PathsConfig)
    storage: StorageConfig = Field(default_factory=StorageConfig)
    time: TimeConfig = Field(default_factory=TimeConfig)
    experiment_defaults: ExperimentDefaults = Field(default_factory=ExperimentDefaults)

    def data_dir(self) -> Path:
        configured = Path(self.storage.data_dir)
        return configured if configured.is_absolute() else PROJECT_ROOT / configured

    def credentials_path(self) -> Path:
        return self.data_dir() / "credentials.json"

    def probe_target(self) -> tuple[str, int]:
        """Resolve the host/port probed by default for every path."""

        host = self.paths.target_host or self.cloud.host
        port = self.paths.target_port or self.cloud.port
        return host, port


def load_or_create_config(path: str | Path | None = None) -> AppConfig:
    """Load the client configuration, creating it from the example if needed.

    A missing or empty client ID is generated once and written back to the
    configuration file so that the identity survives restarts.
    """

    config_path = Path(path) if path else Path(os.environ.get("FRESH_CONFIG", DEFAULT_CONFIG_PATH))
    config_path = config_path.expanduser().resolve()

    if not config_path.exists():
        config_path.parent.mkdir(parents=True, exist_ok=True)
        if EXAMPLE_CONFIG_PATH.exists():
            config_path.write_text(EXAMPLE_CONFIG_PATH.read_text(encoding="utf-8"), encoding="utf-8")
        else:
            config_path.write_text("{}\n", encoding="utf-8")

    try:
        raw: dict[str, Any] = json.loads(config_path.read_text(encoding="utf-8") or "{}")
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON in {config_path}: {exc}") from exc

    config = AppConfig.model_validate(raw)

    dirty = False
    if not config.client.id:
        config.client.id = new_id("client")
        dirty = True
    if not config.client.name:
        config.client.name = socket.gethostname() or "FRESH client"
        dirty = True

    if dirty:
        raw.setdefault("client", {})
        raw["client"]["id"] = config.client.id
        raw["client"]["name"] = config.client.name
        config_path.write_text(json.dumps(raw, indent=2) + "\n", encoding="utf-8")

    config.data_dir().mkdir(parents=True, exist_ok=True)
    return config
