"""Persistent credentials for the cloud backend.

The user bearer token (experiment management) and the per-experiment client
tokens (data plane) are secrets, so they are stored outside ``config.json`` in
the client data directory with owner-only permissions.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from shared.utils import utc_now_iso


class ClientCredential(BaseModel):
    model_config = ConfigDict(extra="ignore")

    experiment_id: str
    client_id: str
    client_token: str
    client_name: str
    registered_at: str


class Credentials(BaseModel):
    model_config = ConfigDict(extra="ignore")

    user_token: str | None = None
    username: str | None = None
    clients: dict[str, ClientCredential] = Field(default_factory=dict)


class CredentialStore:
    """JSON-backed credential store with owner-only file permissions."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._data = Credentials()
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8") or "{}")
            self._data = Credentials.model_validate(raw)
        except (json.JSONDecodeError, ValueError, OSError):
            self._data = Credentials()

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(self._data.model_dump_json(indent=2), encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:  # pragma: no cover - platform dependent
            pass
        tmp.replace(self.path)

    @property
    def user_token(self) -> str | None:
        return self._data.user_token

    @property
    def username(self) -> str | None:
        return self._data.username

    def set_user(self, token: str | None, username: str | None) -> None:
        self._data.user_token = token
        self._data.username = username
        self._save()

    def clear_user(self) -> None:
        self._data.user_token = None
        self._data.username = None
        self._save()

    def get_client(self, experiment_id: str) -> ClientCredential | None:
        return self._data.clients.get(experiment_id)

    def set_client(
        self,
        experiment_id: str,
        client_id: str,
        client_token: str,
        client_name: str,
        registered_at: str | None = None,
    ) -> ClientCredential:
        credential = ClientCredential(
            experiment_id=experiment_id,
            client_id=client_id,
            client_token=client_token,
            client_name=client_name,
            registered_at=registered_at or utc_now_iso(),
        )
        self._data.clients[experiment_id] = credential
        self._save()
        return credential

    def remove_client(self, experiment_id: str) -> None:
        if experiment_id in self._data.clients:
            del self._data.clients[experiment_id]
            self._save()

    def client_ids(self) -> list[str]:
        return sorted(self._data.clients)
