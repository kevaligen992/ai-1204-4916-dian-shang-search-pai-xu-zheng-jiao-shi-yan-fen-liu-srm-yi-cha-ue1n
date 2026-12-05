"""Unit tests for M7 experiment closeout (mature-window verdict, receipts, breaker rollback)."""

from __future__ import annotations

import unittest

from search_ab_sentinel.auto_circuit_breaker import AutoCircuitBreakerService
from search_ab_sentinel.core import AbStateDB, PolicyConfig
from search_ab_sentinel.exp_layer_catalog import ExpLayerCatalogService
from search_ab_sentinel.search_exp_ledger import (
    ClosureDecision,
    ExperimentClosureService,
)

WINDOW = 3600
LAYER_ID = "fine_rank_layer"
EXPERIMENT_ID = "exp_fine_1"
CONTROL = "ctrl_gbdt"
TREAT = "treat_din"


def _exposure(eid: str, uid: str, variant: str, ts: int, rid: str | None = None) -> dict:
    return {
        "exposure_id": eid,
        "request_id": rid or f"req_{eid}",
        "user_id": uid,
        "layer_id": LAYER_ID,
        "variant_id": variant,
        "exposure_ts": ts,
    }


def _conversion(cid: str, uid: str, ts: int, rid: str | None = None, gmv: float = 100.0) -> dict:
    return {
        "event_id": cid,
        "user_id": uid,
        "request_id": rid if rid is not None else f"req_{uid}",
        "event_type": "order",
        "event_ts": ts,
        "gmv": gmv,
    }


def _balanced_exposures(per_variant: int, base_ts: int) -> list[dict]:
    rows: list[dict] = []
    for i in range(per_variant):
        rows.append(_exposure(f"e_ctrl_{i}", f"u_ctrl_{i}", CONTROL, base_ts + i, f"req_e_ctrl_{i}"))
        rows.append(_exposure(f"e_treat_{i}", f"u_treat_{i}", TREAT, base_ts + i, f"req_e_treat_{i}"))
    return rows


