"""Public contracts for cross-module search experiment ledger and conservation audits (M7)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class LayerConservationSummary:
    """Traffic conservation reconciliation breakdown for one orthogonal experiment layer."""

    layer_id: str
    control_variant_id: str
    total_decisions: int
    crowd_matched_decisions: int
    crowd_unmatched_decisions: int
    forced_control_fallbacks: int
    cache_hit_decisions: int
    variant_counts: dict[str, int]
    srm_checks_recorded: int
    srm_breaches_recorded: int
    breaker_transitions_recorded: int
    conserved: bool
    anomalies: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer_id": self.layer_id,
            "control_variant_id": self.control_variant_id,
            "total_decisions": self.total_decisions,
            "crowd_matched_decisions": self.crowd_matched_decisions,
            "crowd_unmatched_decisions": self.crowd_unmatched_decisions,
            "forced_control_fallbacks": self.forced_control_fallbacks,
            "cache_hit_decisions": self.cache_hit_decisions,
            "variant_counts": dict(self.variant_counts),
            "srm_checks_recorded": self.srm_checks_recorded,
            "srm_breaches_recorded": self.srm_breaches_recorded,
            "breaker_transitions_recorded": self.breaker_transitions_recorded,
            "conserved": self.conserved,
            "anomalies": list(self.anomalies),
        }


@dataclass(frozen=True)
class ReconciliationReport:
    """Full cross-layer traffic conservation and audit ledger reconciliation report."""

    run_id: str
    created_ts: int
    total_unique_requests: int
    total_decisions: int
    conserved: bool
    layer_summaries: tuple[LayerConservationSummary, ...]
    attribution_checks: dict[str, dict[str, Any]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "created_ts": self.created_ts,
            "total_unique_requests": self.total_unique_requests,
            "total_decisions": self.total_decisions,
            "conserved": self.conserved,
            "layer_summaries": [item.to_dict() for item in self.layer_summaries],
            "attribution_checks": dict(self.attribution_checks),
        }


@dataclass(frozen=True)
class LedgerSnapshotSummary:
    """High-level table counts persisted across the SQLite WAL experiment ledger."""

    assignment_rows: int
    unique_requests: int
    srm_audit_rows: int
    breaker_transition_rows: int
    reconciliation_run_rows: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "assignment_rows": self.assignment_rows,
            "unique_requests": self.unique_requests,
            "srm_audit_rows": self.srm_audit_rows,
            "breaker_transition_rows": self.breaker_transition_rows,
            "reconciliation_run_rows": self.reconciliation_run_rows,
        }


@dataclass(frozen=True)
class LedgerExportResult:
    """Metadata returned after atomically exporting a reconciliation ledger to JSON."""

    export_path: str
    bytes_written: int
    sha256_digest: str
    run_id: str
    conserved: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "export_path": self.export_path,
            "bytes_written": self.bytes_written,
            "sha256_digest": self.sha256_digest,
            "run_id": self.run_id,
            "conserved": self.conserved,
        }
