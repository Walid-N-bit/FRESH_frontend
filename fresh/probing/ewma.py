"""Exponentially weighted moving average."""

from __future__ import annotations


class EWMA:
    """A simple EWMA with a lazily initialised value.

    The first observation initialises the average.  Subsequent updates use
    ``value = (1 - alpha) * value + alpha * sample``.
    """

    __slots__ = ("alpha", "_value", "_count")

    def __init__(self, alpha: float = 0.3) -> None:
        if not 0.0 < alpha <= 1.0:
            raise ValueError("alpha must be in (0, 1]")
        self.alpha = float(alpha)
        self._value: float | None = None
        self._count = 0

    @property
    def value(self) -> float | None:
        return self._value

    @property
    def count(self) -> int:
        return self._count

    def update(self, sample: float) -> float:
        sample = float(sample)
        if self._value is None:
            self._value = sample
        else:
            self._value = (1.0 - self.alpha) * self._value + self.alpha * sample
        self._count += 1
        return self._value

    def reset(self) -> None:
        self._value = None
        self._count = 0
