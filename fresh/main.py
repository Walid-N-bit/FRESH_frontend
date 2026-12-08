"""Entry point for the persistent FRESH process.

Run directly on the host (not in Docker)::

    python -m fresh.main --config config.json --control-port 8100

The process stays alive until it receives a ``shutdown`` control command or a
SIGINT/SIGTERM signal.  It writes a single JSON readiness line to stdout so the
local backend can detect that the control socket is available.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import signal
import sys
from pathlib import Path

from shared.cloud import CloudClient
from shared.configuration import AppConfig, load_or_create_config
from shared.utils import utc_now_iso

from .control import ControlServer
from .engine import FreshEngine
from .event_logging import EventStore

logger = logging.getLogger("fresh")


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="FRESH client process")
    parser.add_argument("--config", default=None, help="path to the client configuration JSON")
    parser.add_argument("--control-host", default=None, help="control socket host")
    parser.add_argument("--control-port", type=int, default=None, help="control socket port")
    parser.add_argument("--log-level", default="INFO")
    return parser


async def run(config: AppConfig, host: str, port: int) -> None:
    data_dir = config.data_dir()
    store = EventStore(data_dir / "fresh_events.db")
    cloud = CloudClient(config.cloud)
    engine = FreshEngine(config, store, cloud)
    control = ControlServer(engine, host=host, port=port)

    await engine.start()
    await control.start()

    loop = asyncio.get_running_loop()

    def _handle_signal() -> None:
        if not control._closed.is_set():
            asyncio.create_task(control.close())

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _handle_signal)
        except NotImplementedError:  # pragma: no cover - Windows
            pass

    print(
        json.dumps(
            {
                "event": "ready",
                "pid": __import__("os").getpid(),
                "control_host": host,
                "control_port": control.bound_port,
                "client_id": config.client.id,
                "time": utc_now_iso(),
            }
        ),
        flush=True,
    )
    logger.info("FRESH control server listening on %s:%s", host, control.bound_port)

    try:
        await control.wait_closed()
    finally:
        await control.close()
        await engine.shutdown()
        logger.info("FRESH process stopped")


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, str(args.log_level).upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    try:
        config = load_or_create_config(args.config)
    except Exception as exc:
        logger.error("Could not load configuration: %s", exc)
        return 2
    host = args.control_host or config.fresh.control_host
    port = config.fresh.control_port if args.control_port is None else args.control_port
    try:
        asyncio.run(run(config, host, port))
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
