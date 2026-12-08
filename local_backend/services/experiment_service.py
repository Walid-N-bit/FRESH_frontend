"""Orchestration of one experiment across the cloud server and FRESH.

The cloud server owns the experiment identity and lifecycle
(``/experiments/{id}/start|stop``).  This service:

1. creates the experiment on the server (with the local configuration
   snapshot) and mirrors it locally,
2. registers the client for that experiment (yielding the data-plane token),
3. registers the local communication paths on the server,
4. starts the server-side experiment, then starts FRESH with the server IDs,
5. stops FRESH and the server-side experiment together.
"""

from __future__ import annotations

import logging
import platform
from typing import Any

from shared.cloud import CloudClient, CloudError
from shared.configuration import AppConfig, CredentialStore
from shared.schemas import (
    ClientCreateExperiment,
    EventType,
    ExperimentConfig,
    ExperimentRecord,
    ExperimentStatus,
    FreshExperimentSpec,
    PathCreate,
    PathUpdate,
)
from shared.utils import utc_now_iso

from .experiment_store import ExperimentStore
from .fresh_manager import FreshCommandError, FreshManager, FreshUnavailable

logger = logging.getLogger(__name__)

CLIENT_VERSION = "1.0.0"


class AuthRequired(RuntimeError):
    """The cloud user token is missing or no longer valid."""


class ExperimentConflict(RuntimeError):
    """The experiment cannot be started in its current state."""


class CloudSyncError(RuntimeError):
    """A cloud call needed to progress failed."""


def _os_info() -> tuple[str, str]:
    return platform.system() or "unknown", platform.release() or "unknown"


