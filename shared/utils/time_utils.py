"""Timekeeping helpers.

Local elapsed-time measurements use the monotonic clock.  Cross-device event
correlation uses UTC timestamps (ISO-8601, millisecond precision).
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def utc_now_iso() -> str:
    """UTC timestamp with millisecond precision and a trailing ``Z``."""

    return utc_now().isoformat(timespec="milliseconds").replace("+00:00", "Z")


def monotonic_ns() -> int:
    return time.monotonic_ns()


def iso_to_epoch_ms(value: str | None) -> float | None:
    """Convert an ISO-8601 timestamp produced by this project to epoch ms."""

    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp() * 1000.0


def epoch_ms_to_iso(value: float) -> str:
    return (
        datetime.fromtimestamp(value / 1000.0, tz=timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def utc_iso_after_ms(milliseconds: float) -> str:
    moment = utc_now() + timedelta(milliseconds=milliseconds)
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")
