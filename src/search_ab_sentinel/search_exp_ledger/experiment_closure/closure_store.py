"""SQLite WAL persistence for experiment closeout receipts and append-only rollback revisions."""

from __future__ import annotations

import json
from typing import Any

from search_ab_sentinel.auto_circuit_breaker.contracts import BreakerState
from search_ab_sentinel.core import AbStateDB

from .contracts import (
    ClosureDecision,
    ClosureReceipt,
    ClosureRevision,
)


def _row_to_revision(row: Any) -> ClosureRevision:
    return ClosureRevision(
        revision_id=int(row["revision_id"]),
        closure_id=str(row["closure_id"]),
        from_decision=ClosureDecision(str(row["from_decision"])),
        to_decision=ClosureDecision(str(row["to_decision"])),
        breaker_epoch=int(row["breaker_epoch"]),
        breaker_state=str(row["breaker_state"]),
        reason=str(row["reason"]),
        revised_ts=int(row["revised_ts"]),
    )


def _row_to_receipt(row: Any, revisions: tuple[ClosureRevision, ...]) -> ClosureReceipt:
    current_raw = row["current_decision"]
    return ClosureReceipt(
        closure_id=str(row["closure_id"]),
        layer_id=str(row["layer_id"]),
        experiment_id=str(row["experiment_id"]),
        control_variant_id=str(row["control_variant_id"]),
        decision=ClosureDecision(str(row["decision"])),
        current_decision=ClosureDecision(str(current_raw)) if current_raw else None,
        decided_ts=int(row["decided_ts"]),
        cutoff_ts=int(row["cutoff_ts"]),
        attribution_window_sec=int(row["attribution_window_sec"]),
        min_mature_exposures_per_variant=int(row["min_mature_exposures_per_variant"]),
        release_min_relative_lift=float(row["release_min_relative_lift"]),
        release_min_wilson_lower_bound=float(row["release_min_wilson_lower_bound"]),
        breaker_epoch_at_decision=int(row["breaker_epoch_at_decision"]),
        breaker_state_at_decision=str(row["breaker_state_at_decision"]),
        reason_codes=tuple(json.loads(str(row["reason_codes_json"]))),
        late_conversion_recomputed=int(row["late_conversion_recomputed"]),
        evidence_digest=str(row["evidence_digest"]),
        maturity=_maturity_from_json(str(row["maturity_json"])),
        bucket_metrics=_metrics_from_json(str(row["bucket_metrics_json"])),
        revisions=revisions,
    )


def _maturity_from_json(raw: str) -> Any:
    from .contracts import ClosureMaturitySummary

    data = json.loads(raw)
    return ClosureMaturitySummary(
        cutoff_ts=int(data["cutoff_ts"]),
        attribution_window_sec=int(data["attribution_window_sec"]),
        total_exposures=int(data["total_exposures"]),
        mature_exposures=int(data["mature_exposures"]),
        immature_exposures=int(data["immature_exposures"]),
        all_windows_mature=bool(data["all_windows_mature"]),
        mature_variants=tuple(data["mature_variants"]),
        excluded_immature_variants=tuple(data["excluded_immature_variants"]),
    )


def _metrics_from_json(raw: str) -> tuple[Any, ...]:
    from .contracts import MaturedBucketMetric

    items = []
    for data in json.loads(raw):
        items.append(
            MaturedBucketMetric(
                variant_id=str(data["variant_id"]),
                mature_exposures=int(data["mature_exposures"]),
                immature_exposures=int(data["immature_exposures"]),
                mature_conversions=int(data["mature_conversions"]),
                total_gmv=float(data["total_gmv"]),
                mature_cvr=float(data["mature_cvr"]),
                smoothed_cvr=float(data["smoothed_cvr"]),
                wilson_ci_low=float(data["wilson_ci_low"]),
                wilson_ci_high=float(data["wilson_ci_high"]),
                relative_lift_vs_control=(
                    float(data["relative_lift_vs_control"])
                    if data.get("relative_lift_vs_control") is not None
                    else None
                ),
                degraded_zero_positive=bool(data["degraded_zero_positive"]),
            )
        )
    return tuple(items)