class ExperimentService:
    def __init__(
        self,
        config: AppConfig,
        store: ExperimentStore,
        fresh: FreshManager,
        cloud: CloudClient,
        credentials: CredentialStore,
    ) -> None:
        self.config = config
        self.store = store
        self.fresh = fresh
        self.cloud = cloud
        self.credentials = credentials

    # ------------------------------------------------------------------ helpers

    def _require_user(self) -> str:
        token = self.credentials.user_token
        if not token:
            raise AuthRequired("Sign in to the cloud backend first")
        self.cloud.set_user_token(token)
        return token

    def _snapshot(self, record: ExperimentRecord | ExperimentConfig) -> dict[str, Any]:
        config = record.config if isinstance(record, ExperimentRecord) else record
        return config.model_dump(mode="json")

    def _client_name(self) -> str:
        return (self.config.client.name or platform.node() or "fresh-client")[:128]

    async def _ensure_client(self, experiment_id: str) -> str:
        credential = self.credentials.get_client(experiment_id)
        if credential is not None:
            self.cloud.set_client_token(credential.client_token)
            return credential.client_token

        os_name, os_version = _os_info()
        try:
            registered = await self.cloud.register_client(
                experiment_id,
                self._client_name(),
                os_name=os_name,
                os_version=os_version,
                client_version=CLIENT_VERSION,
            )
        except CloudError as exc:
            raise CloudSyncError(f"Client registration failed: {exc}") from exc
        credential = self.credentials.set_client(
            experiment_id,
            registered.client.id,
            registered.client_token,
            registered.client.client_name,
            registered.client.registered_at,
        )
        self.cloud.set_client_token(credential.client_token)
        return credential.client_token

    async def _ensure_paths(self, credential_client_id: str) -> dict[str, str]:
        """Register local paths on the server; returns path_identifier -> UUID."""

        try:
            existing = await self.cloud.list_client_paths(credential_client_id)
        except CloudError as exc:
            raise CloudSyncError(f"Could not list server paths: {exc}") from exc
        by_identifier = {path.path_identifier: path for path in existing}

        local = await self.fresh.get_paths()
        mapping: dict[str, str] = {}
        for path in local.get("paths", []):
            identifier = str(path["path_id"])[:64]
            server_path = by_identifier.get(identifier)
            if server_path is None:
                try:
                    server_path = await self.cloud.create_path(
                        PathCreate(
                            path_identifier=identifier,
                            interface_name=(path.get("interface") or None),
                            source_address=(path.get("source_ip") or None),
                        )
                    )
                except CloudError as exc:
                    raise CloudSyncError(
                        f"Could not register path {identifier}: {exc}"
                    ) from exc
                by_identifier[identifier] = server_path
            else:
                # Keep the server description in sync with the host.
                updates = {}
                if server_path.interface_name != path.get("interface"):
                    updates["interface_name"] = path.get("interface")
                if server_path.source_address != path.get("source_ip"):
                    updates["source_address"] = path.get("source_ip")
                if updates:
                    try:
                        server_path = await self.cloud.update_path(
                            server_path.id, PathUpdate(**updates)
                        )
                    except CloudError as exc:
                        logger.warning("Could not update path %s: %s", identifier, exc)
            mapping[identifier] = server_path.id
        return mapping

    # -------------------------------------------------------------------- CRUD

    async def create(self, body: ClientCreateExperiment) -> ExperimentRecord:
        self._require_user()
        try:
            server_experiment = await self.cloud.create_experiment(
                body.name,
                description=body.description,
                configuration=body.model_dump(mode="json"),
            )
        except CloudError as exc:
            if exc.status_code in {401, 403}:
                raise AuthRequired(f"Cloud rejected the session: {exc}") from exc
            raise CloudSyncError(f"Could not create the experiment: {exc}") from exc

        config = ExperimentConfig(experiment_id=server_experiment.id, **body.model_dump())
        record = ExperimentRecord(
            experiment_id=server_experiment.id,
            client_id=self.config.client.id,
            name=body.name,
            status=ExperimentStatus.CONFIGURED,
            config=config,
            created_at=server_experiment.created_at or utc_now_iso(),
        )
        self.store.create(record)

        # Store the full snapshot (including the server ID) on the server.
        try:
            from shared.schemas import ExperimentUpdate

            await self.cloud.update_experiment(
                server_experiment.id,
                ExperimentUpdate(configuration=self._snapshot(record)),
            )
        except CloudError as exc:
            logger.warning("Could not store the configuration snapshot remotely: %s", exc)
        return record

    def list(self, limit: int = 200) -> list[ExperimentRecord]:
        return self.store.list(limit)

    def get(self, experiment_id: str) -> ExperimentRecord | None:
        return self.store.get(experiment_id)

    # --------------------------------------------------------------- lifecycle

    async def start(self, experiment_id: str) -> dict[str, Any]:
        record = self.store.get(experiment_id)
        if record is None:
            raise KeyError(experiment_id)
        if record.status in {ExperimentStatus.RUNNING, ExperimentStatus.STOPPING}:
            raise ExperimentConflict("experiment is already running")
        self._require_user()
        if not self.fresh.control_ready:
            message = self.fresh.last_error or "FRESH process is not running"
            self.store.update_status(experiment_id, ExperimentStatus.FAILED, error=message)
            raise FreshUnavailable(message)

        try:
            await self.cloud.get_experiment(experiment_id)
        except CloudError as exc:
            if exc.status_code in {401, 403}:
                raise AuthRequired(f"Cloud rejected the session: {exc}") from exc
            raise CloudSyncError(f"Experiment is not available on the server: {exc}") from exc

        client_token = await self._ensure_client(experiment_id)
        credential = self.credentials.get_client(experiment_id)
        assert credential is not None
        path_ids = await self._ensure_paths(credential.client_id)

        server_started = False
        try:
            status = await self.cloud.get_experiment_status(experiment_id)
            if status.status != "running":
                await self.cloud.start_experiment(experiment_id)
                server_started = True

            spec = FreshExperimentSpec(
                experiment_id=experiment_id,
                experiment_name=record.name,
                client_id=credential.client_id,
                client_token=client_token,
                payload_size_bytes=record.config.payload_size_bytes,
                generation_interval_ms=record.config.generation_interval_ms,
                deadline_ms=record.config.deadline_ms,
                duration_s=record.config.duration_s,
                heuristic=record.config.heuristic,
                path_ids=path_ids,
                clock_offset_ms=self.config.time.clock_offset_ms,
                clock_uncertainty_ms=self.config.time.clock_offset_uncertainty_ms,
            )
            runtime = await self.fresh.start_experiment(spec.model_dump(mode="json"))
        except (CloudError, FreshUnavailable, FreshCommandError, ValueError) as exc:
            if server_started:
                try:
                    await self.cloud.abort_experiment(experiment_id)
                except CloudError:
                    logger.warning("Could not abort the server-side experiment")
            self.store.update_status(
                experiment_id, ExperimentStatus.FAILED, error=str(exc)
            )
            raise CloudSyncError(str(exc)) from exc

        self.store.update_status(
            experiment_id,
            ExperimentStatus.RUNNING,
            started_at=runtime.get("started_at") or utc_now_iso(),
            reset_stopped=True,
        )
        return {"experiment": self.store.get(experiment_id), "runtime": runtime}

    async def stop(self, experiment_id: str) -> dict[str, Any]:
        record = self.store.get(experiment_id)
        if record is None:
            raise KeyError(experiment_id)

        runtime: dict[str, Any] = {}
        try:
            runtime = await self.fresh.stop_experiment(reason="user requested")
        except (FreshUnavailable, FreshCommandError) as exc:
            logger.warning("FRESH stop failed: %s", exc)

        if self.credentials.user_token:
            self.cloud.set_user_token(self.credentials.user_token)
            credential = self.credentials.get_client(experiment_id)
            if credential is not None:
                self.cloud.set_client_token(credential.client_token)
            try:
                await self.cloud.stop_experiment(experiment_id)
            except CloudError as exc:
                logger.warning("Cloud stop failed: %s", exc)

        state = str(runtime.get("state") or "stopped")
        mapped = {
            "stopped": ExperimentStatus.STOPPED,
            "completed": ExperimentStatus.COMPLETED,
            "failed": ExperimentStatus.FAILED,
        }.get(state, ExperimentStatus.STOPPED)
        self.store.update_status(
            experiment_id,
            mapped,
            stopped_at=runtime.get("stopped_at") or utc_now_iso(),
            error=runtime.get("error"),
        )
        return {"experiment": self.store.get(experiment_id), "runtime": runtime}

    async def note_failure(self, experiment_id: str, message: str) -> None:
        self.store.update_status(
            experiment_id,
            ExperimentStatus.FAILED,
            stopped_at=utc_now_iso(),
            error=message,
        )
