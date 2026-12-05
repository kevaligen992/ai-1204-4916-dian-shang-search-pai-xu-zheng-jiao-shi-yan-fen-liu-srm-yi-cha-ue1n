"""Public contracts for SRM chi-square detection and numerically stable statistics (M5)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class SrmVariantDrift:
    """Observed vs expected traffic share diagnostic for a single variant."""

    variant_id: str
    observed_count: int
    expected_count: float
    expected_ratio: float
    observed_ratio: float
    relative_drift: float
    chi2_component: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "variant_id": self.variant_id,
            "observed_count": self.observed_count,
            "expected_count": round(self.expected_count, 4),
            "expected_ratio": round(self.expected_ratio, 6),
            "observed_ratio": round(self.observed_ratio, 6),
            "relative_drift": round(self.relative_drift, 6),
            "chi2_component": round(self.chi2_component, 6),
        }


@dataclass(frozen=True)
class SrmCheckReport:
    """Result of Pearson chi-square Sample Ratio Mismatch (SRM) audit for one layer."""

    check_id: str
    layer_id: str
    check_ts: int
    total_exposures: int
    degrees_of_freedom: int
    chi2_stat: float
    p_value: float
    alpha_threshold: float
    max_relative_drift: float
    is_srm_breach: bool
    status: str
    variant_drifts: tuple[SrmVariantDrift, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "check_id": self.check_id,
            "layer_id": self.layer_id,
            "check_ts": self.check_ts,
            "total_exposures": self.total_exposures,
            "degrees_of_freedom": self.degrees_of_freedom,
            "chi2_stat": round(self.chi2_stat, 6),
            "p_value": self.p_value,
            "alpha_threshold": self.alpha_threshold,
            "max_relative_drift": round(self.max_relative_drift, 6),
            "is_srm_breach": self.is_srm_breach,
            "status": self.status,
            "variant_drifts": [item.to_dict() for item in self.variant_drifts],
        }


@dataclass(frozen=True)
class WelfordStats:
    """Numerically stable online mean and variance computed via Welford recurrence."""

    count: int
    mean: float
    variance: float
    std_dev: float
    m2: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "count": self.count,
            "mean": self.mean,
            "variance": self.variance,
            "std_dev": self.std_dev,
            "m2": self.m2,
        }


@dataclass(frozen=True)
class MetricEffectResult:
    """Two-sample Welch/Z comparison backed by Welford variance."""

    control_stats: WelfordStats
    treatment_stats: WelfordStats
    mean_delta: float
    standard_error: float
    welch_z_stat: float
    two_sided_p_value: float
    cohens_d: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "control_stats": self.control_stats.to_dict(),
            "treatment_stats": self.treatment_stats.to_dict(),
            "mean_delta": self.mean_delta,
            "standard_error": self.standard_error,
            "welch_z_stat": self.welch_z_stat,
            "two_sided_p_value": self.two_sided_p_value,
            "cohens_d": self.cohens_d,
        }


@dataclass(frozen=True)
class LogOddsPosteriorResult:
    """Overflow-safe LogSumExp normalization and posterior weights for extreme log-odds."""

    log_normalizer: float
    posterior_probs: dict[str, float]
    sigmoid_probs: dict[str, float]
    log_sigmoid_values: dict[str, float]
    max_input_log_odds: float
    min_input_log_odds: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "log_normalizer": self.log_normalizer,
            "posterior_probs": dict(self.posterior_probs),
            "sigmoid_probs": dict(self.sigmoid_probs),
            "log_sigmoid_values": dict(self.log_sigmoid_values),
            "max_input_log_odds": self.max_input_log_odds,
            "min_input_log_odds": self.min_input_log_odds,
        }
