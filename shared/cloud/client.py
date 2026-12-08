"""HTTP client for the FRESH cloud backend.

The endpoints and payloads follow ``server_api.json``:

* user authentication (``/users/register``, ``/users/login``) for experiment
  management,
* client registration (``/clients/register``) which yields a per-experiment
  client token used for data and measurement ingestion,
* path registration under the client token,
* application-data reception (``POST /data``) with query parameters,
* typed measurement ingestion (``/measurements/batch``, probes batch),
* experiment results, events, and export for the analysis UI.

The client keeps two bearer tokens: a *user* token for experiment management
and a *client* token for the data plane.  Both are supplied by the caller.
"""

from __future__ import annotations

from typing import Any, TypeVar

import httpx
from pydantic import BaseModel

from shared.configuration import CloudConfig
from shared.schemas import (
    BatchIngestionResult,
    ClientRead,
    ClientRegister,
    ClientRegistered,
    DataReceptionResponse,
    ExperimentCreate,
    ExperimentEvents,
    ExperimentExport,
    ExperimentRead,
    ExperimentResults,
    ExperimentStatusRead,
    ExperimentUpdate,
    MeasurementRecord,
    PathCreate,
    PathRead,
    PathUpdate,
    ProbeBatchResult,
    ProbeObservationCreate,
    Token,
    UserCreate,
    UserRead,
)

ModelT = TypeVar("ModelT", bound=BaseModel)


