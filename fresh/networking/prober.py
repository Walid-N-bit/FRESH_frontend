"""Periodic, path-bound network probing."""

from __future__ import annotations

import asyncio
import time

from shared.schemas import ProbeObservation
from shared.utils import monotonic_ns, new_uuid, utc_now_iso

from .paths import NetworkPath

# Approximate TCP handshake overhead accounted to probe traffic.  Probe
# overhead is reported separately from application payload bytes.
PROBE_BYTES_SUCCESS = 120
PROBE_BYTES_FAILURE = 40


class PathProber:
    """Measures path reachability and RTT with path-bound TCP handshakes."""

    def __init__(self, timeout_ms: int = 1000) -> None:
        self.timeout_ms = timeout_ms

    async def probe(self, path: NetworkPath) -> ProbeObservation:
        started = time.monotonic()
        sent_at_utc = utc_now_iso()
        writer: asyncio.StreamWriter | None = None
        local_addr = (path.source_ip, 0) if path.source_ip else None
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(
                    path.target_host,
                    path.target_port,
                    local_addr=local_addr,
                ),
                timeout=self.timeout_ms / 1000.0,
            )
            rtt_ms = (time.monotonic() - started) * 1000.0
            del reader
            return ProbeObservation(
                observation_id=new_uuid(),
                path_id=path.path_id,
                success=True,
                rtt_ms=rtt_ms,
                timestamp_utc=utc_now_iso(),
                monotonic_ns=monotonic_ns(),
                error=None,
                probe_bytes=PROBE_BYTES_SUCCESS,
                sent_at_utc=sent_at_utc,
            )
        except asyncio.TimeoutError:
            return ProbeObservation(
                observation_id=new_uuid(),
                path_id=path.path_id,
                success=False,
                rtt_ms=None,
                timestamp_utc=utc_now_iso(),
                monotonic_ns=monotonic_ns(),
                error=f"probe timeout after {self.timeout_ms} ms",
                probe_bytes=PROBE_BYTES_FAILURE,
                sent_at_utc=sent_at_utc,
            )
        except Exception as exc:
            return ProbeObservation(
                observation_id=new_uuid(),
                path_id=path.path_id,
                success=False,
                rtt_ms=None,
                timestamp_utc=utc_now_iso(),
                monotonic_ns=monotonic_ns(),
                error=f"{type(exc).__name__}: {exc}",
                probe_bytes=PROBE_BYTES_FAILURE,
                sent_at_utc=sent_at_utc,
            )
        finally:
            if writer is not None:
                try:
                    writer.close()
                    await asyncio.wait_for(writer.wait_closed(), timeout=0.5)
                except Exception:
                    pass
