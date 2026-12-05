"""Unit tests for M2 salt_hash_assigner ( cache fingerprint invalidation & orthogonal routing)."""

from __future__ import annotations

import unittest

from search_ab_sentinel.auto_circuit_breaker import AutoCircuitBreakerService
from search_ab_sentinel.core import AbStateDB
from search_ab_sentinel.exp_layer_catalog import ExpLayerCatalogService
from search_ab_sentinel.salt_hash_assigner import SaltHashAssignerService
from search_ab_sentinel.srm_chi2_watchdog import SrmChi2WatchdogService


def _build_layers(catalog: ExpLayerCatalogService) -> None:
    catalog.register_batch(
        [
            {
                "layer_id": "recall_layer",
                "experiment_id": "exp_recall_1",
                "slot_id": "slot_recall",
                "layer_salt": "salt_recall_ortho_a",
                "control_variant_id": "ctrl_bm25",
                "effective_start_ts": 1764806400,
                "effective_end_ts": 1765411200,
                "variants": [
                    {"variant_id": "ctrl_bm25", "weight_bps": 5000, "rank_profile": "bm25"},
                    {"variant_id": "treat_ann", "weight_bps": 5000, "rank_profile": "ann"},
                ],
            },
            {
                "layer_id": "fine_rank_layer",
                "experiment_id": "exp_fine_1",
                "slot_id": "slot_fine",
                "layer_salt": "salt_fine_ortho_b",
                "control_variant_id": "ctrl_gbdt",
                "effective_start_ts": 1764806400,
                "effective_end_ts": 1765411200,
                "variants": [
                    {"variant_id": "ctrl_gbdt", "weight_bps": 5000, "rank_profile": "gbdt"},
                    {"variant_id": "treat_din", "weight_bps": 5000, "rank_profile": "din"},
                ],
            },
        ],
        now_ts=1764806000,
    )


def _req(request_id: str, user_id: str, request_ts: int = 1764900100) -> dict:
    return {
        "request_id": request_id,
        "user_id": user_id,
        "query": "running shoes",
        "category": "apparel",
        "channel": "app_ios",
        "segment": "high_freq",
        "city_tier": 1,
        "request_ts": request_ts,
    }


