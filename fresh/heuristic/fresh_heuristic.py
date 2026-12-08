"""The FRESH heuristic.

Mathematical model
------------------
For path ``i`` the maintained statistics are:

* ``s_i`` – EWMA of binary probe success, an estimate of the probability that
  the next transmission attempt succeeds on path ``i``.
* ``e_i`` – EWMA of successful probe RTTs in milliseconds.

Assuming the one-way delivery delay on a successful path is exponentially
distributed with mean ``d_i = e_i / 2`` (RTT is a round-trip estimate), the
conditional probability that a payload generated now arrives before its
deadline is

    q_i(T) = 1 - exp(-T / d_i)

where ``T`` is the remaining useful lifetime in milliseconds.  The estimated
timely-delivery probability of the path is

    p_i(T) = s_i * q_i(T)

The path with the largest ``p_i`` is the best path.  If ``max p_i`` is below
``drop_threshold`` the update is DROPped.  Otherwise the best path is selected
and additional paths are added greedily in decreasing ``p_i`` order.  After
selecting a set ``S``, the probability that at least one copy arrives is

    P(S) = 1 - prod_{i in S} (1 - p_i)

Adding path ``j`` has marginal gain ``(1 - P(S)) * p_j``.  A path is added only
when its marginal gain is at least ``marginal_gain_threshold``.  The decision is
SEND for one selected path and REPLICATE for more than one.

Notes
-----
* Probe failures remain in the history and lower ``s_i``; they do not update
  ``e_i``.  This is the finalised treatment of failed probes in the EWMA.
* A path needs at least ``min_samples`` probe observations to be considered.
* The model estimates timely delivery from RTT.  RTT is *not* treated as a
  measured one-way delay; the factor 1/2 is an explicit modelling assumption.
* All calculations use the remaining lifetime supplied by the scheduler, so
  the same code covers updates generated with different deadlines.
"""

from __future__ import annotations

import math
from collections.abc import Iterable

from shared.schemas import Decision, HeuristicConfig, HeuristicResult, PathEstimate, PathMeasurement


class FreshHeuristic:
    """Stateless implementation of the FRESH decision procedure."""

    @staticmethod
    def on_time_probability(remaining_lifetime_ms: float, ewma_rtt_ms: float | None) -> float:
        if remaining_lifetime_ms <= 0.0 or ewma_rtt_ms is None:
            return 0.0
        mean_one_way_ms = max(float(ewma_rtt_ms) / 2.0, 1e-6)
        # 1 - exp(-T / d), computed via expm1 for numerical stability.
        q = -math.expm1(-float(remaining_lifetime_ms) / mean_one_way_ms)
        return max(0.0, min(1.0, q))

    @classmethod
    def estimate_path(
        cls, measurement: PathMeasurement, remaining_lifetime_ms: float, config: HeuristicConfig
    ) -> PathEstimate:
        enough_history = measurement.sample_count >= config.min_samples
        success_probability = (
            max(0.0, min(1.0, measurement.success_probability)) if enough_history else 0.0
        )
        on_time = cls.on_time_probability(remaining_lifetime_ms, measurement.ewma_rtt_ms)
        delivery = success_probability * on_time
        if not measurement.available:
            delivery = 0.0
        return PathEstimate(
            path_id=measurement.path_id,
            success_probability=success_probability,
            on_time_probability=on_time,
            delivery_probability=max(0.0, min(1.0, delivery)),
            ewma_rtt_ms=measurement.ewma_rtt_ms,
            sample_count=measurement.sample_count,
        )

    @classmethod
    def evaluate(
        cls,
        measurements: Iterable[PathMeasurement] | dict[str, PathMeasurement],
        remaining_lifetime_ms: float,
        config: HeuristicConfig,
    ) -> HeuristicResult:
        values = list(measurements.values()) if isinstance(measurements, dict) else list(measurements)
        estimates = [cls.estimate_path(m, remaining_lifetime_ms, config) for m in values]
        estimates.sort(key=lambda e: e.delivery_probability, reverse=True)

        base = HeuristicResult(
            decision=Decision.DROP,
            selected_path_ids=[],
            estimates=estimates,
            combined_probability=0.0,
            remaining_lifetime_ms=float(remaining_lifetime_ms),
            reason="",
            drop_threshold=config.drop_threshold,
            marginal_gain_threshold=config.marginal_gain_threshold,
            history_sizes={e.path_id: e.sample_count for e in estimates},
        )

        if remaining_lifetime_ms <= 0.0:
            base.reason = "update deadline has already expired"
            return base

        candidates = [e for e in estimates if e.delivery_probability > 0.0]
        if not candidates:
            base.reason = "no path has a positive timely-delivery probability"
            return base

        best = candidates[0]
        base.best_probability = best.delivery_probability
        if best.delivery_probability < config.drop_threshold:
            base.reason = (
                f"best path {best.path_id} has p={best.delivery_probability:.4f} "
                f"below drop threshold {config.drop_threshold:.4f}"
            )
            return base

        selected = [best]
        combined = best.delivery_probability
        undelivered = max(0.0, 1.0 - combined)

        for estimate in candidates[1:]:
            marginal_gain = undelivered * estimate.delivery_probability
            base.candidate_gains[estimate.path_id] = marginal_gain
            if estimate.delivery_probability > 0.0 and marginal_gain >= config.marginal_gain_threshold:
                selected.append(estimate)
                combined += marginal_gain
                undelivered = max(0.0, 1.0 - combined)

        decision = Decision.SEND if len(selected) == 1 else Decision.REPLICATE
        reason = (
            f"selected {len(selected)} path(s); best {best.path_id} "
            f"p={best.delivery_probability:.4f}"
        )
        return HeuristicResult(
            decision=decision,
            selected_path_ids=[e.path_id for e in selected],
            estimates=estimates,
            combined_probability=max(0.0, min(1.0, combined)),
            remaining_lifetime_ms=float(remaining_lifetime_ms),
            reason=reason,
            drop_threshold=config.drop_threshold,
            marginal_gain_threshold=config.marginal_gain_threshold,
            best_probability=best.delivery_probability,
            candidate_gains=base.candidate_gains,
            history_sizes=base.history_sizes,
        )
