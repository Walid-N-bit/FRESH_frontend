"""Shared fixtures: a real HTTP instance of the mock cloud backend."""

from __future__ import annotations

import threading
import time

import pytest
import uvicorn

from tools.mock_cloud import create_app


@pytest.fixture()
def cloud_server(tmp_path):
    """Run the mock cloud backend on an ephemeral port and yield its URL."""

    app = create_app(tmp_path / "cloud.db")
    config = uvicorn.Config(
        app, host="127.0.0.1", port=0, log_level="warning", access_log=False
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 15
    while not server.started:
        if time.time() > deadline:
            raise RuntimeError("mock cloud server did not start")
        if not thread.is_alive():
            raise RuntimeError("mock cloud server thread exited")
        time.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)
