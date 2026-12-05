"""Unit tests for M5 srm_chi2_watchdog ( Welford variance,  LogSumExp stability)."""

from __future__ import annotations

import math
import unittest

from search_ab_sentinel.exposure_attribution import ExposureAttributionService
from search_ab_sentinel.srm_chi2_watchdog import SrmChi2WatchdogService


class TestSrmChi2Watchdog(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = SrmChi2WatchdogService()

    def test_srm_chi2_detects_severe_imbalance_and_accepts_balanced_split(self) -> None:
        healthy = self.svc.check_srm(
            layer_id="recall_layer",
            expected_weights_bps={"ctrl": 5000, "treat": 5000},
            observed_counts={"ctrl": 1012, "treat": 988},
            check_ts=1764900000,
        )
        self.assertFalse(healthy.is_srm_breach)
        self.assertEqual(healthy.status, "healthy")
        self.assertGreater(healthy.p_value, 0.5)

        breach = self.svc.check_srm(
            layer_id="fine_rank_layer",
            expected_weights_bps={"ctrl": 5000, "treat": 5000},
            observed_counts={"ctrl": 1260, "treat": 740},
            check_ts=1764900000,
        )
        self.assertTrue(breach.is_srm_breach)
        self.assertEqual(breach.status, "srm_breach")
        self.assertLess(breach.p_value, 1e-12)
        self.assertAlmostEqual(breach.chi2_stat, 135.2, places=4)

    def test_multi_arm_chi2_df2_and_df3_p_values(self) -> None:
        report_3arm = self.svc.check_srm(
            layer_id="rerank_layer",
            expected_weights_bps={"ctrl": 4000, "t1": 3000, "t2": 3000},
            observed_counts={"ctrl": 400, "t1": 300, "t2": 300},
            check_ts=1764900000,
        )
        self.assertEqual(report_3arm.degrees_of_freedom, 2)
        self.assertAlmostEqual(report_3arm.p_value, 1.0, places=6)
        self.assertFalse(report_3arm.is_srm_breach)

        report_4arm = self.svc.check_srm(
            layer_id="quad_layer",
            expected_weights_bps={"v0": 2500, "v1": 2500, "v2": 2500, "v3": 2500},
            observed_counts={"v0": 400, "v1": 200, "v2": 200, "v3": 200},
            check_ts=1764900000,
        )
        self.assertEqual(report_4arm.degrees_of_freedom, 3)
        self.assertTrue(report_4arm.is_srm_breach)
        self.assertLess(report_4arm.p_value, 1e-10)

    def test_insufficient_sample_guard_avoids_false_alarm(self) -> None:
        small = self.svc.check_srm(
            layer_id="fine_rank_layer",
            expected_weights_bps={"ctrl": 5000, "treat": 5000},
            observed_counts={"ctrl": 20, "treat": 5},
            check_ts=1764900000,
            min_total_exposures=100,
        )
        self.assertFalse(small.is_srm_breach)
        self.assertEqual(small.status, "insufficient_sample")

    def test_welford_large_offset_constant_variance_no_cancellation(self) -> None:
        """Welford recurrence preserves exact variance on 1e5 + eps metrics without negative drift."""
        eps = [1e-4, 2e-4, 3e-4, 2e-4, 1e-4, 3e-4, 2e-4, 2e-4]
        shifted = [1e5 + e for e in eps]
        base_stats = self.svc.summarize_metric_welford(eps)
        shifted_stats = self.svc.summarize_metric_welford(shifted)

        self.assertGreater(shifted_stats.variance, 0.0)
        self.assertAlmostEqual(shifted_stats.variance, base_stats.variance, delta=1e-12)
        self.assertAlmostEqual(shifted_stats.mean - 1e5, base_stats.mean, delta=1e-9)

        # Constant large-offset vector must have exact zero variance (never negative)
        const_stats = self.svc.summarize_metric_welford([100000.12345] * 25)
        self.assertEqual(const_stats.variance, 0.0)
        self.assertEqual(const_stats.std_dev, 0.0)

        # Two-sample Welch test on shifted metrics detects true shift cleanly
        treat = [1e5 + e + 3e-4 for e in eps]
        effect = self.svc.evaluate_metric_effect(shifted, treat)
        self.assertAlmostEqual(effect.mean_delta, 3e-4, delta=1e-9)
        self.assertLess(effect.two_sided_p_value, 0.001)
        self.assertTrue(math.isfinite(effect.cohens_d))

    def test_logsumexp_and_sigmoid_stable_at_extreme_log_odds_400(self) -> None:
        """extreme log-odds (+/-400) must normalize via LogSumExp without OverflowError or NaN."""
        pos = self.svc.evaluate_log_odds_posterior({"a": 400.0, "b": 398.5, "c": 401.2})
        self.assertTrue(math.isfinite(pos.log_normalizer))
        self.assertAlmostEqual(sum(pos.posterior_probs.values()), 1.0, places=9)
        self.assertGreater(pos.posterior_probs["c"], pos.posterior_probs["a"])
        self.assertEqual(pos.sigmoid_probs["a"], 1.0)
        self.assertAlmostEqual(pos.log_sigmoid_values["a"], 0.0, places=9)

        neg = self.svc.evaluate_log_odds_posterior({"a": -400.0, "b": -402.0, "c": -399.5})
        self.assertTrue(math.isfinite(neg.log_normalizer))
        self.assertAlmostEqual(sum(neg.posterior_probs.values()), 1.0, places=9)
        self.assertGreater(neg.posterior_probs["c"], neg.posterior_probs["b"])
        self.assertGreaterEqual(neg.sigmoid_probs["a"], 0.0)
        self.assertLess(neg.sigmoid_probs["a"], 1e-100)
        self.assertAlmostEqual(neg.log_sigmoid_values["a"], -400.0, places=6)

        mixed = self.svc.evaluate_log_odds_posterior({"hi": 400.0, "lo": -400.0, "mid": 0.0})
        self.assertAlmostEqual(mixed.posterior_probs["hi"], 1.0, places=9)
        self.assertEqual(mixed.posterior_probs["lo"], 0.0)

    def test_check_srm_directly_from_attribution_report(self) -> None:
        attr_svc = ExposureAttributionService()
        exposures = [
            {
                "exposure_id": f"e_{i}",
                "request_id": f"r_{i}",
                "user_id": f"u_{i}",
                "layer_id": "fine_rank_layer",
                "variant_id": "ctrl_gbdt" if i < 160 else "treat_din",
                "exposure_ts": 1764900000 + i,
            }
            for i in range(200)
        ]
        attr_report = attr_svc.attribute_layer(
            layer_id="fine_rank_layer",
            control_variant_id="ctrl_gbdt",
            exposures=exposures,
            conversions=[],
        )
        srm = self.svc.check_srm_from_attribution(
            attr_report,
            expected_weights_bps={"ctrl_gbdt": 5000, "treat_din": 5000},
            check_ts=1764901000,
        )
        self.assertTrue(srm.is_srm_breach)
        self.assertEqual(srm.total_exposures, 200)


if __name__ == "__main__":
    unittest.main()
