"""Service facade for SRM chi-square detection and numerically stable diagnostics (M5)."""

from __future__ import annotations

import time
import uuid

from search_ab_sentinel.core import PolicyConfig
from search_ab_sentinel.exposure_attribution.contracts import AttributionReport

from .chi2_detector import (
    compute_welch_effect,
    compute_welford_stats,
    evaluate_srm_chi2,
    normalize_extreme_log_odds,
    stable_log_sigmoid,
    stable_logsumexp,
    stable_sigmoid,
)
from .contracts import (
    LogOddsPosteriorResult,
    MetricEffectResult,
    SrmCheckReport,
    WelfordStats,
)


class SrmChi2WatchdogService:
    """High-level service running SRM checks, Welford metric tests, and LogSumExp odds normalization."""

    def __init__(self, policy: PolicyConfig | None = None) -> None:
        self._policy = policy or PolicyConfig()

    def check_srm(
        self,
        layer_id: str,
        expected_weights_bps: dict[str, int],
        observed_counts: dict[str, int],
        check_ts: int | None = None,
        alpha_threshold: float | None = None,
        min_total_exposures: int | None = None,
        check_id: str | None = None,
    ) -> SrmCheckReport:
        ts = int(check_ts if check_ts is not None else time.time())
        cid = check_id or f"srm_{layer_id}_{ts}_{uuid.uuid4().hex[:8]}"
        alpha = (
            alpha_threshold
            if alpha_threshold is not None
            else self._policy.srm_alpha_threshold
        )
        min_exp = (
            min_total_exposures
            if min_total_exposures is not None
            else self._policy.srm_min_total_exposures
        )
        return evaluate_srm_chi2(
            check_id=cid,
            layer_id=layer_id,
            expected_weights_bps=expected_weights_bps,
            observed_counts=observed_counts,
            check_ts=ts,
            alpha_threshold=alpha,
            min_total_exposures=min_exp,
        )

    def check_srm_from_attribution(
        self,
        report: AttributionReport,
        expected_weights_bps: dict[str, int],
        check_ts: int | None = None,
        alpha_threshold: float | None = None,
        min_total_exposures: int | None = None,
    ) -> SrmCheckReport:
        """Consume an AttributionReport directly and evaluate SRM health for its layer."""
        return self.check_srm(
            layer_id=report.layer_id,
            expected_weights_bps=expected_weights_bps,
            observed_counts=report.exposure_counts,
            check_ts=check_ts,
            alpha_threshold=alpha_threshold,
            min_total_exposures=min_total_exposures,
        )

    def summarize_metric_welford(self, values: list[float], ddof: int = 1) -> WelfordStats:
        return compute_welford_stats(values, ddof=ddof)

    def evaluate_metric_effect(
        self,
        control_values: list[float],
        treatment_values: list[float],
    ) -> MetricEffectResult:
        return compute_welch_effect(control_values, treatment_values)

    def evaluate_log_odds_posterior(
        self,
        log_odds_by_variant: dict[str, float],
    ) -> LogOddsPosteriorResult:
        return normalize_extreme_log_odds(log_odds_by_variant)

    def logsumexp(self, values: list[float]) -> float:
        return stable_logsumexp(values)

    def sigmoid_pair(self, x: float) -> tuple[float, float]:
        return (stable_sigmoid(x), stable_log_sigmoid(x))
