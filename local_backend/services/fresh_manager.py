"""Lifecycle management and control-client for the FRESH subprocess."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
from collections import deque
from pathlib import Path
from typing import Any

from shared.configuration import AppConfig, PROJECT_ROOT
from shared.utils import utc_now_iso

logger = logging.getLogger(__name__)

# Control responses can contain large event lists, so allow long protocol lines.
MAX_CONTROL_LINE_BYTES = 8 * 1024 * 1024


class FreshUnavailable(RuntimeError):
    pass


class FreshCommandError(RuntimeError):
    pass


class FreshManager:
    """Starts, monitors, and communicates with the persistent FRESH process."""

    def __init__(self, config: AppConfig, config_path: str | Path) -> None:
        self.config = config
        self.config_path = str(Path(config_path).resolve())
        self.host = config.fresh.control_host
        self.port = config.fresh.control_port
        self._process: asyncio.subprocess.Process | None = None
        self._reader_tasks: list[asyncio.Task] = []
        self._watch_task: asyncio.Task | None = None
        self._ready = asyncio.Event()
        self._lock = asyncio.Lock()
        self._stopping = False
        self._external = False
        self.control_ready = False
        self.running = False
        self.started_at: str | None = None
        self.last_error: str | None = None
        self.exit_code: int | None = None
        self._stderr_tail: deque[str] = deque(maxlen=60)
        self.disabled = os.environ.get("FRESH_DISABLE", "").lower() in {"1", "true", "yes"}

    # ------------------------------------------------------------------ lifecycle

    async def start(self) -> None:
        if self.disabled:
            self.last_error = "FRESH auto-start is disabled by FRESH_DISABLE"
            logger.info(self.last_error)
            return
        if self.running:
            return

        # Reuse an already-running FRESH process with the same client identity.
        if await self._try_existing():
            return

        self._external = False
        self._stopping = False
        self._ready.clear()
        self.last_error = None
        self.exit_code = None
        cmd = [
            sys.executable,
            "-m",
            "fresh.main",
            "--config",
            self.config_path,
            "--control-host",
            self.host,
            "--control-port",
            str(self.port),
        ]
        env = dict(os.environ)
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONPATH"] = str(PROJECT_ROOT) + (
            os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
        )
        logger.info("Starting FRESH process: %s", " ".join(cmd))
        try:
            self._process = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=str(PROJECT_ROOT),
                env=env,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except Exception as exc:
            self.last_error = f"Could not spawn FRESH process: {type(exc).__name__}: {exc}"
            logger.error(self.last_error)
            return

        self.running = True
        self.started_at = utc_now_iso()
        assert self._process.stdout is not None
        assert self._process.stderr is not None
        self._reader_tasks = [
            asyncio.create_task(self._read_stdout(self._process.stdout)),
            asyncio.create_task(self._read_stderr(self._process.stderr)),
        ]
        self._watch_task = asyncio.create_task(self._watch_process())

        try:
            await asyncio.wait_for(
                self._ready.wait(), timeout=self.config.fresh.startup_timeout_s
            )
        except asyncio.TimeoutError:
            self.last_error = (
                f"FRESH process did not become ready within "
                f"{self.config.fresh.startup_timeout_s:.1f}s"
            )
            logger.error(self.last_error)
            await self._terminate_process()
            return

        if not self.running or not self.control_ready:
            self.last_error = self.last_error or "FRESH process exited during startup"
            return
        logger.info("FRESH process ready on %s:%s", self.host, self.port)

    async def _try_existing(self) -> bool:
        try:
            response = await self._raw_request("ping", {}, timeout=1.0)
        except Exception:
            return False
        if not response.get("pong"):
            return False
        client_id = response.get("client_id")
        if client_id and client_id != self.config.client.id:
            self.last_error = (
                "Port is already used by a FRESH process with a different client ID "
                f"({client_id}); refusing to attach"
            )
            return False
        self._external = True
        self.running = True
        self.control_ready = True
        self.started_at = utc_now_iso()
        self.last_error = None
        logger.info("Attached to an existing FRESH process on %s:%s", self.host, self.port)
        return True

    async def _read_stdout(self, stream: asyncio.StreamReader) -> None:
        while True:
            line = await stream.readline()
            if not line:
                break
            text = line.decode("utf-8", errors="replace").strip()
            if not text:
                continue
            try:
                payload = json.loads(text)
            except json.JSONDecodeError:
                logger.info("fresh: %s", text)
                continue
            if payload.get("event") == "ready":
                port = payload.get("control_port")
                if isinstance(port, int) and port > 0:
                    self.port = port
                self.control_ready = True
                self._ready.set()
                logger.info(
                    "FRESH ready: pid=%s control=%s:%s",
                    payload.get("pid"),
                    payload.get("control_host"),
                    port,
                )
            else:
                logger.info("fresh: %s", payload)

    async def _read_stderr(self, stream: asyncio.StreamReader) -> None:
        while True:
            line = await stream.readline()
            if not line:
                break
            text = line.decode("utf-8", errors="replace").rstrip()
            if not text:
                continue
            self._stderr_tail.append(text)
            logger.info("fresh stderr: %s", text)

    async def _watch_process(self) -> None:
        process = self._process
        if process is None:
            return
        code = await process.wait()
        self.exit_code = code
        was_running = self.control_ready
        self.running = False
        self.control_ready = False
        self._ready.set()
        if not self._stopping:
            tail = "\n".join(list(self._stderr_tail)[-15:])
            self.last_error = f"FRESH process exited unexpectedly with code {code}"
            if tail:
                self.last_error += f"\n{tail}"
            if was_running:
                logger.error(self.last_error)
        else:
            logger.info("FRESH process stopped with code %s", code)

    async def stop(self) -> None:
        if self._external:
            # The FRESH process was not started by this backend instance: detach
            # instead of terminating it, so restarting the frontend does not
            # interrupt an ongoing experiment.
            self._external = False
            self.running = False
            self.control_ready = False
            logger.info("Detached from the externally running FRESH process")
            return
        self._stopping = True
        if self.control_ready:
            try:
                await self.call("shutdown", {}, timeout=2.0)
            except Exception:
                pass
        process = self._process
        if process is not None and process.returncode is None:
            try:
                await asyncio.wait_for(
                    process.wait(), timeout=self.config.fresh.shutdown_timeout_s
                )
            except asyncio.TimeoutError:
                await self._terminate_process()
        for task in self._reader_tasks:
            task.cancel()
        if self._watch_task is not None:
            try:
                await asyncio.wait_for(self._watch_task, timeout=2.0)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                self._watch_task.cancel()
        self._reader_tasks = []
        self.running = False
        self.control_ready = False

    async def _terminate_process(self) -> None:
        process = self._process
        if process is None or process.returncode is not None:
            return
        try:
            process.terminate()
            await asyncio.wait_for(process.wait(), timeout=3.0)
        except asyncio.TimeoutError:
            try:
                process.kill()
            except ProcessLookupError:
                pass
        except ProcessLookupError:
            pass

    # ------------------------------------------------------------------ control API

    async def _raw_request(
        self, command: str, payload: dict[str, Any], timeout: float = 5.0
    ) -> dict[str, Any]:
        if not self.control_ready and command != "ping":
            raise FreshUnavailable(self.last_error or "FRESH process is not running")
        reader = writer = None
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(self.host, self.port, limit=MAX_CONTROL_LINE_BYTES),
                timeout=min(2.0, timeout),
            )
            request = json.dumps(
                {"command": command, "payload": payload}, separators=(",", ":")
            )
            writer.write(request.encode("utf-8") + b"\n")
            await writer.drain()
            line = await asyncio.wait_for(reader.readline(), timeout=timeout)
            if not line:
                raise FreshUnavailable("FRESH control connection closed without a response")
            response = json.loads(line.decode("utf-8"))
        except (OSError, asyncio.TimeoutError, json.JSONDecodeError) as exc:
            self.control_ready = False
            raise FreshUnavailable(
                f"Could not reach FRESH control socket: {type(exc).__name__}: {exc}"
            ) from exc
        finally:
            if writer is not None:
                try:
                    writer.close()
                    await writer.wait_closed()
                except Exception:
                    pass

        if not response.get("ok"):
            raise FreshCommandError(str(response.get("error", "unknown FRESH error")))
        return response.get("data") or {}

    async def call(
        self, command: str, payload: dict[str, Any] | None = None, timeout: float = 5.0
    ) -> Any:
        async with self._lock:
            data = await self._raw_request(command, payload or {}, timeout=timeout)
        if command != "ping":
            self.control_ready = True
        return data

    # ------------------------------------------------------------------ queries

    async def get_status(self) -> dict[str, Any]:
        return await self.call("status")

    async def get_paths(self) -> dict[str, Any]:
        return await self.call("paths")

    async def get_measurements(self) -> list[dict[str, Any]]:
        return await self.call("measurements")

    async def get_monitoring(self, limit: int = 50) -> dict[str, Any]:
        return await self.call("monitoring", {"limit": limit})

    async def get_upload_status(self) -> dict[str, Any]:
        return await self.call("upload_status")

    async def get_events(
        self,
        experiment_id: str | None = None,
        limit: int = 1000,
        event_type: str | None = None,
    ) -> list[dict[str, Any]]:
        return await self.call(
            "events",
            {"experiment_id": experiment_id, "limit": limit, "event_type": event_type},
        )

    async def start_experiment(self, experiment: dict[str, Any]) -> dict[str, Any]:
        return await self.call(
            "start_experiment", {"experiment": experiment}, timeout=15.0
        )

    async def stop_experiment(self, reason: str = "user requested") -> dict[str, Any]:
        return await self.call("stop_experiment", {"reason": reason}, timeout=20.0)

    def is_alive(self) -> bool:
        if self._external:
            return self.control_ready
        return self._process is not None and self._process.returncode is None

    def status(self) -> dict[str, Any]:
        return {
            "running": self.running,
            "control_ready": self.control_ready,
            "pid": self._process.pid if self._process is not None else None,
            "external": self._external,
            "disabled": self.disabled,
            "host": self.host,
            "port": self.port,
            "started_at": self.started_at,
            "exit_code": self.exit_code,
            "last_error": self.last_error,
            "stderr_tail": list(self._stderr_tail)[-10:],
        }
