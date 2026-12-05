"""Public contracts for search exposure-to-conversion attribution (M4)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class ExposureRecord:
    """Single search experiment exposure event observed for a user and layer."""

    exposure_id: str
    request_id: str
    user_id: str
    layer_id: str
    variant_id: str
    exposure_ts: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "exposure_id": self.exposure_id,
            "request_id": self.request_id,
            "user_id": self.user_id,
            "layer_id": self.layer_id,
            "variant_id": self.variant_id,
            "exposure_ts": self.exposure_ts,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ExposureRecord":
        return cls(
            exposure_id=str(raw["exposure_id"]),
            request_id=str(raw["request_id"]),
            user_id=str(raw["user_id"]),
            layer_id=str(raw["layer_id"]),
            variant_id=str(raw["variant_id"]),
            exposure_ts=int(raw["exposure_ts"]),
        )


@dataclass(frozen=True)
class ConversionEvent:
    """Downstream click or purchase event to be attributed to prior search exposures."""

    event_id: str
    user_id: str
    request_id: str | None
    event_type: str
    event_ts: int
    gmv: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "user_id": self.user_id,
            "request_id": self.request_id,
            "event_type": self.event_type,
            "event_ts": self.event_ts,
            "gmv": self.gmv,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ConversionEvent":
        req_id = raw.get("request_id")
        return cls(
            event_id=str(raw["event_id"]),
            user_id=str(raw["user_id"]),
            request_id=str(req_id) if req_id is not None else None,
            event_type=str(raw.get("event_type", "order")),
            event_ts=int(raw["event_ts"]),
            gmv=float(raw.get("gmv", 0.0)),
        )


@dataclass(frozen=True)
class AttributedConversion:
    """Causally valid conversion event linked to a preceding exposure."""

    event_id: str
    exposure_id: str
    layer_id: str
    variant_id: str
    user_id: str
    event_type: str
    lag_sec: int
    gmv: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "exposure_id": self.exposure_id,
            "layer_id": self.layer_id,
            "variant_id": self.variant_id,
            "user_id": self.user_id,
            "event_type": self.event_type,
            "lag_sec": self.lag_sec,
            "gmv": self.gmv,
        }


@dataclass(frozen=True)
class RejectedConversion:
    """Conversion rejected by anti-leakage, expiry, orphan, or duplicate guards."""

    event_id: str
    user_id: str
    event_ts: int
    reason: str
    reference_exposure_ts: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "user_id": self.user_id,
            "event_ts": self.event_ts,
            "reason": self.reason,
            "reference_exposure_ts": self.reference_exposure_ts,
        }


@dataclass(frozen=True)
class BucketMetricSummary:
    """Safe per-variant conversion and revenue summary resilient to zero positives."""

    variant_id: str
    exposures: int
    conversions: int
    total_gmv: float
    raw_cvr: float
    smoothed_cvr: float
    wilson_ci_low: float
    wilson_ci_high: float
    avg_gmv_per_exposure: float
    avg_order_value: float
    degraded_zero_positive: bool
    relative_lift_vs_control: float | None = None
    lift_status: str = "baseline"

    def to_dict(self) -> dict[str, Any]:
        return {
            "variant_id": self.variant_id,
            "exposures": self.exposures,
            "conversions": self.conversions,
            "total_gmv": round(self.total_gmv, 4),
            "raw_cvr": round(self.raw_cvr, 6),
            "smoothed_cvr": round(self.smoothed_cvr, 6),
            "wilson_ci_low": round(self.wilson_ci_low, 6),
            "wilson_ci_high": round(self.wilson_ci_high, 6),
            "avg_gmv_per_exposure": round(self.avg_gmv_per_exposure, 4),
            "avg_order_value": round(self.avg_order_value, 4),
            "degraded_zero_positive": self.degraded_zero_positive,
            "relative_lift_vs_control": (
                round(self.relative_lift_vs_control, 6)
                if self.relative_lift_vs_control is not None
                else None
            ),
            "lift_status": self.lift_status,
        }


@dataclass(frozen=True)
class AttributionReport:
    """Layer-level attribution result including bucket summaries and quarantine audit."""

    layer_id: str
    control_variant_id: str
    attribution_window_sec: int
    total_exposures: int
    total_attributed: int
    total_rejected: int
    rejected_future_leakage: int
    rejected_window_expired: int
    exposure_counts: dict[str, int]
    bucket_metrics: tuple[BucketMetricSummary, ...]
    attributed_events: tuple[AttributedConversion, ...] = field(default_factory=tuple)
    rejected_events: tuple[RejectedConversion, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer_id": self.layer_id,
            "control_variant_id": self.control_variant_id,
            "attribution_window_sec": self.attribution_window_sec,
            "total_exposures": self.total_exposures,
            "total_attributed": self.total_attributed,
            "total_rejected": self.total_rejected,
            "rejected_future_leakage": self.rejected_future_leakage,
            "rejected_window_expired": self.rejected_window_expired,
            "exposure_counts": dict(self.exposure_counts),
            "bucket_metrics": [m.to_dict() for m in self.bucket_metrics],
            "attributed_events": [e.to_dict() for e in self.attributed_events],
            "rejected_events": [r.to_dict() for r in self.rejected_events],
        }