class TestExperimentClosure(unittest.TestCase):
    def setUp(self) -> None:
        self.policy = PolicyConfig(
            attribution_window_sec=WINDOW,
            closure_min_mature_exposures_per_variant=10,
            closure_release_min_relative_lift=0.0,
            closure_release_min_wilson_lower_bound=0.0,
        )
        self.db = AbStateDB(":memory:")
        self.catalog = ExpLayerCatalogService(self.db)
        self.breaker = AutoCircuitBreakerService(self.db, policy=self.policy)
        layers = self.catalog.register_batch(
            [
                {
                    "layer_id": LAYER_ID,
                    "experiment_id": EXPERIMENT_ID,
                    "slot_id": "slot_fine",
                    "layer_salt": "salt_fine",
                    "control_variant_id": CONTROL,
                    "effective_start_ts": 1_000_000,
                    "effective_end_ts": 2_000_000,
                    "variants": [
                        {"variant_id": CONTROL, "weight_bps": 5000, "rank_profile": "gbdt"},
                        {"variant_id": TREAT, "weight_bps": 5000, "rank_profile": "din"},
                    ],
                }
            ],
            now_ts=900_000,
        )
        self.breaker.initialize_layers(layers, now_ts=900_000)
        self.closure = ExperimentClosureService(self.db, policy=self.policy)

    def tearDown(self) -> None:
        self.db.close()

    def test_pending_when_no_window_has_matured(self) -> None:
        # All exposures are younger than one attribution window at cutoff -> nothing is mature.
        base = 1_000_000
        exposures = _balanced_exposures(12, base)
        cutoff = base + 10  # far below base + WINDOW
        receipt, created = self.closure.close_experiment(
            closure_id="close_pending_1",
            layer_id=LAYER_ID,
            experiment_id=EXPERIMENT_ID,
            control_variant_id=CONTROL,
            exposures=exposures,
            conversions=[],
            cutoff_ts=cutoff,
            expected_variants=(CONTROL, TREAT),
        )
        self.assertTrue(created)
        self.assertEqual(receipt.decision, ClosureDecision.PENDING)
        self.assertEqual(receipt.effective_decision, ClosureDecision.PENDING)
        self.assertTrue(any("no_mature_exposure_window" in c for c in receipt.reason_codes))
        self.assertEqual(receipt.maturity.mature_exposures, 0)
        self.assertEqual(receipt.maturity.immature_exposures, 24)
        # Immature exposures must surface as excluded counts, not zero-conversion denominators.
        for metric in receipt.bucket_metrics:
            self.assertEqual(metric.mature_exposures, 0)
            self.assertEqual(metric.immature_exposures, 12)

    def test_immature_exposures_never_counted_as_zero_conversion(self) -> None:
        base = 1_000_000
        # 12 mature exposures per variant, plus 8 freshly-created immature treatment exposures.
        exposures = _balanced_exposures(12, base)
        for i in range(8):
            exposures.append(
                _exposure(f"e_imm_{i}", f"u_imm_{i}", TREAT, base + 100, f"req_e_imm_{i}")
            )
        cutoff = base + WINDOW + 50
        receipt, _ = self.closure.close_experiment(
            closure_id="close_immature_1",
            layer_id=LAYER_ID,
            experiment_id=EXPERIMENT_ID,
            control_variant_id=CONTROL,
            exposures=exposures,
            conversions=[],
            cutoff_ts=cutoff,
            expected_variants=(CONTROL, TREAT),
        )
        metrics = {m.variant_id: m for m in receipt.bucket_metrics}
        # The 8 immature treatment exposures are tracked separately and excluded from the CVR base.
        self.assertEqual(metrics[TREAT].mature_exposures, 12)
        self.assertEqual(metrics[TREAT].immature_exposures, 8)
        self.assertEqual(metrics[CONTROL].mature_exposures, 12)
        self.assertEqual(metrics[CONTROL].immature_exposures, 0)
        self.assertEqual(receipt.maturity.immature_exposures, 8)
        self.assertFalse(receipt.maturity.all_windows_mature)

    def test_late_arriving_conversion_is_recomputed_against_matured_window(self) -> None:
        base = 1_000_000
        exposures = _balanced_exposures(12, base)
        # All exposures are mature at this cutoff (window = base .. base+WINDOW).
        cutoff = base + WINDOW + 200

        # First closeout: the order feed is delayed, so no conversions are visible yet.
        first, created_first = self.closure.close_experiment(
            closure_id="close_late_1",
            layer_id=LAYER_ID,
            experiment_id=EXPERIMENT_ID,
            control_variant_id=CONTROL,
            exposures=exposures,
            conversions=[],
            cutoff_ts=cutoff,
            expected_variants=(CONTROL, TREAT),
        )
        self.assertTrue(created_first)
        first_treat = next(m for m in first.bucket_metrics if m.variant_id == TREAT)
        self.assertEqual(first_treat.mature_conversions, 0)

        # A late order then arrives for an already-matured treatment exposure. It lands inside
        # the exposure's attribution window (base+300 < base+WINDOW), so recomputation admits it.
        late_conv = _conversion("c_late_1", "u_treat_3", base + 300, rid="req_e_treat_3")
        second, created_second = self.closure.close_experiment(
            closure_id="close_late_2",
            layer_id=LAYER_ID,
            experiment_id=EXPERIMENT_ID,
            control_variant_id=CONTROL,
            exposures=exposures,
            conversions=[late_conv],
            cutoff_ts=cutoff + 10,
            expected_variants=(CONTROL, TREAT),
        )
        self.assertTrue(created_second)
        second_treat = next(m for m in second.bucket_metrics if m.variant_id == TREAT)
        self.assertEqual(second_treat.mature_conversions, 1)
        self.assertEqual(second.late_conversion_recomputed, 1)
        self.assertGreater(second_treat.mature_cvr, 0.0)

    def test_release_when_mature_evidence_meets_bar(self) -> None:
        base = 1_000_000
        exposures = _balanced_exposures(20, base)
        conversions: list[dict] = []
        # Treatment converts strongly; control stays weak, all within mature windows.
        for i in range(15):
            conversions.append(
                _conversion(f"c_t_{i}", f"u_treat_{i}", base + 500 + i, rid=f"req_e_treat_{i}")
            )
        for i in range(2):
            conversions.append(
                _conversion(f"c_c_{i}", f"u_ctrl_{i}", base + 500 + i, rid=f"req_e_ctrl_{i}")
            )
        cutoff = base + WINDOW + 100
        receipt, created = self.closure.close_experiment(
            closure_id="close_release_1",
            layer_id=LAYER_ID,
            experiment_id=EXPERIMENT_ID,
            control_variant_id=CONTROL,
            exposures=exposures,
            conversions=conversions,
            cutoff_ts=cutoff,
            expected_variants=(CONTROL, TREAT),
        )
        self.assertTrue(created)
        self.assertEqual(receipt.decision, ClosureDecision.RELEASE)
        self.assertTrue(receipt.maturity.all_windows_mature)
        self.assertIn("mature_evidence_meets_release_bar", receipt.reason_codes)
        self.assertTrue(receipt.evidence_digest)

    def test_pending_when_mature_sample_below_threshold(self) -> None:
        base = 1_000_000
        # Only 6 mature per variant (< threshold of 10); the rest are still immature.
        exposures: list[dict] = []
        for i in range(6):
            exposures.append(_exposure(f"e_ctrl_{i}", f"u_ctrl_{i}", CONTROL, base, f"req_e_ctrl_{i}"))
            exposures.append(_exposure(f"e_treat_{i}", f"u_treat_{i}", TREAT, base, f"req_e_treat_{i}"))
        for i in range(8):
            exposures.append(
                _exposure(f"e_imm_{i}", f"u_imm_{i}", TREAT, base + 10, f"req_e_imm_{i}")
            )
        cutoff = base + WINDOW + 1
        receipt, _ = self.closure.close_experiment(
            closure_id="close_underpower_1",
            layer_id=LAYER_ID,
            experiment_id=EXPERIMENT_ID,
            control_variant_id=CONTROL,
            exposures=exposures,
            conversions=[],
            cutoff_ts=cutoff,
            expected_variants=(CONTROL, TREAT),
        )
        self.assertEqual(receipt.decision, ClosureDecision.PENDING)
        self.assertTrue(any("insufficient_mature_sample" in c for c in receipt.reason_codes))

    def test_pending_when_lift_fails_release_bar(self) -> None:
        base = 1_000_000
        policy = PolicyConfig(
            attribution_window_sec=WINDOW,
            closure_min_mature_exposures_per_variant=10,
            closure_release_min_relative_lift=0.20,
            closure_release_min_wilson_lower_bound=-1.0,
        )
        svc = ExperimentClosureService(self.db, policy=policy)
        exposures = _balanced_exposures(20, base)
        # Equal conversion rate -> lift 0, below the 20% bar.
        conversions = [
            _conversion(f"c_t_{i}", f"u_treat_{i}", base + 400 + i, rid=f"req_e_treat_{i}")
            for i in range(5)
        ] + [
            _conversion(f"c_c_{i}", f"u_ctrl_{i}", base + 400 + i, rid=f"req_e_ctrl_{i}")
            for i in range(5)
        ]
        receipt, _ = svc.close_experiment(
            closure_id="close_lift_fail_1",
            layer_id=LAYER_ID,
            experiment_id=EXPERIMENT_ID,
            control_variant_id=CONTROL,
            exposures=exposures,
            conversions=conversions,
            cutoff_ts=base + WINDOW + 1000,
            expected_variants=(CONTROL, TREAT),
        )
        self.assertEqual(receipt.decision, ClosureDecision.PENDING)
        self.assertTrue(any("lift_below_release_threshold" in c for c in receipt.reason_codes))

    def test_same_closure_id_retry_does_not_create_new_receipt(self) -> None:
        base = 1_000_000
        exposures = _balanced_exposures(12, base)
        kwargs = dict(
            layer_id=LAYER_ID,
            experiment_id=EXPERIMENT_ID,
            control_variant_id=CONTROL,
            exposures=exposures,
            conversions=[],
            cutoff_ts=base + WINDOW + 10,
            expected_variants=(CONTROL, TREAT),
        )
        first, created_first = self.closure.close_experiment(closure_id="close_idem_1", **kwargs)
        # Retry with a mutated conversion stream and a later cutoff.
        mutated = dict(kwargs)
        mutated["conversions"] = [
            _conversion("c_extra", "u_treat_1", base + 300, rid="req_e_treat_1")
        ]
        mutated["cutoff_ts"] = base + WINDOW + 999
        second, created_second = self.closure.close_experiment(closure_id="close_idem_1", **mutated)

        self.assertTrue(created_first)
        self.assertFalse(created_second)
        self.assertEqual(first.closure_id, second.closure_id)
        self.assertEqual(first.evidence_digest, second.evidence_digest)
        self.assertEqual(first.decided_ts, second.decided_ts)
        self.assertEqual(len(self.closure.list_receipts()), 1)

    def test_breaker_trip_after_release_rejudges_to_rollback_keeping_original_receipt(self) -> None:
        base = 1_000_000
        exposures = _balanced_exposures(20, base)
        conversions = [
            _conversion(f"c_t_{i}", f"u_treat_{i}", base + 300 + i, rid=f"req_e_treat_{i}")
            for i in range(15)
        ] + [
            _conversion(f"c_c_{i}", f"u_ctrl_{i}", base + 300 + i, rid=f"req_e_ctrl_{i}")
            for i in range(2)
        ]
        receipt, _ = self.closure.close_experiment(
            closure_id="close_rb_1",
            layer_id=LAYER_ID,
            experiment_id=EXPERIMENT_ID,
            control_variant_id=CONTROL,
            exposures=exposures,
            conversions=conversions,
            cutoff_ts=base + WINDOW + 1000,
            now_ts=base + WINDOW + 100,
            expected_variants=(CONTROL, TREAT),
        )
        self.assertEqual(receipt.decision, ClosureDecision.RELEASE)
        self.assertEqual(receipt.breaker_state_at_decision, "CLOSED")

        # Post-closeout the ranking experiment layer is fused (circuit breaker trips).
        status, transition = self.breaker.manual_trip(
            LAYER_ID,
            CONTROL,
            reason="post_launch_srm_trip",
            now_ts=base + WINDOW + 500,
        )
        self.assertIsNotNone(transition)
        self.assertEqual(status.state.value, "TRIPPED")

        rolled, revision = self.closure.apply_post_closeout_rollback(
            "close_rb_1",
            reason="post_closeout_breaker_tripped",
            now_ts=base + WINDOW + 600,
        )
        self.assertIsNotNone(revision)
        # Original receipt verdict/evidence retained; operative verdict flips to ROLLBACK.
        self.assertEqual(rolled.decision, ClosureDecision.RELEASE)
        self.assertEqual(rolled.current_decision, ClosureDecision.ROLLBACK)
        self.assertEqual(rolled.effective_decision, ClosureDecision.ROLLBACK)
        self.assertTrue(rolled.is_rolled_back)
        self.assertEqual(rolled.evidence_digest, receipt.evidence_digest)
        self.assertEqual(len(rolled.revisions), 1)
        self.assertEqual(rolled.revisions[0].from_decision, ClosureDecision.RELEASE)
        self.assertEqual(rolled.revisions[0].to_decision, ClosureDecision.ROLLBACK)

    def test_rollback_retry_is_idempotent_and_keeps_single_revision(self) -> None:
        base = 1_000_000
        exposures = _balanced_exposures(20, base)
        self.closure.close_experiment(
            closure_id="close_rb_idem",
            layer_id=LAYER_ID,
            experiment_id=EXPERIMENT_ID,
            control_variant_id=CONTROL,
            exposures=exposures,
            conversions=[
                _conversion(f"c_t_{i}", f"u_treat_{i}", base + 300, rid=f"req_e_treat_{i}")
                for i in range(15)
            ],
            cutoff_ts=base + WINDOW + 1000,
            expected_variants=(CONTROL, TREAT),
        )
        self.breaker.manual_trip(LAYER_ID, CONTROL, now_ts=base + WINDOW + 400)
        rolled_first, rev_first = self.closure.apply_post_closeout_rollback(
            "close_rb_idem", now_ts=base + WINDOW + 500
        )
        rolled_second, rev_second = self.closure.apply_post_closeout_rollback(
            "close_rb_idem", now_ts=base + WINDOW + 900
        )
        self.assertIsNotNone(rev_first)
        self.assertIsNone(rev_second)
        self.assertEqual(len(rolled_first.revisions), 1)
        self.assertEqual(len(rolled_second.revisions), 1)
        self.assertEqual(len(self.closure.list_receipts()), 1)

    def test_rollback_refused_when_breaker_not_tripped(self) -> None:
        base = 1_000_000
        exposures = _balanced_exposures(20, base)
        self.closure.close_experiment(
            closure_id="close_rb_refused",
            layer_id=LAYER_ID,
            experiment_id=EXPERIMENT_ID,
            control_variant_id=CONTROL,
            exposures=exposures,
            conversions=[
                _conversion(f"c_t_{i}", f"u_treat_{i}", base + 300, rid=f"req_e_treat_{i}")
                for i in range(15)
            ],
            cutoff_ts=base + WINDOW + 1000,
            expected_variants=(CONTROL, TREAT),
        )
        with self.assertRaises(ValueError):
            self.closure.apply_post_closeout_rollback("close_rb_refused")

    def test_receipt_persistence_roundtrip_and_list_filter(self) -> None:
        base = 1_000_000
        exposures = _balanced_exposures(12, base)
        receipt, _ = self.closure.close_experiment(
            closure_id="close_persist_1",
            layer_id=LAYER_ID,
            experiment_id=EXPERIMENT_ID,
            control_variant_id=CONTROL,
            exposures=exposures,
            conversions=[],
            cutoff_ts=base + WINDOW + 1000,
            expected_variants=(CONTROL, TREAT),
        )
        loaded = self.closure.get_receipt("close_persist_1")
        self.assertIsNotNone(loaded)
        assert loaded is not None
        self.assertEqual(loaded.closure_id, receipt.closure_id)
        self.assertEqual(loaded.maturity.immature_exposures, 0)
        self.assertEqual(len(loaded.bucket_metrics), 2)
        self.assertEqual([m.variant_id for m in loaded.bucket_metrics], [CONTROL, TREAT])
        self.assertEqual(len(self.closure.list_receipts(layer_id=LAYER_ID)), 1)
        self.assertEqual(self.closure.list_receipts(layer_id="other_layer"), [])
        self.assertIsNone(self.closure.get_receipt("does_not_exist"))

    def test_reviewable_receipt_dict_contains_full_audit_fields(self) -> None:
        base = 1_000_000
        exposures = _balanced_exposures(12, base)
        receipt, _ = self.closure.close_experiment(
            closure_id="close_audit_1",
            layer_id=LAYER_ID,
            experiment_id=EXPERIMENT_ID,
            control_variant_id=CONTROL,
            exposures=exposures,
            conversions=[],
            cutoff_ts=base + 100,
            expected_variants=(CONTROL, TREAT),
        )
        payload = receipt.to_dict()
        for key in (
            "closure_id",
            "decision",
            "current_decision",
            "effective_decision",
            "reason_codes",
            "evidence_digest",
            "maturity",
            "bucket_metrics",
            "revisions",
            "breaker_epoch_at_decision",
            "attribution_window_sec",
        ):
            self.assertIn(key, payload)
        self.assertIn("cutoff_ts", payload["maturity"])


if __name__ == "__main__":
    unittest.main()
