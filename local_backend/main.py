"""Local backend: FastAPI application serving the UI and controlling FRESH."""

from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from shared.cloud import CloudClient
from shared.configuration import (
    DEFAULT_CONFIG_PATH,
    PROJECT_ROOT,
    CredentialStore,
    load_or_create_config,
)

from .api import router
from .cloud_communication import CloudMonitor
from .services import ExperimentService, ExperimentStore, FreshManager

logger = logging.getLogger("local_backend")

FRONTEND_DIR = PROJECT_ROOT / "frontend"


def resolve_config_path(path: str | Path | None = None) -> Path:
    if path:
        return Path(path).expanduser().resolve()
    return Path(
        os.environ.get("FRESH_CONFIG", DEFAULT_CONFIG_PATH)
    ).expanduser().resolve()


def create_app(config_path: str | Path | None = None) -> FastAPI:
    resolved = resolve_config_path(config_path)
    config = load_or_create_config(resolved)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        data_dir = config.data_dir()
        store = ExperimentStore(data_dir / "local_backend.db")
        credentials = CredentialStore(config.credentials_path())
        cloud_client = CloudClient(config.cloud)
        if credentials.user_token:
            cloud_client.set_user_token(credentials.user_token)
        cloud_monitor = CloudMonitor(config, cloud_client)
        fresh = FreshManager(config, resolved)
        experiments = ExperimentService(
            config, store, fresh, cloud_client, credentials
        )

        app.state.config = config
        app.state.config_path = resolved
        app.state.store = store
        app.state.credentials = credentials
        app.state.cloud_client = cloud_client
        app.state.cloud_monitor = cloud_monitor
        app.state.fresh = fresh
        app.state.experiments = experiments

        if config.fresh.auto_start:
            try:
                await fresh.start()
            except Exception:
                logger.exception("Failed to start the FRESH process")
        if not fresh.running:
            logger.warning("Starting without a running FRESH process")

        try:
            yield
        finally:
            await fresh.stop()
            await cloud_client.close()

    app = FastAPI(
        title="FRESH Client",
        description="Local control and monitoring interface for the FRESH application",
        version="1.0.0",
        lifespan=lifespan,
    )
    app.include_router(router)

    if FRONTEND_DIR.is_dir():
        app.mount("/", StaticFiles(directory=str(FRONTEND_DIR), html=True), name="frontend")
    else:  # pragma: no cover - packaging error
        @app.get("/")
        async def missing_frontend() -> dict[str, str]:
            return {"error": f"frontend directory not found at {FRONTEND_DIR}"}

    return app


app = create_app()
