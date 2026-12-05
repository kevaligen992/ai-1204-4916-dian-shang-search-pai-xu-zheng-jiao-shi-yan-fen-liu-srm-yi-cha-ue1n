"""Service facade for the search ranking experiment closeout (结案) entry (M7)."""

from __future__ import annotations

import time
from typing import Any

from search_ab_sentinel.auto_circuit_breaker.contracts import BreakerState
from search_ab_sentinel.core import AbStateDB, PolicyConfig
from search_ab_sentinel.exposure_attribution.contracts import (
    ConversionEvent,
    ExposureRecord,
)

from .closure_judge import evaluate_closeout
from .closure_store import ExperimentClosureStore
from .contracts import (
    ClosureDecision,
    ClosureReceipt,
    ClosureRevision,
)


class ExperimentClosureService:
    """High-level closeout facade: mature-window verdict, idempotent receipt, breaker rollback."""

    def __init__(self, db: AbStateDB, policy: PolicyConfig | None = None) -> None:
        self._db = db
        self._policy = policy or PolicyConfig()
        self._store = ExperimentClosureStore(db)

    def close_experiment(
        self,
        *,
        closure_id: str,
        layer_id: str,
        experiment_id: str,
        control_variant_id: str,
        exposures: list[ExposureRecord | dict[str, Any]],
        conversions: list[ConversionEvent | dict[str, Any]],
        cutoff_ts: int | None = None,
        now_ts: int | None = None,
        attribution_window_sec: int | None = None,
        expected_variants: tuple[str, ...] = (),
    ) -> tuple[ClosureReceipt, bool]:
        """Render a verdict before all windows mature and persist a reviewable, idempotent receipt.

        Retrying the same ``closure_id`` returns the stored receipt unchanged (``created=False``)
        instead of inserting a second receipt, regardless of how the input data has changed.
        """
        ts = int(now_ts if now_ts is not None else time.time())
        cutoff = int(cutoff_ts if cutoff_ts is not None else ts)
        window = (
            int(attribution_window_sec)
            if attribution_window_sec is not None
            else self._policy.attribution_window_sec
        )

        # Idempotency guard first: same closure number never produces a new receipt.
        existing = self._store.get_receipt(closure_id)
        if existing is not None:
            return existing, False

        parsed_exposures = [
            item if isinstance(item, ExposureRecord) else ExposureRecord.from_dict(item)
            for item in exposures
        ]
        parsed_conversions = [
            item if isinstance(item, ConversionEvent) else ConversionEvent.from_dict(item)
            for item in conversions
        ]

        judged = evaluate_closeout(
            layer_id=layer_id,
            experiment_id=experiment_id,
            control_variant_id=control_variant_id,
            exposures=parsed_exposures,
            conversions=parsed_conversions,
            cutoff_ts=cutoff,
            attribution_window_sec=window,
            policy=self._policy,
            expected_variants=expected_variants,
        )

        breaker_epoch, breaker_state = self._read_breaker(layer_id)
        # Late conversions are recomputed via M4 on every attempt; report how many converted
        # the immature->matured recomputation actually attributed inside mature windows.
        late_recomputed = judged["attribution_report"].total_attributed

        receipt = ClosureReceipt(
            closure_id=closure_id,
            layer_id=layer_id,
            experiment_id=experiment_id,
            control_variant_id=control_variant_id,
            decision=judged["decision"],
            decided_ts=ts,
            cutoff_ts=cutoff,
            attribution_window_sec=window,
            min_mature_exposures_per_variant=self._policy.closure_min_mature_exposures_per_variant,
            release_min_relative_lift=self._policy.closure_release_min_relative_lift,
            release_min_wilson_lower_bound=self._policy.closure_release_min_wilson_lower_bound,
            breaker_epoch_at_decision=breaker_epoch,
            breaker_state_at_decision=breaker_state,
            reason_codes=judged["reason_codes"],
            maturity=judged["maturity"],
            bucket_metrics=judged["bucket_metrics"],
            evidence_digest=judged["evidence_digest"],
            late_conversion_recomputed=late_recomputed,
        )
        return self._store.insert_receipt_if_absent(receipt)

    def apply_post_closeout_rollback(
        self,
        closure_id: str,
        *,
        reason: str = "post_closeout_breaker_tripped",
        now_ts: int | None = None,
    ) -> tuple[ClosureReceipt, ClosureRevision | None]:
        """Re-judge an existing receipt to ROLLBACK when the layer breaker has since tripped.

        The original receipt (decision, evidence digest, matured metrics) is retained; only the
        operative verdict changes and an append-only revision row is written. No-op if the
        rollback revision already exists.
        """
        ts = int(now_ts if now_ts is not None else time.time())
        return self._store.apply_breaker_rollback(closure_id, reason=reason, revised_ts=ts)

    def get_receipt(self, closure_id: str) -> ClosureReceipt | None:
        return self._store.get_receipt(closure_id)

    def list_receipts(self, layer_id: str | None = None) -> list[ClosureReceipt]:
        return self._store.list_receipts(layer_id=layer_id)

    def _read_breaker(self, layer_id: str) -> tuple[int, str]:
        with self._db.read_only() as conn:
            row = conn.execute(
                "SELECT breaker_epoch, state FROM layer_circuit_states WHERE layer_id = ?",
                (layer_id,),
            ).fetchone()
        if row is None:
            return 0, BreakerState.CLOSED.value
        return int(row["breaker_epoch"]), str(row["state"])
