"""Cloud connectivity monitoring and result retrieval for the local backend."""

from __future__ import annotations

import asyncio
import time
from typing import Any

from shared.cloud import CloudClient, CloudError
from shared.configuration import AppConfig
from shared.utils import utc_now_iso


class CloudMonitor:
    """Caches cloud health checks to avoid probing on every dashboard poll."""

    def __init__(self, config: AppConfig, cloud: CloudClient, ttl_s: float = 5.0) -> None:
        self.config = config
        self.cloud = cloud
        self.ttl_s = ttl_s
        self._lock = asyncio.Lock()
        self._cached_at_monotonic = 0.0
        self._cached: dict[str, Any] | None = None

    async def status(self, force: bool = False) -> dict[str, Any]:
        now = time.monotonic()
        if (
            not force
            and self._cached is not None
            and now - self._cached_at_monotonic < self.ttl_s
        ):
            return self._cached
        async with self._lock:
            now = time.monotonic()
            if (
                not force
                and self._cached is not None
                and now - self._cached_at_monotonic < self.ttl_s
            ):
                return self._cached
            started = time.monotonic()
            try:
                health = await self.cloud.health()
                connected = health.get("status", "ok") not in {"error", "unavailable"}
                cached = {
                    "connected": connected,
                    "base_url": self.config.cloud.base_url,
                    "latency_ms": (time.monotonic() - started) * 1000.0,
                    "checked_at": utc_now_iso(),
                    "error": None,
                    "health": health,
                }
            except CloudError as exc:
                cached = {
                    "connected": False,
                    "base_url": self.config.cloud.base_url,
                    "latency_ms": (time.monotonic() - started) * 1000.0,
                    "checked_at": utc_now_iso(),
                    "error": str(exc),
                    "health": None,
                }
            self._cached = cached
            self._cached_at_monotonic = time.monotonic()
            return cached