class CloudError(RuntimeError):
    """A failed cloud request.

    ``status_code`` is the HTTP status when a response was received, or
    ``None`` for connection-level failures.  ``detail`` carries the parsed
    error body when available.
    """

    def __init__(self, message: str, status_code: int | None = None, detail: Any = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.detail = detail


def _format_detail(payload: Any) -> str:
    if isinstance(payload, dict) and "detail" in payload:
        detail = payload["detail"]
        if isinstance(detail, list):
            parts = []
            for item in detail:
                if isinstance(item, dict):
                    loc = ".".join(str(part) for part in item.get("loc", []))
                    parts.append(f"{loc}: {item.get('msg', item)}")
                else:
                    parts.append(str(item))
            return "; ".join(parts)
        return str(detail)
    if payload is None:
        return ""
    return str(payload)[:500]


class CloudClient:
    """Async client for the FRESH cloud API."""

    def __init__(
        self,
        config: CloudConfig,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.config = config
        self.user_token: str | None = None
        self.client_token: str | None = None
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(
            timeout=config.request_timeout_ms / 1000.0,
            follow_redirects=True,
        )

    # ------------------------------------------------------------------ tokens

    def set_user_token(self, token: str | None) -> None:
        self.user_token = token

    def set_client_token(self, token: str | None) -> None:
        self.client_token = token

    def _headers(
        self,
        token: str | None = None,
        *,
        json_body: bool = False,
        binary: bool = False,
    ) -> dict[str, str]:
        headers: dict[str, str] = {"Accept": "application/json"}
        if json_body:
            headers["Content-Type"] = "application/json"
        elif binary:
            headers["Content-Type"] = "application/octet-stream"
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    # ----------------------------------------------------------------- request

    async def request(
        self,
        method: str,
        path: str,
        *,
        token: str | None = None,
        json: Any = None,
        params: dict[str, Any] | None = None,
        content: bytes | None = None,
        form: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> Any:
        url = f"{self.config.base_url}{path}"
        clean_params = (
            {key: value for key, value in params.items() if value is not None}
            if params
            else None
        )
        headers = self._headers(
            token,
            json_body=json is not None or form is not None,
            binary=content is not None,
        )
        if form is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        try:
            response = await self._client.request(
                method,
                url,
                headers=headers,
                json=json,
                params=clean_params,
                content=content,
                data=form,
                timeout=timeout if timeout is not None else self.config.request_timeout_ms / 1000.0,
            )
        except httpx.HTTPError as exc:
            raise CloudError(f"{method} {path} failed: {type(exc).__name__}: {exc}") from exc

        if response.status_code >= 400:
            try:
                payload = response.json()
            except ValueError:
                payload = response.text
            detail = _format_detail(payload) or response.reason_phrase
            raise CloudError(
                f"{method} {path} -> HTTP {response.status_code}: {detail}",
                status_code=response.status_code,
                detail=payload,
            )
        if response.status_code == 204 or not response.content:
            return None
        try:
            return response.json()
        except ValueError:
            return response.text

    async def request_model(
        self,
        model: type[ModelT],
        method: str,
        path: str,
        **kwargs: Any,
    ) -> ModelT:
        payload = await self.request(method, path, **kwargs)
        return model.model_validate(payload)

    # -------------------------------------------------------------------- meta

    async def health(self) -> dict[str, Any]:
        payload = await self.request("GET", "/health")
        return payload if isinstance(payload, dict) else {"status": "ok"}

    async def root(self) -> dict[str, Any]:
        payload = await self.request("GET", "/")
        return payload if isinstance(payload, dict) else {}

    # -------------------------------------------------------------------- users

    async def register_user(self, username: str, password: str) -> UserRead:
        user = UserCreate(username=username, password=password)
        return await self.request_model(
            UserRead, "POST", "/users/register", json=user.model_dump(exclude_none=True)
        )

    async def login(self, username: str, password: str) -> Token:
        token = await self.request_model(
            Token,
            "POST",
            "/users/login",
            form={"username": username, "password": password, "grant_type": "password"},
        )
        self.user_token = token.access_token
        return token

    async def get_current_user(self) -> UserRead:
        return await self.request_model(
            UserRead, "GET", "/users/me", token=self.user_token
        )

    async def delete_current_user(self) -> None:
        await self.request("DELETE", "/users/me", token=self.user_token)

    # ------------------------------------------------------------------ clients

    async def register_client(
        self,
        experiment_id: str,
        client_name: str,
        *,
        os_name: str | None = None,
        os_version: str | None = None,
        client_version: str | None = None,
    ) -> ClientRegistered:
        body = ClientRegister(
            experiment_id=experiment_id,
            client_name=client_name,
            os_name=os_name,
            os_version=os_version,
            client_version=client_version,
        )
        registered = await self.request_model(
            ClientRegistered,
            "POST",
            "/clients/register",
            json=body.model_dump(exclude_none=True),
        )
        self.client_token = registered.client_token
        return registered

    async def list_clients(self, experiment_id: str) -> list[ClientRead]:
        payload = await self.request(
            "GET",
            "/clients",
            token=self.user_token,
            params={"experiment_id": experiment_id},
        )
        return [ClientRead.model_validate(item) for item in payload or []]

    async def get_client(self, client_id: str) -> ClientRead:
        return await self.request_model(
            ClientRead, "GET", f"/clients/{client_id}", token=self.user_token
        )

    # -------------------------------------------------------------------- paths

    async def create_path(self, path: PathCreate) -> PathRead:
        return await self.request_model(
            PathRead,
            "POST",
            "/paths",
            token=self.client_token,
            json=path.model_dump(exclude_none=True),
        )

    async def update_path(self, path_id: str, path: PathUpdate) -> PathRead:
        return await self.request_model(
            PathRead,
            "PATCH",
            f"/paths/{path_id}",
            token=self.client_token,
            json=path.model_dump(exclude_none=True),
        )

    async def delete_path(self, path_id: str) -> None:
        await self.request("DELETE", f"/paths/{path_id}", token=self.client_token)

    async def list_client_paths(self, client_id: str) -> list[PathRead]:
        payload = await self.request(
            "GET", f"/clients/{client_id}/paths", token=self.user_token
        )
        return [PathRead.model_validate(item) for item in payload or []]

    # -------------------------------------------------------------- experiments

    async def create_experiment(
        self,
        name: str,
        *,
        description: str | None = None,
        configuration: dict[str, Any] | None = None,
        algorithm_version: str | None = "fresh-heuristic-v1",
    ) -> ExperimentRead:
        body = ExperimentCreate(
            name=name,
            description=description,
            configuration=configuration or {},
            algorithm_version=algorithm_version,
        )
        return await self.request_model(
            ExperimentRead,
            "POST",
            "/experiments",
            token=self.user_token,
            json=body.model_dump(exclude_none=True),
        )

    async def list_experiments(self) -> list[ExperimentRead]:
        payload = await self.request("GET", "/experiments", token=self.user_token)
        return [ExperimentRead.model_validate(item) for item in payload or []]

    async def get_experiment(self, experiment_id: str) -> ExperimentRead:
        return await self.request_model(
            ExperimentRead,
            "GET",
            f"/experiments/{experiment_id}",
            token=self.user_token,
        )

    async def update_experiment(
        self, experiment_id: str, update: ExperimentUpdate
    ) -> ExperimentRead:
        return await self.request_model(
            ExperimentRead,
            "PATCH",
            f"/experiments/{experiment_id}",
            token=self.user_token,
            json=update.model_dump(exclude_none=True),
        )

    async def start_experiment(self, experiment_id: str) -> ExperimentRead:
        return await self.request_model(
            ExperimentRead,
            "POST",
            f"/experiments/{experiment_id}/start",
            token=self.user_token,
        )

    async def stop_experiment(self, experiment_id: str) -> ExperimentRead:
        return await self.request_model(
            ExperimentRead,
            "POST",
            f"/experiments/{experiment_id}/stop",
            token=self.user_token,
        )

    async def abort_experiment(self, experiment_id: str) -> ExperimentRead:
        return await self.request_model(
            ExperimentRead,
            "POST",
            f"/experiments/{experiment_id}/abort",
            token=self.user_token,
        )

    async def get_experiment_status(self, experiment_id: str) -> ExperimentStatusRead:
        return await self.request_model(
            ExperimentStatusRead,
            "GET",
            f"/experiments/{experiment_id}/status",
            token=self.user_token,
        )

    async def get_experiment_results(self, experiment_id: str) -> ExperimentResults:
        return await self.request_model(
            ExperimentResults,
            "GET",
            f"/experiments/{experiment_id}/results",
            token=self.user_token,
        )

    async def get_experiment_events(self, experiment_id: str) -> ExperimentEvents:
        return await self.request_model(
            ExperimentEvents,
            "GET",
            f"/experiments/{experiment_id}/events",
            token=self.user_token,
        )

    async def export_experiment(self, experiment_id: str) -> ExperimentExport:
        return await self.request_model(
            ExperimentExport,
            "GET",
            f"/experiments/{experiment_id}/export",
            token=self.user_token,
        )

    # -------------------------------------------------------------------- data

    async def send_application_data(
        self,
        *,
        update_id: str,
        transmission_id: str,
        path_identifier: str,
        payload: bytes,
        checksum_sha256: str | None = None,
    ) -> DataReceptionResponse:
        return await self.request_model(
            DataReceptionResponse,
            "POST",
            "/data",
            token=self.client_token,
            params={
                "update_id": update_id,
                "transmission_id": transmission_id,
                "path_identifier": path_identifier,
                "checksum_sha256": checksum_sha256,
            },
            content=payload,
        )

    # ----------------------------------------------------------- measurements

    async def ingest_measurements(
        self, records: list[MeasurementRecord]
    ) -> BatchIngestionResult:
        return await self.request_model(
            BatchIngestionResult,
            "POST",
            "/measurements/batch",
            token=self.client_token,
            json=[record.model_dump(mode="json", exclude_none=True) for record in records],
        )

    async def ingest_probes(
        self, observations: list[ProbeObservationCreate]
    ) -> ProbeBatchResult:
        return await self.request_model(
            ProbeBatchResult,
            "POST",
            "/measurements/probes/batch",
            token=self.client_token,
            json=[
                observation.model_dump(mode="json", exclude_none=True)
                for observation in observations
            ],
        )

    # -------------------------------------------------------------------- reads

    async def _paginate(self, path: str, params: dict[str, Any], page_size: int = 1000) -> list[Any]:
        items: list[Any] = []
        offset = 0
        while True:
            page = await self.request(
                "GET",
                path,
                token=self.user_token,
                params={**params, "limit": page_size, "offset": offset},
            )
            page = page or []
            items.extend(page)
            if len(page) < page_size:
                return items
            offset += page_size

    async def list_updates(self, experiment_id: str, client_id: str | None = None) -> list[Any]:
        return await self._paginate(
            "/updates", {"experiment_id": experiment_id, "client_id": client_id}
        )

    async def list_decisions(self, experiment_id: str, client_id: str | None = None) -> list[Any]:
        return await self._paginate(
            "/decisions", {"experiment_id": experiment_id, "client_id": client_id}
        )

    async def list_transmissions(
        self, experiment_id: str, client_id: str | None = None
    ) -> list[Any]:
        return await self._paginate(
            "/transmissions", {"experiment_id": experiment_id, "client_id": client_id}
        )

    async def list_receptions(
        self, experiment_id: str, client_id: str | None = None
    ) -> list[Any]:
        return await self._paginate(
            "/receptions", {"experiment_id": experiment_id, "client_id": client_id}
        )

    async def list_measurements(
        self, experiment_id: str, client_id: str | None = None
    ) -> list[Any]:
        return await self._paginate(
            "/measurements", {"experiment_id": experiment_id, "client_id": client_id}
        )

    async def list_probes(
        self,
        experiment_id: str,
        client_id: str | None = None,
        path_id: str | None = None,
    ) -> list[Any]:
        return await self._paginate(
            "/measurements/probes",
            {"experiment_id": experiment_id, "client_id": client_id, "path_id": path_id},
        )

    # -------------------------------------------------------------------- close

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()
