"""Local HTTP API consumed by the browser frontend."""

from __future__ import annotations

import asyncio
import os
import signal
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field

from shared.cloud import CloudError
from shared.schemas import (
    ClientCreateExperiment,
    ExperimentStatus,
)
from shared.utils import utc_now_iso

from ..services import (
    AuthRequired,
    CloudSyncError,
    ExperimentConflict,
    FreshCommandError,
    FreshUnavailable,
    ResultsUnavailable,
    events_to_csv,
    get_experiment_results,
    results_to_json,
)

router = APIRouter(prefix="/api")


class LoginBody(BaseModel):
    username: str = Field(min_length=1, max_length=128)
    password: str = Field(min_length=1, max_length=256)


class RegisterBody(BaseModel):
    username: str = Field(min_length=3, max_length=32)
    password: str = Field(min_length=8, max_length=128)


def _store(request: Request):
    return request.app.state.store


def _fresh(request: Request):
    return request.app.state.fresh


def _cloud(request: Request):
    return request.app.state.cloud_client


def _credentials(request: Request):
    return request.app.state.credentials


def _experiments(request: Request):
    return request.app.state.experiments


_RUNTIME_TO_STATUS = {
    "running": ExperimentStatus.RUNNING,
    "stopping": ExperimentStatus.STOPPING,
    "stopped": ExperimentStatus.STOPPED,
    "completed": ExperimentStatus.COMPLETED,
    "failed": ExperimentStatus.FAILED,
    "idle": None,
}


async def _fresh_status(request: Request) -> tuple[dict[str, Any] | None, str | None]:
    try:
        return await _fresh(request).get_status(), None
    except (FreshUnavailable, FreshCommandError) as exc:
        return None, str(exc)
    except Exception as exc:  # pragma: no cover - defensive
        return None, f"{type(exc).__name__}: {exc}"


async def _sync_experiments(
    request: Request, fresh_status: dict[str, Any] | None
) -> dict[str, Any] | None:
    """Copy live FRESH experiment state into backend records."""

    store = _store(request)
    runtime = None
    if fresh_status:
        runtime = fresh_status.get("experiment")
        experiment_id = runtime.get("experiment_id") if runtime else None
        if experiment_id:
            record = store.get(experiment_id)
            if record:
                mapped = _RUNTIME_TO_STATUS.get(str(runtime.get("state")))
                runtime_error = runtime.get("error")
                if mapped is not None and (
                    record.status != mapped
                    or (runtime_error and record.error != runtime_error)
                ):
                    store.update_status(
                        experiment_id,
                        mapped,
                        started_at=runtime.get("started_at"),
                        stopped_at=runtime.get("stopped_at"),
                        error=runtime_error,
                    )

    manager = _fresh(request)
    if manager.config.fresh.auto_start and not manager.disabled and not manager.is_alive():
        error = manager.status().get("last_error") or "FRESH process is not running"
        for record in store.list(200):
            if record.status in {ExperimentStatus.RUNNING, ExperimentStatus.STOPPING}:
                store.update_status(
                    record.experiment_id,
                    ExperimentStatus.FAILED,
                    stopped_at=utc_now_iso(),
                    error=f"FRESH process terminated unexpectedly: {error}",
                )
    return runtime


# ---------------------------------------------------------------------- auth


@router.post("/auth/register")
async def register(request: Request, body: RegisterBody) -> dict[str, Any]:
    cloud = _cloud(request)
    try:
        user = await cloud.register_user(body.username, body.password)
        token = await cloud.login(body.username, body.password)
    except CloudError as exc:
        status = 400 if exc.status_code and 400 <= exc.status_code < 500 else 502
        raise HTTPException(status_code=status, detail=str(exc)) from exc
    _credentials(request).set_user(token.access_token, user.username)
    return {"user": user.model_dump(mode="json"), "token_type": token.token_type}


@router.post("/auth/login")
async def login(request: Request, body: LoginBody) -> dict[str, Any]:
    cloud = _cloud(request)
    try:
        token = await cloud.login(body.username, body.password)
        cloud.set_user_token(token.access_token)
        user = await cloud.get_current_user()
    except CloudError as exc:
        status = 401 if exc.status_code in {400, 401, 403} else 502
        raise HTTPException(status_code=status, detail=str(exc)) from exc
    _credentials(request).set_user(token.access_token, user.username)
    return {"user": user.model_dump(mode="json"), "token_type": token.token_type}


