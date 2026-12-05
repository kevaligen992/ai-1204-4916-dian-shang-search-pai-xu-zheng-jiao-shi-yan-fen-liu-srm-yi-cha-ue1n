"""Public contracts for orthogonal multi-layer hash assignment and cache telemetry (M2)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class LayerAssignmentDecision:
    """Deterministic routing decision for one search request on one orthogonal layer."""

    decision_id: str
    request_id: str
    user_id: str
    layer_id: str
    experiment_id: str
    variant_id: str
    rank_profile: str
    bucket_slot: int
    layer_version: int
    breaker_epoch: int
    forced_control_fallback: bool
    crowd_matched: bool
    cache_hit: bool
    reason: str
    catalog_digest: str
    breaker_digest: str
    decided_ts: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "decision_id": self.decision_id,
            "request_id": self.request_id,
            "user_id": self.user_id,
            "layer_id": self.layer_id,
            "experiment_id": self.experiment_id,
            "variant_id": self.variant_id,
            "rank_profile": self.rank_profile,
            "bucket_slot": self.bucket_slot,
            "layer_version": self.layer_version,
            "breaker_epoch": self.breaker_epoch,
            "forced_control_fallback": self.forced_control_fallback,
            "crowd_matched": self.crowd_matched,
            "cache_hit": self.cache_hit,
            "reason": self.reason,
            "catalog_digest": self.catalog_digest,
            "breaker_digest": self.breaker_digest,
            "decided_ts": self.decided_ts,
        }


@dataclass(frozen=True)
class AssignmentEnvelope:
    """Multi-layer orthogonal routing envelope produced for a single search request."""

    request_id: str
    user_id: str
    request_ts: int
    catalog_digest: str
    breaker_digest: str
    decisions: tuple[LayerAssignmentDecision, ...]

    def variant_by_layer(self) -> dict[str, str]:
        return {item.layer_id: item.variant_id for item in self.decisions}

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "user_id": self.user_id,
            "request_ts": self.request_ts,
            "catalog_digest": self.catalog_digest,
            "breaker_digest": self.breaker_digest,
            "layer_variants": self.variant_by_layer(),
            "decisions": [item.to_dict() for item in self.decisions],
        }


@dataclass(frozen=True)
class RoutingCacheStats:
    """Observability counters proving config/breaker fingerprint cache invalidation."""

    active_fingerprint: str
    entries: int
    hits: int
    misses: int
    invalidations: int
    evictions: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "active_fingerprint": self.active_fingerprint,
            "entries": self.entries,
            "hits": self.hits,
            "misses": self.misses,
            "invalidations": self.invalidations,
            "evictions": self.evictions,
        }


@dataclass(frozen=True)
class OrthogonalityAuditResult:
    """Joint distribution cross-tabulation auditing independence between two experiment layers."""

    layer_a: str
    layer_b: str
    sample_size: int
    joint_counts: dict[str, dict[str, int]]
    max_cell_deviation: float
    is_orthogonal: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer_a": self.layer_a,
            "layer_b": self.layer_b,
            "sample_size": self.sample_size,
            "joint_counts": self.joint_counts,
            "max_cell_deviation": round(self.max_cell_deviation, 6),
            "is_orthogonal": self.is_orthogonal,
        }
