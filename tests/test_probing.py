from __future__ import annotations

import pytest

from fresh.probing import EWMA, ProbeHistory


def test_ewma_initialises_and_weights_new_sample() -> None:
    average = EWMA(alpha=0.5)
    assert average.value is None
    assert average.update(100.0) == 100.0
    assert average.update(200.0) == 150.0
    assert average.update(0.0) == 75.0
    assert average.count == 3


def test_ewma_alpha_one_tracks_latest() -> None:
    average = EWMA(alpha=1.0)
    average.update(1.0)
    assert average.update(99.0) == 99.0


def test_history_keeps_failures_and_caps_size() -> None:
    history = ProbeHistory(history_size=3, alpha=0.5)
    history.add(True, 100.0)
    history.add(False, error="timeout")
    history.add(True, 200.0)
    history.add(False, error="refused")

    assert history.sample_count == 3
    assert history.success_count == 1
    assert history.failure_count == 2
    assert [sample.success for sample in history.observations] == [False, True, False]
    assert history.observations[-1].error == "refused"


def test_failed_probes_lower_success_but_do_not_change_rtt_ewma() -> None:
    history = ProbeHistory(history_size=10, alpha=0.5)
    history.add(True, 100.0)
    history.add(True, 200.0)
    rtt_before = history.rtt_ewma.value
    success_before = history.success_ewma.value
    assert rtt_before == 150.0
    assert success_before == 1.0

    history.add(False, error="timeout")
    assert history.rtt_ewma.value == rtt_before
    assert history.success_ewma.value == 0.5


def test_measurement_reports_counts_and_recent_rtts() -> None:
    history = ProbeHistory(history_size=5, alpha=0.5)
    history.add(True, 10.0, "2026-01-01T00:00:00.000Z")
    history.add(True, 20.0, "2026-01-01T00:00:01.000Z")
    history.add(False, error="boom", timestamp_utc="2026-01-01T00:00:02.000Z")
    measurement = history.measurement("eth0", available=False, last_error="boom")
    assert measurement.path_id == "eth0"
    assert measurement.available is False
    assert measurement.sample_count == 3
    assert measurement.success_count == 2
    assert measurement.failure_count == 1
    assert measurement.ewma_rtt_ms == 15.0
    assert measurement.recent_rtt_ms == [10.0, 20.0]
    assert measurement.last_error == "boom"


def test_reconfigure_retains_recent_samples_and_replays_ewma() -> None:
    history = ProbeHistory(history_size=5, alpha=0.5)
    for rtt in (10.0, 20.0, 30.0, 40.0):
        history.add(True, rtt)
    history.reconfigure(history_size=2, alpha=1.0)
    assert history.sample_count == 2
    assert history.rtt_ewma.value == 40.0
    assert history.success_ewma.value == 1.0


def test_invalid_history_size_is_rejected() -> None:
    with pytest.raises(ValueError):
        ProbeHistory(history_size=0)
    with pytest.raises(ValueError):
        EWMA(alpha=0.0)
    with pytest.raises(ValueError):
        EWMA(alpha=1.5)