@router.get("/auth/me")
async def current_user(request: Request) -> dict[str, Any]:
    credentials = _credentials(request)
    token = credentials.user_token
    if not token:
        raise HTTPException(status_code=401, detail="Not signed in")
    cloud = _cloud(request)
    cloud.set_user_token(token)
    try:
        user = await cloud.get_current_user()
    except CloudError as exc:
        if exc.status_code in {401, 403}:
            credentials.clear_user()
            raise HTTPException(status_code=401, detail="Session expired; sign in again") from exc
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return user.model_dump(mode="json")


@router.post("/auth/logout")
async def logout(request: Request) -> dict[str, bool]:
    _credentials(request).clear_user()
    _cloud(request).set_user_token(None)
    return {"ok": True}


# -------------------------------------------------------------------- client


@router.get("/health")
async def health() -> dict[str, Any]:
    return {"status": "ok", "time": utc_now_iso()}


@router.get("/client")
async def client_info(request: Request) -> dict[str, Any]:
    config = request.app.state.config
    return {
        "client": config.client.model_dump(),
        "cloud": {"base_url": config.cloud.base_url},
        "fresh": {
            "control_host": config.fresh.control_host,
            "control_port": config.fresh.control_port,
        },
        "paths": {
            "auto_discover": config.paths.auto_discover,
            "probe_interval_ms": config.paths.probe_interval_ms,
            "probe_timeout_ms": config.paths.probe_timeout_ms,
            "target": {
                "host": config.probe_target()[0],
                "port": config.probe_target()[1],
            },
            "manual": [p.model_dump() for p in config.paths.manual],
        },
        "experiment_defaults": config.experiment_defaults.model_dump(),
        "time": config.time.model_dump(),
    }


@router.get("/status")
async def status(request: Request) -> dict[str, Any]:
    fresh_status, fresh_error = await _fresh_status(request)
    runtime = await _sync_experiments(request, fresh_status)
    manager = _fresh(request)
    monitor = request.app.state.cloud_monitor
    cloud_status = await monitor.status()
    config = request.app.state.config
    store = _store(request)
    credentials = _credentials(request)

    active_record = None
    if runtime and runtime.get("experiment_id"):
        active_record = store.get(runtime["experiment_id"])

    return {
        "client": config.client.model_dump(),
        "user": {"username": credentials.username, "authenticated": bool(credentials.user_token)},
        "cloud": cloud_status,
        "fresh": {
            **manager.status(),
            "process": (fresh_status or {}).get("process"),
            "error": fresh_error,
            "path_count": (fresh_status or {}).get("path_count"),
            "available_path_count": (fresh_status or {}).get("available_path_count"),
        },
        "experiment": active_record.model_dump(mode="json") if active_record else None,
        "runtime": runtime,
        "upload": (fresh_status or {}).get("upload"),
        "paths": (fresh_status or {}).get("paths") or [],
        "experiment_counts": store.counts(),
        "server_time": utc_now_iso(),
    }


# --------------------------------------------------------------------- paths


@router.get("/paths")
async def paths(request: Request) -> dict[str, Any]:
    try:
        return await _fresh(request).get_paths()
    except (FreshUnavailable, FreshCommandError) as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.get("/measurements")
async def measurements(request: Request) -> list[dict[str, Any]]:
    try:
        return await _fresh(request).get_measurements()
    except (FreshUnavailable, FreshCommandError) as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.post("/paths/probe")
async def probe_paths(request: Request) -> list[dict[str, Any]]:
    try:
        return await _fresh(request).call("probe_now", {}, timeout=30.0)
    except (FreshUnavailable, FreshCommandError) as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.post("/paths/discover")
async def discover_paths(request: Request) -> list[dict[str, Any]]:
    try:
        return await _fresh(request).call("discover_paths", {}, timeout=10.0)
    except (FreshUnavailable, FreshCommandError) as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


# --------------------------------------------------------------- monitoring


@router.get("/monitoring")
async def monitoring(
    request: Request, limit: int = Query(default=50, ge=1, le=500)
) -> dict[str, Any]:
    fresh_status, _ = await _fresh_status(request)
    await _sync_experiments(request, fresh_status)
    try:
        return await _fresh(request).get_monitoring(limit=limit)
    except (FreshUnavailable, FreshCommandError) as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.get("/events/upload-status")
async def upload_status(request: Request) -> dict[str, Any]:
    try:
        return await _fresh(request).get_upload_status()
    except (FreshUnavailable, FreshCommandError) as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.get("/events")
async def events(
    request: Request,
    experiment_id: str | None = None,
    limit: int = Query(default=500, ge=1, le=100_000),
    event_type: str | None = None,
) -> list[dict[str, Any]]:
    try:
        return await _fresh(request).get_events(
            experiment_id=experiment_id, limit=limit, event_type=event_type
        )
    except (FreshUnavailable, FreshCommandError) as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