class ExperimentClosureStore:
    """Persists closeout receipts idempotently and records breaker-driven rollback re-judgements."""

    def __init__(self, db: AbStateDB) -> None:
        self._db = db

    def get_receipt(self, closure_id: str) -> ClosureReceipt | None:
        with self._db.read_only() as conn:
            row = conn.execute(
                "SELECT * FROM experiment_closure_receipts WHERE closure_id = ?",
                (closure_id,),
            ).fetchone()
            if row is None:
                return None
            revisions = self._load_revisions(conn, closure_id)
        return _row_to_receipt(row, revisions)

    def list_receipts(self, layer_id: str | None = None) -> list[ClosureReceipt]:
        with self._db.read_only() as conn:
            if layer_id:
                rows = conn.execute(
                    "SELECT * FROM experiment_closure_receipts WHERE layer_id = ? "
                    "ORDER BY decided_ts ASC, closure_id ASC",
                    (layer_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM experiment_closure_receipts "
                    "ORDER BY decided_ts ASC, closure_id ASC"
                ).fetchall()
            receipts = [
                _row_to_receipt(row, self._load_revisions(conn, str(row["closure_id"])))
                for row in rows
            ]
        return receipts

    def insert_receipt_if_absent(self, receipt: ClosureReceipt) -> tuple[ClosureReceipt, bool]:
        """Insert a receipt for a new closure number; retry of the same number returns the stored one.

        Returns ``(receipt, created)`` where ``created=False`` signals an idempotent retry that
        did not add a second receipt or a second revision row.
        """
        with self._db.transaction() as conn:
            existing = conn.execute(
                "SELECT closure_id FROM experiment_closure_receipts WHERE closure_id = ?",
                (receipt.closure_id,),
            ).fetchone()
            if existing is not None:
                row = conn.execute(
                    "SELECT * FROM experiment_closure_receipts WHERE closure_id = ?",
                    (receipt.closure_id,),
                ).fetchone()
                revisions = self._load_revisions(conn, receipt.closure_id)
                return _row_to_receipt(row, revisions), False

            conn.execute(
                """
                INSERT INTO experiment_closure_receipts (
                    closure_id, layer_id, experiment_id, control_variant_id,
                    decision, current_decision, decided_ts, cutoff_ts,
                    attribution_window_sec, min_mature_exposures_per_variant,
                    release_min_relative_lift, release_min_wilson_lower_bound,
                    breaker_epoch_at_decision, breaker_state_at_decision,
                    reason_codes_json, late_conversion_recomputed, evidence_digest,
                    maturity_json, bucket_metrics_json, receipt_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    receipt.closure_id,
                    receipt.layer_id,
                    receipt.experiment_id,
                    receipt.control_variant_id,
                    receipt.decision.value,
                    receipt.current_decision.value if receipt.current_decision else None,
                    receipt.decided_ts,
                    receipt.cutoff_ts,
                    receipt.attribution_window_sec,
                    receipt.min_mature_exposures_per_variant,
                    receipt.release_min_relative_lift,
                    receipt.release_min_wilson_lower_bound,
                    receipt.breaker_epoch_at_decision,
                    receipt.breaker_state_at_decision,
                    json.dumps(list(receipt.reason_codes), ensure_ascii=False),
                    receipt.late_conversion_recomputed,
                    receipt.evidence_digest,
                    json.dumps(receipt.maturity.to_dict(), ensure_ascii=False, sort_keys=True),
                    json.dumps([m.to_dict() for m in receipt.bucket_metrics], ensure_ascii=False),
                    json.dumps(receipt.to_dict(), ensure_ascii=False, sort_keys=True),
                ),
            )
        stored = self.get_receipt(receipt.closure_id)
        assert stored is not None
        return stored, True

    def apply_breaker_rollback(
        self,
        closure_id: str,
        reason: str,
        revised_ts: int,
    ) -> tuple[ClosureReceipt, ClosureRevision | None]:
        """Re-judge a RELEASE receipt to ROLLBACK when its layer breaker is TRIPPED.

        The original receipt row keeps its original ``decision`` and evidence; only
        ``current_decision`` moves and an append-only revision row records the change.
        Retrying after the rollback already exists is a no-op (no new revision/receipt).
        """
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM experiment_closure_receipts WHERE closure_id = ?",
                (closure_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"unknown closure_id={closure_id}")

            current_raw = row["current_decision"]
            if current_raw == ClosureDecision.ROLLBACK.value:
                revisions = self._load_revisions(conn, closure_id)
                return _row_to_receipt(row, revisions), None

            breaker_row = conn.execute(
                "SELECT * FROM layer_circuit_states WHERE layer_id = ?",
                (str(row["layer_id"]),),
            ).fetchone()
            if breaker_row is None or str(breaker_row["state"]) != BreakerState.TRIPPED.value:
                raise ValueError(
                    f"rollback refused: layer={row['layer_id']} breaker is not TRIPPED"
                )

            breaker_epoch = int(breaker_row["breaker_epoch"])
            breaker_state = str(breaker_row["state"])
            cur = conn.execute(
                """
                INSERT INTO experiment_closure_revisions (
                    closure_id, layer_id, from_decision, to_decision,
                    breaker_epoch, breaker_state, reason, revised_ts
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    closure_id,
                    str(row["layer_id"]),
                    str(row["decision"]),
                    ClosureDecision.ROLLBACK.value,
                    breaker_epoch,
                    breaker_state,
                    reason,
                    revised_ts,
                ),
            )
            conn.execute(
                "UPDATE experiment_closure_receipts SET current_decision = ? WHERE closure_id = ?",
                (ClosureDecision.ROLLBACK.value, closure_id),
            )
            revision = ClosureRevision(
                revision_id=int(cur.lastrowid),
                closure_id=closure_id,
                from_decision=ClosureDecision(str(row["decision"])),
                to_decision=ClosureDecision.ROLLBACK,
                breaker_epoch=breaker_epoch,
                breaker_state=breaker_state,
                reason=reason,
                revised_ts=revised_ts,
            )
            updated = conn.execute(
                "SELECT * FROM experiment_closure_receipts WHERE closure_id = ?",
                (closure_id,),
            ).fetchone()
            revisions = self._load_revisions(conn, closure_id)
            return _row_to_receipt(updated, revisions), revision

    @staticmethod
    def _load_revisions(conn: Any, closure_id: str) -> tuple[ClosureRevision, ...]:
        rows = conn.execute(
            "SELECT * FROM experiment_closure_revisions WHERE closure_id = ? "
            "ORDER BY revision_id ASC",
            (closure_id,),
        ).fetchall()
        return tuple(_row_to_revision(row) for row in rows)
