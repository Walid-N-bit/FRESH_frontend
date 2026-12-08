#!/usr/bin/env python3
"""Start the complete FRESH client (local backend + FRESH subprocess).

Usage::

    python run_client.py [--config config.json] [--host 127.0.0.1] [--port 8000]
"""

from __future__ import annotations

import argparse
import os
import threading
import webbrowser

import uvicorn

from shared.configuration import load_or_create_config


def main() -> int:
    parser = argparse.ArgumentParser(description="Start the FRESH client application")
    parser.add_argument("--config", default=None, help="path to client configuration JSON")
    parser.add_argument("--host", default=None, help="backend bind host")
    parser.add_argument("--port", type=int, default=None, help="backend bind port")
    parser.add_argument("--no-browser", action="store_true", help="do not open a browser")
    parser.add_argument("--log-level", default="info")
    args = parser.parse_args()

    if args.config:
        os.environ["FRESH_CONFIG"] = str(args.config)
    config = load_or_create_config(args.config)
    host = args.host or config.backend.host
    port = args.port or config.backend.port

    if config.backend.open_browser and not args.no_browser:
        browser_host = "127.0.0.1" if host in {"0.0.0.0", "::"} else host
        threading.Timer(1.5, lambda: webbrowser.open(f"http://{browser_host}:{port}")).start()

    print(f"FRESH client: http://{host}:{port}  (client id: {config.client.id})")
    uvicorn.run(
        "local_backend.main:app",
        host=host,
        port=port,
        reload=False,
        log_level=args.log_level,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