# --------------------------------------------------------------------- cloud


@router.get("/cloud/status")
async def cloud_status(request: Request, force: bool = False) -> dict[str, Any]:
    return await request.app.state.cloud_monitor.status(force=force)


# --------------------------------------------------------------- experiments


@router.post("/experiments", status_code=201)
async def create_experiment(
    request: Request, body: ClientCreateExperiment
) -> dict[str, Any]:
    try:
        record = await _experiments(request).create(body)
    except AuthRequired as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    except CloudSyncError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return record.model_dump(mode="json")


@router.get("/experiments")
async def list_experiments(
    request: Request, limit: int = Query(default=200, ge=1, le=1000)
) -> dict[str, Any]:
    fresh_status, _ = await _fresh_status(request)
    runtime = await _sync_experiments(request, fresh_status)
    records = _experiments(request).list(limit=limit)
    items = []
    for record in records:
        item = record.model_dump(mode="json")
        if runtime and runtime.get("experiment_id") == record.experiment_id:
            item["runtime"] = runtime
        items.append(item)
    return {"experiments": items}


@router.get("/experiments/{experiment_id}")
async def get_experiment(request: Request, experiment_id: str) -> dict[str, Any]:
    fresh_status, _ = await _fresh_status(request)
    runtime = await _sync_experiments(request, fresh_status)
    record = _experiments(request).get(experiment_id)
    if record is None:
        raise HTTPException(status_code=404, detail="experiment not found")
    payload = record.model_dump(mode="json")
    if runtime and runtime.get("experiment_id") == experiment_id:
        payload["runtime"] = runtime
    return payload


@router.post("/experiments/{experiment_id}/start")
async def start_experiment(request: Request, experiment_id: str) -> dict[str, Any]:
    try:
        result = await _experiments(request).start(experiment_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="experiment not found") from exc
    except AuthRequired as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    except ExperimentConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except FreshUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except CloudSyncError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {
        "experiment": result["experiment"].model_dump(mode="json")
        if result.get("experiment")
        else None,
        "runtime": result.get("runtime"),
    }


@router.post("/experiments/{experiment_id}/stop")
async def stop_experiment(request: Request, experiment_id: str) -> dict[str, Any]:
    try:
        result = await _experiments(request).stop(experiment_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="experiment not found") from exc
    return {
        "experiment": result["experiment"].model_dump(mode="json")
        if result.get("experiment")
        else None,
        "runtime": result.get("runtime"),
    }


@router.delete("/experiments/{experiment_id}")
async def delete_experiment(request: Request, experiment_id: str) -> dict[str, Any]:
    store = _store(request)
    record = store.get(experiment_id)
    if record is None:
        raise HTTPException(status_code=404, detail="experiment not found")
    if record.status in {ExperimentStatus.RUNNING, ExperimentStatus.STOPPING}:
        raise HTTPException(status_code=409, detail="cannot delete an active experiment")
    # Only local metadata is removed; cloud records are authoritative.
    store.delete(experiment_id)
    return {"deleted": experiment_id}


@router.get("/experiments/{experiment_id}/results")
async def experiment_results(
    request: Request,
    experiment_id: str,
    limit: int = Query(default=100_000, ge=1, le=1_000_000),
) -> dict[str, Any]:
    record = _experiments(request).get(experiment_id)
    if record is None:
        raise HTTPException(status_code=404, detail="experiment not found")
    try:
        return await get_experiment_results(
            record, _cloud(request), _fresh(request), limit=limit
        )
    except ResultsUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.get("/experiments/{experiment_id}/export")
async def export_experiment(
    request: Request,
    experiment_id: str,
    format: str = Query(default="csv", pattern="^(csv|json)$"),
) -> Response:
    record = _experiments(request).get(experiment_id)
    if record is None:
        raise HTTPException(status_code=404, detail="experiment not found")
    try:
        payload = await get_experiment_results(record, _cloud(request), _fresh(request))
    except ResultsUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    filename = f"{experiment_id}-results.{format}"
    if format == "csv":
        return Response(
            content=events_to_csv(payload["events"]),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )
    return Response(
        content=results_to_json(payload),
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# --------------------------------------------------------------------- system


@router.post("/system/shutdown")
async def system_shutdown(request: Request) -> dict[str, Any]:
    """Stop FRESH and then this backend process (used by the UI's Stop button)."""

    async def _shutdown() -> None:
        await asyncio.sleep(0.25)
        try:
            await _fresh(request).stop()
        finally:
            os.kill(os.getpid(), signal.SIGTERM)

    asyncio.create_task(_shutdown())
    return {"shutting_down": True}
