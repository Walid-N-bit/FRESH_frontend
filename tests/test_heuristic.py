from __future__ import annotations

import math

import pytest

from shared.schemas import Decision, HeuristicConfig, PathMeasurement
from fresh.heuristic import FreshHeuristic


def measurement(
    path_id: str,
    *,
    rtt: float | None = 100.0,
    success: float = 1.0,
    available: bool = True,
    samples: int = 10,
) -> PathMeasurement:
    return PathMeasurement(
        path_id=path_id,
        available=available,
        ewma_rtt_ms=rtt,
        success_probability=success,
        sample_count=samples,
        success_count=samples,
        failure_count=0,
        last_probe_utc="2026-01-01T00:00:00.000Z",
        last_rtt_ms=rtt,
    )


def test_on_time_probability_uses_half_rtt_exponential_model() -> None:
    value = FreshHeuristic.on_time_probability(200.0, 100.0)
    assert value == pytest.approx(1.0 - math.exp(-200.0 / 50.0), rel=1e-9)
    assert FreshHeuristic.on_time_probability(0.0, 100.0) == 0.0
    assert FreshHeuristic.on_time_probability(100.0, None) == 0.0
    assert FreshHeuristic.on_time_probability(1_000_000.0, 1.0) == pytest.approx(1.0)


def test_no_measurements_results_in_drop() -> None:
    result = FreshHeuristic.evaluate([], 100.0, HeuristicConfig())
    assert result.decision == Decision.DROP
    assert result.selected_path_ids == []
    assert "no path" in result.reason.lower()


def test_expired_deadline_results_in_drop() -> None:
    result = FreshHeuristic.evaluate([measurement("a")], 0.0, HeuristicConfig())
    assert result.decision == Decision.DROP
    assert "deadline" in result.reason.lower()


def test_single_good_path_is_sent() -> None:
    config = HeuristicConfig(drop_threshold=0.1, marginal_gain_threshold=0.5)
    result = FreshHeuristic.evaluate([measurement("a")], 200.0, config)
    assert result.decision == Decision.SEND
    assert result.selected_path_ids == ["a"]
    assert result.combined_probability == pytest.approx(1.0 - math.exp(-4.0))


def test_low_probability_path_is_dropped() -> None:
    config = HeuristicConfig(drop_threshold=0.1)
    low = measurement("slow", rtt=10_000.0, success=0.05)
    result = FreshHeuristic.evaluate([low], 10.0, config)
    assert result.decision == Decision.DROP
    assert "drop threshold" in result.reason.lower()


def test_unavailable_path_is_ignored() -> None:
    config = HeuristicConfig(drop_threshold=0.01)
    unavailable = measurement("down", available=False)
    result = FreshHeuristic.evaluate([unavailable], 200.0, config)
    assert result.decision == Decision.DROP
    assert result.estimates[0].delivery_probability == 0.0


def test_insufficient_history_is_ignored() -> None:
    config = HeuristicConfig(min_samples=5, drop_threshold=0.01)
    thin = measurement("thin", samples=2)
    result = FreshHeuristic.evaluate([thin], 200.0, config)
    assert result.decision == Decision.DROP


def test_replication_uses_marginal_probability_gain() -> None:
    config = HeuristicConfig(
        drop_threshold=0.01,
        marginal_gain_threshold=0.01,
    )
    best = measurement("best", rtt=10.0, success=1.0)
    second = measurement("second", rtt=100.0, success=1.0)
    result = FreshHeuristic.evaluate([best, second], 10.0, config)
    assert result.decision == Decision.REPLICATE
    assert result.selected_path_ids[0] == "best"
    assert set(result.selected_path_ids) == {"best", "second"}
    assert result.combined_probability > result.estimates[0].delivery_probability


def test_high_marginal_threshold_prevents_replication() -> None:
    config = HeuristicConfig(drop_threshold=0.01, marginal_gain_threshold=0.5)
    best = measurement("best", rtt=10.0, success=1.0)
    second = measurement("second", rtt=100.0, success=1.0)
    result = FreshHeuristic.evaluate([best, second], 200.0, config)
    assert result.decision == Decision.SEND
    assert result.selected_path_ids == ["best"]


def test_three_path_selection_and_ordering() -> None:
    config = HeuristicConfig(drop_threshold=0.01, marginal_gain_threshold=0.0001)
    measurements = [
        measurement("c", rtt=100.0, success=1.0),
        measurement("a", rtt=10.0, success=1.0),
        measurement("b", rtt=20.0, success=1.0),
    ]
    result = FreshHeuristic.evaluate(measurements, 20.0, config)
    assert result.decision == Decision.REPLICATE
    assert result.selected_path_ids[0] == "a"
    assert result.selected_path_ids == ["a", "b", "c"]
    # Probability that at least one independent copy arrives.
    expected = 1.0
    for estimate in result.estimates[:3]:
        expected *= 1.0 - estimate.delivery_probability
    assert result.combined_probability == pytest.approx(1.0 - expected)


def test_estimates_are_sorted_by_delivery_probability() -> None:
    config = HeuristicConfig(drop_threshold=0.0)
    measurements = [
        measurement("slow", rtt=500.0),
        measurement("fast", rtt=10.0),
        measurement("mid", rtt=100.0),
    ]
    result = FreshHeuristic.evaluate(measurements, 200.0, config)
    probabilities = [estimate.delivery_probability for estimate in result.estimates]
    assert probabilities == sorted(probabilities, reverse=True)
    assert result.estimates[0].path_id == "fast"
    assert result.best_probability == probabilities[0]
    assert result.history_sizes == {"slow": 10, "fast": 10, "mid": 10}


def test_candidate_gains_are_reported_for_rejected_paths() -> None:
    config = HeuristicConfig(drop_threshold=0.01, marginal_gain_threshold=0.9)
    best = measurement("best", rtt=10.0, success=1.0)
    second = measurement("second", rtt=40.0, success=1.0)
    result = FreshHeuristic.evaluate([best, second], 20.0, config)
    assert result.decision == Decision.SEND
    assert "second" in result.candidate_gains
    assert result.candidate_gains["second"] > 0.0


def test_zero_marginal_threshold_does_not_select_dead_paths() -> None:
    config = HeuristicConfig(drop_threshold=0.01, marginal_gain_threshold=0.0)
    result = FreshHeuristic.evaluate(
        [measurement("live"), measurement("dead", rtt=None, success=0.0)],
        200.0,
        config,
    )
    assert result.selected_path_ids == ["live"]
    assert result.decision == Decision.SEND
