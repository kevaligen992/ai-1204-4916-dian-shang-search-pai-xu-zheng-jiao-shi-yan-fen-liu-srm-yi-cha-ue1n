"""Unit tests for M1 exp_layer_catalog ( overlap interception,  optimistic locking)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from search_ab_sentinel.core import AbStateDB
from search_ab_sentinel.exp_layer_catalog import (
    ExpLayerCatalogService,
    LayerValidationError,
    StaleVersionConflictError,
    WindowOverlapConflictError,
)


def _sample_layer(
    layer_id: str = "fine_rank_layer",
    experiment_id: str = "exp_ltr_v1",
    slot_id: str = "slot_finerank",
    salt: str = "salt_v1",
    start_ts: int = 1764806400,
    end_ts: int = 1765411200,
    w_ctrl: int = 5000,
    w_treat: int = 5000,
) -> dict:
    return {
        "layer_id": layer_id,
        "experiment_id": experiment_id,
        "slot_id": slot_id,
        "layer_salt": salt,
        "control_variant_id": "ctrl_gbdt",
        "effective_start_ts": start_ts,
        "effective_end_ts": end_ts,
        "variants": [
            {"variant_id": "ctrl_gbdt", "weight_bps": w_ctrl, "rank_profile": "gbdt"},
            {"variant_id": "treat_din", "weight_bps": w_treat, "rank_profile": "din"},
        ],
    }


class TestExpLayerCatalog(unittest.TestCase):
    def setUp(self) -> None:
        self.db = AbStateDB(":memory:")
        self.svc = ExpLayerCatalogService(self.db)

    def tearDown(self) -> None:
        self.db.close()

    def test_register_and_snapshot_digest_persisted_in_wal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_file = Path(tmp) / "catalog.sqlite3"
            disk_db = AbStateDB(db_file)
            try:
                self.assertEqual(disk_db.journal_mode(), "wal")
                svc = ExpLayerCatalogService(disk_db)
                created = svc.register_from_dict(_sample_layer(), now_ts=1764806000)
                self.assertEqual(created.version, 1)
                self.assertTrue(len(created.config_digest) == 24)
                snap = svc.get_active_snapshot(snapshot_ts=1764806400)
                self.assertEqual(len(snap.layers), 1)
                self.assertEqual(snap.layers[0].layer_id, "fine_rank_layer")
            finally:
                disk_db.close()

    def test_overlapping_slot_window_rejected(self) -> None:
        """overlapping active effective windows in the same slot must be intercepted."""
        self.svc.register_from_dict(
            _sample_layer(layer_id="layer_a", slot_id="slot_rank", start_ts=1000, end_ts=2000),
            now_ts=900,
        )
        with self.assertRaises(WindowOverlapConflictError) as ctx:
            self.svc.register_from_dict(
                _sample_layer(layer_id="layer_b", slot_id="slot_rank", start_ts=1500, end_ts=2500),
                now_ts=950,
            )
        self.assertEqual(ctx.exception.slot_id, "slot_rank")
        self.assertEqual(ctx.exception.conflicting_layer_id, "layer_a")

        checked = self.svc.try_register_checked(
            _sample_layer(layer_id="layer_c", slot_id="slot_rank", start_ts=1999, end_ts=2500),
            now_ts=960,
        )
        self.assertFalse(checked["accepted"])
        self.assertEqual(checked["conflict"]["error_type"], "window_overlap_conflict")

    def test_adjacent_half_open_handoff_allowed(self) -> None:
        """exact half-open handoff end_a == start_b must be accepted without false overlap."""
        self.svc.register_from_dict(
            _sample_layer(layer_id="layer_w1", slot_id="slot_rank", start_ts=1000, end_ts=2000),
            now_ts=900,
        )
        handoff = self.svc.register_from_dict(
            _sample_layer(layer_id="layer_w2", slot_id="slot_rank", start_ts=2000, end_ts=3000),
            now_ts=910,
        )
        self.assertEqual(handoff.effective_start_ts, 2000)
        snap = self.svc.get_active_snapshot()
        self.assertEqual({layer.layer_id for layer in snap.layers}, {"layer_w1", "layer_w2"})

    def test_optimistic_lock_rejects_stale_version_commit(self) -> None:
        """stale expected_version update must fail without overwriting latest committed config."""
        v1 = self.svc.register_from_dict(_sample_layer(salt="salt_v1"), now_ts=1000)
        self.assertEqual(v1.version, 1)

        v2_payload = _sample_layer(salt="salt_v2", w_ctrl=4000, w_treat=6000)
        v2 = self.svc.update_from_dict(v2_payload, expected_version=1, now_ts=1100)
        self.assertEqual(v2.version, 2)
        self.assertNotEqual(v2.config_digest, v1.config_digest)

        stale_payload = _sample_layer(salt="salt_stale_overwrite", w_ctrl=8000, w_treat=2000)
        with self.assertRaises(StaleVersionConflictError) as ctx:
            self.svc.update_from_dict(stale_payload, expected_version=1, now_ts=1200)
        self.assertEqual(ctx.exception.expected_version, 1)
        self.assertEqual(ctx.exception.actual_version, 2)

        persisted = self.svc.get_layer("fine_rank_layer")
        self.assertIsNotNone(persisted)
        self.assertEqual(persisted.version, 2)
        self.assertEqual(persisted.layer_salt, "salt_v2")
        self.assertEqual(persisted.expected_weights_bps()["treat_din"], 6000)

    def test_weight_sum_and_control_invariants_validated(self) -> None:
        bad_sum = _sample_layer(w_ctrl=4000, w_treat=4000)
        with self.assertRaises(LayerValidationError):
            self.svc.register_from_dict(bad_sum, now_ts=1000)

        bad_window = _sample_layer(start_ts=2000, end_ts=2000)
        with self.assertRaises(LayerValidationError):
            self.svc.register_from_dict(bad_window, now_ts=1000)

    def test_revision_history_and_deactivation_releases_slot(self) -> None:
        self.svc.register_from_dict(
            _sample_layer(layer_id="layer_old", slot_id="slot_recall", start_ts=1000, end_ts=2000),
            now_ts=900,
        )
        retired = self.svc.deactivate_layer("layer_old", expected_version=1, now_ts=950, reason="retire_old")
        self.assertEqual(retired.status, "INACTIVE")
        self.assertEqual(retired.version, 2)

        replacement = self.svc.register_from_dict(
            _sample_layer(layer_id="layer_new", slot_id="slot_recall", start_ts=1000, end_ts=2000),
            now_ts=960,
        )
        self.assertEqual(replacement.status, "ACTIVE")
        revs = self.svc.list_revisions("layer_old")
        self.assertEqual(len(revs), 2)
        self.assertEqual([r.version for r in revs], [1, 2])


if __name__ == "__main__":
    unittest.main()
