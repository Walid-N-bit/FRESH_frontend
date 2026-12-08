"""Path-bound application-data transport.

Application payloads are sent over HTTP while binding the socket to the source
address of the selected path.  The stdlib ``http.client`` supports
``source_address`` for both HTTP and HTTPS, which lets us use a specific host
interface without extra privileges.
"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

from shared.utils import monotonic_ns, utc_now_iso

from ..networking import NetworkPath


@dataclass
class TransportResult:
    handed_to_transport: bool
    success: bool
    http_status: int | None = None
    response_json: dict[str, Any] | None = None
    response_text: str | None = None
    error: str | None = None
    sent_at_utc: str | None = None
    sent_monotonic_ns: int | None = None
    completed_at_utc: str = ""
    duration_ms: float | None = None
    path_id: str | None = None


class PathBoundTransport:
    """Sends payloads over a socket bound to a path's source IP address."""

    def __init__(self, default_timeout_ms: int = 5000) -> None:
        self.default_timeout_ms = default_timeout_ms

    async def post_bytes(
        self,
        path: NetworkPath,
        url: str,
        headers: dict[str, str],
        body: bytes,
        timeout_ms: int | None = None,
    ) -> TransportResult:
        timeout_s = (timeout_ms or self.default_timeout_ms) / 1000.0
        return await asyncio.to_thread(
            self._post_bytes_blocking, path, url, headers, body, timeout_s
        )

    def _post_bytes_blocking(
        self,
        path: NetworkPath,
        url: str,
        headers: dict[str, str],
        body: bytes,
        timeout_s: float,
    ) -> TransportResult:
        import http.client

        parsed = urlparse(url)
        host = parsed.hostname
        if not host:
            return TransportResult(
                handed_to_transport=False,
                success=False,
                error=f"invalid URL: {url}",
                completed_at_utc=utc_now_iso(),
                path_id=path.path_id,
            )
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        target = parsed.path or "/"
        if parsed.query:
            target = f"{target}?{parsed.query}"
        source_address = (path.source_ip, 0) if path.source_ip else None

        started = time.monotonic()
        conn = None
        handed = False
        sent_at_utc: str | None = None
        sent_monotonic_ns: int | None = None
        try:
            if parsed.scheme == "https":
                import ssl

                conn = http.client.HTTPSConnection(
                    host,
                    port,
                    timeout=timeout_s,
                    source_address=source_address,
                    context=ssl.create_default_context(),
                )
            else:
                conn = http.client.HTTPConnection(
                    host, port, timeout=timeout_s, source_address=source_address
                )

            conn.connect()
            conn.request("POST", target, body=body, headers=headers)
            # The request (headers and body) has been handed to the transport.
            handed = True
            sent_at_utc = utc_now_iso()
            sent_monotonic_ns = monotonic_ns()
            response = conn.getresponse()
            raw = response.read()
            text = raw.decode("utf-8", errors="replace")
            payload: dict[str, Any] | None = None
            try:
                decoded = json.loads(text) if text else None
                if isinstance(decoded, dict):
                    payload = decoded
            except json.JSONDecodeError:
                payload = None
            completed = utc_now_iso()
            status = response.status
            return TransportResult(
                handed_to_transport=True,
                success=200 <= status < 300,
                http_status=status,
                response_json=payload,
                response_text=text[:4000],
                error=None if 200 <= status < 300 else f"HTTP {status}",
                sent_at_utc=sent_at_utc,
                sent_monotonic_ns=sent_monotonic_ns,
                completed_at_utc=completed,
                duration_ms=(time.monotonic() - started) * 1000.0,
                path_id=path.path_id,
            )
        except Exception as exc:
            return TransportResult(
                handed_to_transport=handed,
                success=False,
                error=f"{type(exc).__name__}: {exc}",
                sent_at_utc=sent_at_utc,
                sent_monotonic_ns=sent_monotonic_ns,
                completed_at_utc=utc_now_iso(),
                duration_ms=(time.monotonic() - started) * 1000.0,
                path_id=path.path_id,
            )
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
