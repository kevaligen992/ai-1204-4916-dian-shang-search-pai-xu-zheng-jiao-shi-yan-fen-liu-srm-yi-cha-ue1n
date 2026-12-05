"""Public contracts for the search ranking experiment closeout (结案) entry (M7)."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class ClosureDecision(str, Enum):
    """Go-live verdict rendered at a closeout entry before every attribution window matures."""

    PENDING = "PENDING"
    RELEASE = "RELEASE"
    ROLLBACK = "ROLLBACK"


@dataclass(frozen=True)
class MaturedBucketMetric:
    """Per-variant metric recomputed only from exposures whose attribution window is mature."""

    variant_id: str
    mature_exposures: int
    immature_exposures: int
    mature_conversions: int
    total_gmv: float
    mature_cvr: float
    smoothed_cvr: float
    wilson_ci_low: float
    wilson_ci_high: float
    relative_lift_vs_control: float | None = None
    degraded_zero_positive: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "variant_id": self.variant_id,
            "mature_exposures": self.mature_exposures,
            "immature_exposures": self.immature_exposures,
            "mature_conversions": self.mature_conversions,
            "total_gmv": round(self.total_gmv, 4),
            "mature_cvr": round(self.mature_cvr, 6),
            "smoothed_cvr": round(self.smoothed_cvr, 6),
            "wilson_ci_low": round(self.wilson_ci_low, 6),
            "wilson_ci_high": round(self.wilson_ci_high, 6),
            "relative_lift_vs_control": (
                round(self.relative_lift_vs_control, 6)
                if self.relative_lift_vs_control is not None
                else None
            ),
            "degraded_zero_positive": self.degraded_zero_positive,
        }


@dataclass(frozen=True)
class ClosureMaturitySummary:
    """Maturity partition of the experiment at verdict time, guarding against zero-conversion bias."""

    cutoff_ts: int
    attribution_window_sec: int
    total_exposures: int
    mature_exposures: int
    immature_exposures: int
    all_windows_mature: bool
    mature_variants: tuple[str, ...]
    excluded_immature_variants: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "cutoff_ts": self.cutoff_ts,
            "attribution_window_sec": self.attribution_window_sec,
            "total_exposures": self.total_exposures,
            "mature_exposures": self.mature_exposures,
            "immature_exposures": self.immature_exposures,
            "all_windows_mature": self.all_windows_mature,
            "mature_variants": list(self.mature_variants),
            "excluded_immature_variants": list(self.excluded_immature_variants),
        }


@dataclass(frozen=True)
class ClosureReceipt:
    """Reviewable, immutable closeout receipt keyed by a unique closure number (结案号)."""

    closure_id: str
    layer_id: str
    experiment_id: str
    control_variant_id: str
    decision: ClosureDecision
    decided_ts: int
    cutoff_ts: int
    attribution_window_sec: int
    min_mature_exposures_per_variant: int
    release_min_relative_lift: float
    release_min_wilson_lower_bound: float
    breaker_epoch_at_decision: int
    breaker_state_at_decision: str
    reason_codes: tuple[str, ...]
    maturity: ClosureMaturitySummary
    bucket_metrics: tuple[MaturedBucketMetric, ...]
    evidence_digest: str
    late_conversion_recomputed: int = 0
    current_decision: ClosureDecision | None = None
    revisions: tuple["ClosureRevision", ...] = field(default_factory=tuple)

    @property
    def effective_decision(self) -> ClosureDecision:
        """The operative verdict: a rollback re-judgement supersedes the original verdict."""
        return self.current_decision or self.decision

    @property
    def is_rolled_back(self) -> bool:
        return self.current_decision == ClosureDecision.ROLLBACK

    def to_dict(self) -> dict[str, Any]:
        return {
            "closure_id": self.closure_id,
            "layer_id": self.layer_id,
            "experiment_id": self.experiment_id,
            "control_variant_id": self.control_variant_id,
            "decision": self.decision.value,
            "current_decision": self.current_decision.value if self.current_decision else None,
            "effective_decision": self.effective_decision.value,
            "is_rolled_back": self.is_rolled_back,
            "decided_ts": self.decided_ts,
            "cutoff_ts": self.cutoff_ts,
            "attribution_window_sec": self.attribution_window_sec,
            "min_mature_exposures_per_variant": self.min_mature_exposures_per_variant,
            "release_min_relative_lift": self.release_min_relative_lift,
            "release_min_wilson_lower_bound": self.release_min_wilson_lower_bound,
            "breaker_epoch_at_decision": self.breaker_epoch_at_decision,
            "breaker_state_at_decision": self.breaker_state_at_decision,
            "reason_codes": list(self.reason_codes),
            "late_conversion_recomputed": self.late_conversion_recomputed,
            "evidence_digest": self.evidence_digest,
            "maturity": self.maturity.to_dict(),
            "bucket_metrics": [item.to_dict() for item in self.bucket_metrics],
            "revisions": [item.to_dict() for item in self.revisions],
        }


@dataclass(frozen=True)
class ClosureRevision:
    """Append-only audit trail entry; the original receipt evidence stays immutable on rollback."""

    revision_id: int
    closure_id: str
    from_decision: ClosureDecision
    to_decision: ClosureDecision
    breaker_epoch: int
    breaker_state: str
    reason: str
    revised_ts: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "revision_id": self.revision_id,
            "closure_id": self.closure_id,
            "from_decision": self.from_decision.value,
            "to_decision": self.to_decision.value,
            "breaker_epoch": self.breaker_epoch,
            "breaker_state": self.breaker_state,
            "reason": self.reason,
            "revised_ts": self.revised_ts,
        }
