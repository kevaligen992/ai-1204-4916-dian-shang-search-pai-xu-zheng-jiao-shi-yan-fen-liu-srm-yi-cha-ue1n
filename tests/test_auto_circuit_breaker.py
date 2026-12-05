"""Unit tests for M6 auto_circuit_breaker (SQLite WAL FSM transitions and fallback digest)."""

from __future__ import annotations

import unittest

from search_ab_sentinel.auto_circuit_breaker import (
    AutoCircuitBreakerService,
    BreakerState,
)
from search_ab_sentinel.core import AbStateDB, PolicyConfig
from search_ab_sentinel.srm_chi2_watchdog import SrmChi2WatchdogService


class TestAutoCircuitBreaker(unittest.TestCase):
    def setUp(self) -> None:
        self.policy = PolicyConfig(
            consecutive_breaches_to_trip=1,
            breaker_cooldown_sec=600,
            probe_clean_checks_to_close=2,
        )
        self.db = AbStateDB(":memory:")
        self.breaker = AutoCircuitBreakerService(self.db, policy=self.policy)
        self.watchdog = SrmChi2WatchdogService(policy=self.policy)

    def tearDown(self) -> None:
        self.db.close()

    def _srm(self, ctrl: int, treat: int, ts: int):
        return self.watchdog.check_srm(
            layer_id="fine_rank_layer",
            expected_weights_bps={"ctrl_gbdt": 5000, "treat_din": 5000},
            observed_counts={"ctrl_gbdt": ctrl, "treat_din": treat},
            check_ts=ts,
        )

    def test_srm_breach_trips_breaker_and_updates_digest(self) -> None:
        snap0 = self.breaker.get_breaker_snapshot(snapshot_ts=1000)
        breach = self._srm(1300, 700, ts=1100)
        status, trans = self.breaker.process_srm_report(breach, control_variant_id="ctrl_gbdt")
        self.assertEqual(status.state, BreakerState.TRIPPED)
        self.assertTrue(status.forces_control_fallback)
        self.assertEqual(status.fallback_variant_id, "ctrl_gbdt")
        self.assertEqual(status.breaker_epoch, 1)
        self.assertIsNotNone(trans)
        self.assertEqual(trans.from_state, BreakerState.CLOSED)
        self.assertEqual(trans.to_state, BreakerState.TRIPPED)

        snap1 = self.breaker.get_breaker_snapshot(snapshot_ts=1105)
        self.assertNotEqual(snap0.breaker_digest, snap1.breaker_digest)
        self.assertEqual(snap1.tripped_layers(), ("fine_rank_layer",))

    def test_tripped_respects_cooldown_before_half_open(self) -> None:
        self.breaker.process_srm_report(self._srm(1300, 700, ts=1000), control_variant_id="ctrl_gbdt")
        # Healthy report before cooldown elapsed (300s < 600s) stays TRIPPED
        st_early, tr_early = self.breaker.process_srm_report(
            self._srm(505, 495, ts=1300),
            control_variant_id="ctrl_gbdt",
        )
        self.assertEqual(st_early.state, BreakerState.TRIPPED)
        self.assertIsNone(tr_early)

        # Healthy report after cooldown elapsed (600s >= 600s) enters HALF_OPEN
        st_ho, tr_ho = self.breaker.process_srm_report(
            self._srm(502, 498, ts=1600),
            control_variant_id="ctrl_gbdt",
        )
        self.assertEqual(st_ho.state, BreakerState.HALF_OPEN)
        self.assertIsNotNone(tr_ho)
        self.assertEqual(tr_ho.to_state, BreakerState.HALF_OPEN)

    def test_half_open_recovers_to_closed_after_clean_probes(self) -> None:
        self.breaker.process_srm_report(self._srm(1300, 700, ts=1000), control_variant_id="ctrl_gbdt")
        self.breaker.process_srm_report(self._srm(500, 500, ts=1700), control_variant_id="ctrl_gbdt")
        st_closed, tr_closed = self.breaker.process_srm_report(
            self._srm(498, 502, ts=1800),
            control_variant_id="ctrl_gbdt",
        )
        self.assertEqual(st_closed.state, BreakerState.CLOSED)
        self.assertFalse(st_closed.forces_control_fallback)
        self.assertEqual(st_closed.breaker_epoch, 3)
        self.assertIsNotNone(tr_closed)
        self.assertEqual(tr_closed.to_state, BreakerState.CLOSED)

    def test_half_open_relapses_to_tripped_on_probe_breach(self) -> None:
        self.breaker.process_srm_report(self._srm(1300, 700, ts=1000), control_variant_id="ctrl_gbdt")
        self.breaker.process_srm_report(self._srm(500, 500, ts=1700), control_variant_id="ctrl_gbdt")
        st_relapse, tr_relapse = self.breaker.process_srm_report(
            self._srm(700, 300, ts=1800),
            control_variant_id="ctrl_gbdt",
        )
        self.assertEqual(st_relapse.state, BreakerState.TRIPPED)
        self.assertEqual(st_relapse.breaker_epoch, 3)
        self.assertIsNotNone(tr_relapse)
        self.assertEqual(tr_relapse.from_state, BreakerState.HALF_OPEN)
        self.assertEqual(tr_relapse.to_state, BreakerState.TRIPPED)

    def test_consecutive_breaches_threshold_honored(self) -> None:
        strict_policy = PolicyConfig(consecutive_breaches_to_trip=2)
        breaker2 = AutoCircuitBreakerService(self.db, policy=strict_policy)
        s1, t1 = breaker2.process_srm_report(self._srm(1300, 700, ts=1000), control_variant_id="ctrl_gbdt")
        self.assertEqual(s1.state, BreakerState.CLOSED)
        self.assertIsNone(t1)
        self.assertEqual(s1.consecutive_breaches, 1)

        s2, t2 = breaker2.process_srm_report(self._srm(1300, 700, ts=1060), control_variant_id="ctrl_gbdt")
        self.assertEqual(s2.state, BreakerState.TRIPPED)
        self.assertIsNotNone(t2)

    def test_manual_trip_and_reset_recorded_in_transition_log(self) -> None:
        st1, _ = self.breaker.manual_trip("recall_layer", "ctrl_bm25", reason="ops_emergency", now_ts=2000)
        self.assertEqual(st1.state, BreakerState.TRIPPED)
        st2, _ = self.breaker.manual_reset("recall_layer", "ctrl_bm25", reason="ops_verified", now_ts=2100)
        self.assertEqual(st2.state, BreakerState.CLOSED)
        transitions = self.breaker.list_transitions("recall_layer")
        self.assertEqual(len(transitions), 2)
        self.assertEqual([t.to_state for t in transitions], [BreakerState.TRIPPED, BreakerState.CLOSED])


if __name__ == "__main__":
    unittest.main()
