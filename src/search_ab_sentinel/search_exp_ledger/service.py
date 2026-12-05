"""Service facade for cross-module ledger persistence, reconciliation, and export (M7)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from search_ab_sentinel.core import AbStateDB, PolicyConfig
from search_ab_sentinel.exp_layer_catalog.contracts import LayerConfig
from search_ab_sentinel.exposure_attribution.contracts import AttributionReport
from search_ab_sentinel.salt_hash_assigner.contracts import (
    AssignmentEnvelope,
    LayerAssignmentDecision,
)
from search_ab_sentinel.srm_chi2_watchdog.contracts import SrmCheckReport

from .contracts import (
    LedgerExportResult,
    LedgerSnapshotSummary,
    ReconciliationReport,
)
from .ledger_reconciler import SearchExpLedgerStore


class SearchExpLedgerService:
    """High-level facade for recording assignment/SRM audits and proving traffic conservation."""

    def __init__(self, db: AbStateDB, policy: PolicyConfig | None = None) -> None:
        self._policy = policy or PolicyConfig()
        self._store = SearchExpLedgerStore(db, policy=self._policy)

    def record_envelope(self, envelope: AssignmentEnvelope) -> int:
        return self._store.record_envelopes([envelope])

    def record_envelopes(self, envelopes: list[AssignmentEnvelope]) -> int:
        return self._store.record_envelopes(envelopes)

    def record_decisions(self, decisions: list[LayerAssignmentDecision]) -> int:
        return self._store.record_decisions(decisions)

    def record_srm_check(self, report: SrmCheckReport) -> bool:
        return self._store.record_srm_check(report)

    def reconcile(
        self,
        layers: tuple[LayerConfig, ...] | list[LayerConfig],
        attribution_reports: list[AttributionReport] | None = None,
        now_ts: int | None = None,
    ) -> ReconciliationReport:
        return self._store.reconcile_conservation(
            layers=layers,
            attribution_reports=attribution_reports,
            now_ts=now_ts,
        )

    def export_reconciliation(
        self,
        report: ReconciliationReport,
        target_path: str | Path,
        extra_context: dict[str, Any] | None = None,
    ) -> LedgerExportResult:
        return self._store.export_report_atomic(
            report=report,
            target_path=target_path,
            extra_context=extra_context,
        )

    def snapshot_counts(self) -> LedgerSnapshotSummary:
        return self._store.snapshot_counts()
