"""Line-delimited JSON control protocol between the local backend and FRESH."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from shared.schemas import FreshExperimentSpec
from shared.utils import utc_now_iso

from .engine import FreshEngine

logger = logging.getLogger(__name__)

MAX_LINE_BYTES = 8 * 1024 * 1024


class ControlServer:
    """TCP server exposing the FRESH engine to the local backend.

    Protocol: one JSON object per line.  A request has ``{"command": name,
    "payload": {...}}``; a response has ``{"ok": true, "data": ...}`` or
    ``{"ok": false, "error": "..."}``.  The protocol is local-only and requires
    no authentication because the socket binds to loopback by default.
    """

    def __init__(self, engine: FreshEngine, host: str = "127.0.0.1", port: int = 8100) -> None:
        self.engine = engine
        self.host = host
        self.port = port
        self.server: asyncio.AbstractServer | None = None
        self._closed = asyncio.Event()
        self._shutdown_task: asyncio.Task | None = None

    @property
    def bound_port(self) -> int:
        if self.server is None or not self.server.sockets:
            return self.port
        return int(self.server.sockets[0].getsockname()[1])

    async def start(self) -> None:
        self.server = await asyncio.start_server(
            self._handle_client, self.host, self.port, limit=MAX_LINE_BYTES
        )

    async def wait_closed(self) -> None:
        await self._closed.wait()

    async def close(self) -> None:
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()
            self.server = None
        self._closed.set()

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            while True:
                try:
                    line = await asyncio.wait_for(reader.readline(), timeout=300.0)
                except asyncio.TimeoutError:
                    break
                if not line:
                    break
                try:
                    request = json.loads(line.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    await self._send(writer, {"ok": False, "error": f"invalid JSON: {exc}"})
                    continue
                response = await self.dispatch(request)
                await self._send(writer, response)
        except (ConnectionResetError, BrokenPipeError):
            pass
        except Exception:
            logger.exception("Control connection failed")
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    @staticmethod
    async def _send(writer: asyncio.StreamWriter, response: dict[str, Any]) -> None:
        writer.write((json.dumps(response, separators=(",", ":")) + "\n").encode("utf-8"))
        await writer.drain()

    async def dispatch(self, request: dict[str, Any]) -> dict[str, Any]:
        command = request.get("command")
        payload = request.get("payload") or {}
        try:
            data = await self._execute(str(command), payload)
            return {"ok": True, "data": data}
        except Exception as exc:
            logger.warning("Control command %s failed: %s", command, exc)
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    async def _execute(self, command: str, payload: dict[str, Any]) -> Any:
        engine = self.engine
        if command == "ping":
            return {"pong": True, "time": utc_now_iso(), "client_id": engine.client_id}
        if command == "status":
            return engine.status()
        if command == "paths":
            return {"paths": engine.path_infos(), "measurements": [
                measurement.model_dump(mode="json")
                for measurement in engine.measurements().values()
            ]}
        if command == "measurements":
            return [m.model_dump(mode="json") for m in engine.measurements().values()]
        if command == "monitoring":
            return engine.monitoring(int(payload.get("limit", 50)))
        if command == "upload_status":
            return engine.upload_status()
        if command == "upload_now":
            return await engine.uploader.upload_once()
        if command == "events":
            return engine.events(
                experiment_id=payload.get("experiment_id"),
                limit=int(payload.get("limit", 1000)),
                event_type=payload.get("event_type"),
            )
        if command == "start_experiment":
            raw = payload.get("experiment") or payload
            spec = FreshExperimentSpec.model_validate(raw)
            return await engine.start_experiment(spec)
        if command == "stop_experiment":
            return await engine.stop_experiment(reason=str(payload.get("reason", "user requested")))
        if command == "probe_now":
            observations = await engine.probe_all_paths()
            return [observation.model_dump(mode="json") for observation in observations]
        if command == "discover_paths":
            engine._discover_paths()
            return engine.path_infos()
        if command == "shutdown":
            self._shutdown_task = asyncio.create_task(self._delayed_close())
            return {"shutting_down": True}
        raise ValueError(f"unknown command: {command}")

    async def _delayed_close(self) -> None:
        await asyncio.sleep(0.05)
        await self.close()
