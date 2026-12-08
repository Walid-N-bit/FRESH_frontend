"""Per-path probe-history management.

Design decisions (finalised for this implementation):

* The history keeps the most recent ``M`` observations per path, including
  failed probes.  Failures are never discarded.
* ``ewma_rtt`` is updated only by successful probes, because a failed probe has
  no meaningful RTT.  Failed probes are reflected in the EWMA of the binary
  success indicator instead.
* ``success_probability`` is an EWMA over the latest observations where success
  maps to 1.0 and failure to 0.0.  This is the probability that a new probe (and
  by extension a new payload) succeeds on the path.
* The heuristic requires at least ``min_samples`` observations before a path is
  considered; the default is 1.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass

from shared.schemas import PathMeasurement
from shared.utils import utc_now_iso

from .ewma import EWMA


@dataclass(frozen=True)
class HistorySample:
    success: bool
    rtt_ms: float | None
    timestamp_utc: str
    error: str | None = None


class ProbeHistory:
    """Rolling probe history and smoothed statistics for a single path."""

    def __init__(self, history_size: int = 30, alpha: float = 0.3) -> None:
        if history_size < 1:
            raise ValueError("history_size must be >= 1")
        self.history_size = int(history_size)
        self.alpha = float(alpha)
        self.observations: deque[HistorySample] = deque(maxlen=self.history_size)
        self.rtt_ewma = EWMA(alpha)
        self.success_ewma = EWMA(alpha)

    def add(
        self,
        success: bool,
        rtt_ms: float | None = None,
        timestamp_utc: str | None = None,
        error: str | None = None,
    ) -> HistorySample:
        sample = HistorySample(
            success=bool(success),
            rtt_ms=float(rtt_ms) if (success and rtt_ms is not None) else None,
            timestamp_utc=timestamp_utc or utc_now_iso(),
            error=error,
        )
        self.observations.append(sample)
        self.success_ewma.update(1.0 if sample.success else 0.0)
        if sample.rtt_ms is not None:
            self.rtt_ewma.update(sample.rtt_ms)
        return sample

    def clear(self) -> None:
        self.observations.clear()
        self.rtt_ewma.reset()
        self.success_ewma.reset()

    def reconfigure(self, history_size: int, alpha: float) -> None:
        """Apply new history/EWMA parameters while retaining recent samples.

        This is used when an experiment supplies its own heuristic snapshot.
        The retained observations are replayed through fresh EWMA state.
        """

        if history_size < 1:
            raise ValueError("history_size must be >= 1")
        samples = list(self.observations)[-history_size:]
        self.history_size = int(history_size)
        self.alpha = float(alpha)
        self.observations = deque(samples, maxlen=self.history_size)
        self.rtt_ewma = EWMA(alpha)
        self.success_ewma = EWMA(alpha)
        for sample in samples:
            self.success_ewma.update(1.0 if sample.success else 0.0)
            if sample.rtt_ms is not None:
                self.rtt_ewma.update(sample.rtt_ms)

    @property
    def sample_count(self) -> int:
        return len(self.observations)

    @property
    def success_count(self) -> int:
        return sum(1 for sample in self.observations if sample.success)

    @property
    def failure_count(self) -> int:
        return self.sample_count - self.success_count

    @property
    def last_sample(self) -> HistorySample | None:
        return self.observations[-1] if self.observations else None

    def measurement(self, path_id: str, available: bool, last_error: str | None = None) -> PathMeasurement:
        last = self.last_sample
        recent_rtts = [s.rtt_ms for s in self.observations if s.rtt_ms is not None]
        return PathMeasurement(
            path_id=path_id,
            available=bool(available),
            ewma_rtt_ms=self.rtt_ewma.value,
            success_probability=(
                self.success_ewma.value if self.success_ewma.value is not None else 0.0
            ),
            sample_count=self.sample_count,
            success_count=self.success_count,
            failure_count=self.failure_count,
            last_probe_utc=last.timestamp_utc if last else None,
            last_rtt_ms=last.rtt_ms if last else None,
            last_error=last.error if last and last.error else last_error,
            recent_rtt_ms=recent_rtts[-10:],
        )

    def as_dict(self) -> dict:
        return {
            "history_size": self.history_size,
            "alpha": self.alpha,
            "sample_count": self.sample_count,
            "success_count": self.success_count,
            "failure_count": self.failure_count,
            "ewma_rtt_ms": self.rtt_ewma.value,
            "success_probability": self.success_ewma.value,
            "observations": [
                {
                    "success": sample.success,
                    "rtt_ms": sample.rtt_ms,
                    "timestamp_utc": sample.timestamp_utc,
                    "error": sample.error,
                }
                for sample in self.observations
            ],
        }
