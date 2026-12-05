"""Unit tests for M7 search_exp_ledger (SQLite WAL ledger, conservation reconciliation, atomic export)."""

from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from search_ab_sentinel.auto_circuit_breaker import AutoCircuitBreakerService
from search_ab_sentinel.core import AbStateDB
from search_ab_sentinel.exp_layer_catalog import ExpLayerCatalogService
from search_ab_sentinel.exposure_attribution import ExposureAttributionService
from search_ab_sentinel.salt_hash_assigner import (
    LayerAssignmentDecision,
    SaltHashAssignerService,
)
from search_ab_sentinel.search_exp_ledger import SearchExpLedgerService
from search_ab_sentinel.srm_chi2_watchdog import SrmChi2WatchdogService


class TestSearchExpLedger(unittest.TestCase):
    def setUp(self) -> None:
        self.db = AbStateDB(":memory:")
        self.catalog = ExpLayerCatalogService(self.db)
        self.breaker = AutoCircuitBreakerService(self.db)
        self.assigner = SaltHashAssignerService()
        self.watchdog = SrmChi2WatchdogService()
        self.attribution = ExposureAttributionService()
        self.ledger = SearchExpLedgerService(self.db)

        layers = self.catalog.register_batch(
            [
                {
                    "layer_id": "fine_rank_layer",
                    "experiment_id": "exp_fine_1",
                    "slot_id": "slot_fine",
                    "layer_salt": "salt_fine",
                    "control_variant_id": "ctrl_gbdt",
                    "effective_start_ts": 1764806400,
                    "effective_end_ts": 1765411200,
                    "variants": [
                        {"variant_id": "ctrl_gbdt", "weight_bps": 5000, "rank_profile": "gbdt"},
                        {"variant_id": "treat_din", "weight_bps": 5000, "rank_profile": "din"},
                    ],
                }
            ],
            now_ts=1764806000,
        )
        self.breaker.initialize_layers(layers, now_ts=1764806000)

    def tearDown(self) -> None:
        self.db.close()

    def test_idempotent_decision_recording_and_counts(self) -> None:
        cat_snap = self.catalog.get_active_snapshot(snapshot_ts=1764900000)
        brk_snap = self.breaker.get_breaker_snapshot(snapshot_ts=1764900000)
        env = self.assigner.assign_request(
            {
                "request_id": "req_idem_1",
                "user_id": "u_idem_1",
                "query": "coffee maker",
                "category": "home",
                "channel": "app_ios",
                "segment": "vip_plus",
                "city_tier": 1,
                "request_ts": 1764900100,
            },
            cat_snap,
            brk_snap,
        )
        inserted_1 = self.ledger.record_envelope(env)
        inserted_2 = self.ledger.record_envelope(env)
        self.assertEqual(inserted_1, 1)
        self.assertEqual(inserted_2, 0)
        counts = self.ledger.snapshot_counts()
        self.assertEqual(counts.assignment_rows, 1)
        self.assertEqual(counts.unique_requests, 1)

    def test_conservation_reconciliation_passes_for_normal_and_fallback_traffic(self) -> None:
        cat_snap = self.catalog.get_active_snapshot(snapshot_ts=1764900000)
        brk_closed = self.breaker.get_breaker_snapshot(snapshot_ts=1764900000)
        reqs = [
            {
                "request_id": f"req_{i}",
                "user_id": f"u_{i}",
                "query": "sneakers",
                "category": "apparel",
                "channel": "app_ios",
                "segment": "standard",
                "city_tier": 1,
                "request_ts": 1764900100 + i,
            }
            for i in range(10)
        ]
        envs_before = self.assigner.assign_batch(reqs[:6], cat_snap, brk_closed)
        self.ledger.record_envelopes(envs_before)

        self.breaker.manual_trip("fine_rank_layer", "ctrl_gbdt", now_ts=1764900200)
        brk_tripped = self.breaker.get_breaker_snapshot(snapshot_ts=1764900201)
        envs_after = self.assigner.assign_batch(reqs[6:], cat_snap, brk_tripped)
        self.ledger.record_envelopes(envs_after)

        recon = self.ledger.reconcile(layers=cat_snap.layers, now_ts=1764900300)
        self.assertTrue(recon.conserved)
        self.assertEqual(recon.total_unique_requests, 10)
        self.assertEqual(recon.total_decisions, 10)
        layer_sum = recon.layer_summaries[0]
        self.assertEqual(layer_sum.forced_control_fallbacks, 4)
        self.assertEqual(layer_sum.breaker_transitions_recorded, 1)

    def test_reconciliation_detects_corrupted_fallback_routing_anomaly(self) -> None:
        bad_decision = LayerAssignmentDecision(
            decision_id="dec_corrupt_1",
            request_id="req_corrupt_1",
            user_id="u_bad",
            layer_id="fine_rank_layer",
            experiment_id="exp_fine_1",
            variant_id="treat_din",
            rank_profile="din",
            bucket_slot=9000,
            layer_version=1,
            breaker_epoch=1,
            forced_control_fallback=True,
            crowd_matched=True,
            cache_hit=False,
            reason="corrupted_fallback",
            catalog_digest="d1",
            breaker_digest="d2",
            decided_ts=1764900500,
        )
        self.ledger.record_decisions([bad_decision])
        recon = self.ledger.reconcile(layers=self.catalog.get_active_snapshot().layers, now_ts=1764900600)
        self.assertFalse(recon.conserved)
        self.assertTrue(any("fallback_routed_to_non_control" in a for a in recon.layer_summaries[0].anomalies))

    def test_srm_audit_logging_idempotent_and_counted(self) -> None:
        report = self.watchdog.check_srm(
            layer_id="fine_rank_layer",
            expected_weights_bps={"ctrl_gbdt": 5000, "treat_din": 5000},
            observed_counts={"ctrl_gbdt": 1300, "treat_din": 700},
            check_ts=1764901000,
            check_id="srm_fixed_1",
        )
        self.assertTrue(self.ledger.record_srm_check(report))
        self.assertFalse(self.ledger.record_srm_check(report))
        recon = self.ledger.reconcile(layers=self.catalog.get_active_snapshot().layers)
        self.assertEqual(recon.layer_summaries[0].srm_checks_recorded, 1)
        self.assertEqual(recon.layer_summaries[0].srm_breaches_recorded, 1)

    def test_atomic_json_export_integrity_and_no_tmp_residue(self) -> None:
        recon = self.ledger.reconcile(layers=self.catalog.get_active_snapshot().layers, now_ts=1764900900)
        with tempfile.TemporaryDirectory() as tmp:
            out_path = Path(tmp) / "audit" / "reconciliation.json"
            res = self.ledger.export_reconciliation(recon, out_path, extra_context={"env": "test"})
            self.assertTrue(out_path.is_file())
            raw = out_path.read_bytes()
            self.assertEqual(res.bytes_written, len(raw))
            self.assertEqual(res.sha256_digest, hashlib.sha256(raw).hexdigest())
            parsed = json.loads(raw.decode("utf-8"))
            self.assertEqual(parsed["reconciliation"]["run_id"], recon.run_id)
            leftovers = [p for p in out_path.parent.iterdir() if p.name.endswith(".tmp")]
            self.assertEqual(leftovers, [])

    def test_attribution_conservation_integrated_into_reconciliation(self) -> None:
        attr = self.attribution.attribute_layer(
            layer_id="fine_rank_layer",
            control_variant_id="ctrl_gbdt",
            exposures=[
                {
                    "exposure_id": "e1",
                    "request_id": "r1",
                    "user_id": "u1",
                    "layer_id": "fine_rank_layer",
                    "variant_id": "ctrl_gbdt",
                    "exposure_ts": 1000,
                }
            ],
            conversions=[
                {"event_id": "c1", "user_id": "u1", "request_id": "r1", "event_type": "order", "event_ts": 1100, "gmv": 99.0}
            ],
        )
        recon = self.ledger.reconcile(
            layers=self.catalog.get_active_snapshot().layers,
            attribution_reports=[attr],
            now_ts=1764900950,
        )
        self.assertTrue(recon.conserved)
        self.assertTrue(recon.attribution_checks["fine_rank_layer"]["conserved"])


if __name__ == "__main__":
    unittest.main()