class TestSaltHashAssigner(unittest.TestCase):
    def setUp(self) -> None:
        self.db = AbStateDB(":memory:")
        self.catalog = ExpLayerCatalogService(self.db)
        self.breaker = AutoCircuitBreakerService(self.db)
        self.watchdog = SrmChi2WatchdogService()
        self.assigner = SaltHashAssignerService()
        _build_layers(self.catalog)
        self.breaker.initialize_layers(self.catalog.get_active_snapshot().layers, now_ts=1764806000)

    def tearDown(self) -> None:
        self.db.close()

    def test_deterministic_salted_hash_assignment(self) -> None:
        cat_snap = self.catalog.get_active_snapshot(snapshot_ts=1764900100)
        brk_snap = self.breaker.get_breaker_snapshot(snapshot_ts=1764900100)
        env1 = self.assigner.assign_request(_req("r1", "u_deterministic_1"), cat_snap, brk_snap)
        self.assigner.clear_cache()
        env2 = self.assigner.assign_request(_req("r2", "u_deterministic_1"), cat_snap, brk_snap)
        self.assertEqual(env1.variant_by_layer(), env2.variant_by_layer())
        self.assertEqual(
            [d.bucket_slot for d in env1.decisions],
            [d.bucket_slot for d in env2.decisions],
        )

    def test_orthogonal_layers_statistically_independent(self) -> None:
        layer_a = self.catalog.get_layer("recall_layer")
        layer_b = self.catalog.get_layer("fine_rank_layer")
        assert layer_a is not None and layer_b is not None
        users = [f"u_ortho_{idx:05d}" for idx in range(2000)]
        audit = self.assigner.audit_orthogonality(users, layer_a, layer_b, tolerance=0.05)
        self.assertTrue(audit.is_orthogonal)
        self.assertEqual(audit.sample_size, 2000)
        self.assertLessEqual(audit.max_cell_deviation, 0.05)

    def test_cache_hits_and_invalidates_on_catalog_digest_change(self) -> None:
        """routing cache hits under identical digest and immediately invalidates on config mutation."""
        cat_v1 = self.catalog.get_active_snapshot(snapshot_ts=1764900100)
        brk_snap = self.breaker.get_breaker_snapshot(snapshot_ts=1764900100)

        first = self.assigner.assign_request(_req("r_cache_1", "u_cache_42"), cat_v1, brk_snap)
        second = self.assigner.assign_request(_req("r_cache_2", "u_cache_42"), cat_v1, brk_snap)
        self.assertTrue(all(not d.cache_hit for d in first.decisions))
        self.assertTrue(all(d.cache_hit for d in second.decisions))
        stats_v1 = self.assigner.cache_stats()
        self.assertEqual(stats_v1.hits, 2)
        self.assertEqual(stats_v1.invalidations, 0)

        # Mutate layer salt and weights to 100% control -> catalog_digest changes -> cache must invalidate
        fine = self.catalog.get_layer("fine_rank_layer")
        assert fine is not None
        self.catalog.update_from_dict(
            {
                **fine.to_dict(),
                "layer_salt": "salt_fine_v2_rotated",
                "variants": [
                    {"variant_id": "ctrl_gbdt", "weight_bps": 10000, "rank_profile": "gbdt"},
                    {"variant_id": "treat_din", "weight_bps": 0, "rank_profile": "din"},
                ],
            },
            expected_version=1,
            now_ts=1764900200,
        )
        cat_v2 = self.catalog.get_active_snapshot(snapshot_ts=1764900200)
        self.assertNotEqual(cat_v1.catalog_digest, cat_v2.catalog_digest)

        third = self.assigner.assign_request(_req("r_cache_3", "u_cache_42"), cat_v2, brk_snap)
        self.assertTrue(all(not d.cache_hit for d in third.decisions))
        self.assertEqual(third.variant_by_layer()["fine_rank_layer"], "ctrl_gbdt")
        stats_v2 = self.assigner.cache_stats()
        self.assertEqual(stats_v2.invalidations, 1)

    def test_cache_invalidates_on_circuit_breaker_trip_and_forces_control(self) -> None:
        """SRM breaker trip updates breaker_digest, invalidates cache, and forces control fallback."""
        cat_snap = self.catalog.get_active_snapshot(snapshot_ts=1764900100)
        brk_closed = self.breaker.get_breaker_snapshot(snapshot_ts=1764900100)

        # Find a user assigned to treat_din before breaker trip and warm the cache
        treatment_user = ""
        for idx in range(50):
            uid = f"u_probe_{idx}"
            env = self.assigner.assign_request(_req(f"r_pre_{idx}", uid), cat_snap, brk_closed)
            if env.variant_by_layer()["fine_rank_layer"] == "treat_din":
                treatment_user = uid
                break
        self.assertTrue(bool(treatment_user))
        warm = self.assigner.assign_request(_req("r_warm", treatment_user), cat_snap, brk_closed)
        self.assertTrue(any(d.cache_hit for d in warm.decisions))

        # Trigger SRM breach -> TRIPPED in SQLite WAL
        fine = self.catalog.get_layer("fine_rank_layer")
        assert fine is not None
        srm = self.watchdog.check_srm(
            layer_id="fine_rank_layer",
            expected_weights_bps=fine.expected_weights_bps(),
            observed_counts={"ctrl_gbdt": 1300, "treat_din": 700},
            check_ts=1764901000,
        )
        self.breaker.process_srm_report(srm, layer=fine)
        brk_tripped = self.breaker.get_breaker_snapshot(snapshot_ts=1764901005)
        self.assertNotEqual(brk_closed.breaker_digest, brk_tripped.breaker_digest)

        post = self.assigner.assign_request(_req("r_post", treatment_user), cat_snap, brk_tripped)
        fine_dec = next(d for d in post.decisions if d.layer_id == "fine_rank_layer")
        recall_dec = next(d for d in post.decisions if d.layer_id == "recall_layer")
        self.assertFalse(fine_dec.cache_hit)
        self.assertTrue(fine_dec.forced_control_fallback)
        self.assertEqual(fine_dec.variant_id, "ctrl_gbdt")
        self.assertFalse(recall_dec.forced_control_fallback)
        self.assertGreaterEqual(self.assigner.cache_stats().invalidations, 1)

    def test_half_open_probe_holds_back_majority_to_control(self) -> None:
        fine = self.catalog.get_layer("fine_rank_layer")
        assert fine is not None
        self.breaker.manual_trip("fine_rank_layer", "ctrl_gbdt", now_ts=1764900000)
        healthy = self.watchdog.check_srm(
            layer_id="fine_rank_layer",
            expected_weights_bps=fine.expected_weights_bps(),
            observed_counts={"ctrl_gbdt": 502, "treat_din": 498},
            check_ts=1764901000,
        )
        status, _ = self.breaker.process_srm_report(healthy, layer=fine)
        self.assertEqual(status.state.value, "HALF_OPEN")

        cat_snap = self.catalog.get_active_snapshot(snapshot_ts=1764901005)
        brk_half = self.breaker.get_breaker_snapshot(snapshot_ts=1764901005)
        envelopes = self.assigner.assign_batch(
            [_req(f"r_ho_{i}", f"u_ho_{i}", request_ts=1764901005) for i in range(200)],
            cat_snap,
            brk_half,
        )
        holdbacks = sum(
            1
            for env in envelopes
            for d in env.decisions
            if d.layer_id == "fine_rank_layer" and d.forced_control_fallback
        )
        self.assertGreater(holdbacks, 140)
        self.assertLess(holdbacks, 200)

    def test_bucket_for_user_bounds_and_salt_sensitivity(self) -> None:
        b1 = self.assigner.bucket_for_user("u_999", "fine_rank_layer", "salt_alpha")
        b2 = self.assigner.bucket_for_user("u_999", "fine_rank_layer", "salt_beta")
        self.assertGreaterEqual(b1, 0)
        self.assertLess(b1, 10000)
        self.assertNotEqual(b1, b2)


if __name__ == "__main__":
    unittest.main()
