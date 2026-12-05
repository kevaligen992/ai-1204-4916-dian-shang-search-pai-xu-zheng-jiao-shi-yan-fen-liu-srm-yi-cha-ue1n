"""Unit tests for M4 exposure_attribution ( anti-leakage,  zero-positive safety)."""

from __future__ import annotations

import math
import unittest

from search_ab_sentinel.exposure_attribution import ExposureAttributionService


class TestExposureAttribution(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = ExposureAttributionService()

    def test_rejects_future_conversion_leakage_by_request_id(self) -> None:
        """conversions occurring before exposure_ts must be strictly quarantined."""
        exposures = [
            {
                "exposure_id": "e1",
                "request_id": "req_1",
                "user_id": "u_1",
                "layer_id": "fine_rank_layer",
                "variant_id": "ctrl_gbdt",
                "exposure_ts": 10000,
            }
        ]
        conversions = [
            {
                "event_id": "c_future_leak",
                "user_id": "u_1",
                "request_id": "req_1",
                "event_type": "order",
                "event_ts": 9995,
                "gmv": 500.0,
            },
            {
                "event_id": "c_valid",
                "user_id": "u_1",
                "request_id": "req_1",
                "event_type": "order",
                "event_ts": 10060,
                "gmv": 200.0,
            },
        ]
        report = self.svc.attribute_layer(
            layer_id="fine_rank_layer",
            control_variant_id="ctrl_gbdt",
            exposures=exposures,
            conversions=conversions,
            attribution_window_sec=3600,
        )
        self.assertEqual(report.total_attributed, 1)
        self.assertEqual(report.rejected_future_leakage, 1)
        self.assertEqual(report.attributed_events[0].event_id, "c_valid")
        self.assertEqual(report.rejected_events[0].reason, "future_conversion_leakage")

    def test_point_in_time_last_touch_never_leaks_future_exposure(self) -> None:
        """user-level attribution must bind to the latest prior exposure, never a future exposure."""
        exposures = [
            {
                "exposure_id": "e_early",
                "request_id": "req_a",
                "user_id": "u_7",
                "layer_id": "fine_rank_layer",
                "variant_id": "ctrl_gbdt",
                "exposure_ts": 1000,
            },
            {
                "exposure_id": "e_later",
                "request_id": "req_b",
                "user_id": "u_7",
                "layer_id": "fine_rank_layer",
                "variant_id": "treat_din",
                "exposure_ts": 2000,
            },
        ]
        conversions = [
            {
                "event_id": "c_mid",
                "user_id": "u_7",
                "request_id": None,
                "event_type": "order",
                "event_ts": 1500,
                "gmv": 120.0,
            },
            {
                "event_id": "c_before_all",
                "user_id": "u_7",
                "request_id": None,
                "event_type": "order",
                "event_ts": 900,
                "gmv": 80.0,
            },
        ]
        report = self.svc.attribute_layer(
            layer_id="fine_rank_layer",
            control_variant_id="ctrl_gbdt",
            exposures=exposures,
            conversions=conversions,
            attribution_window_sec=3600,
        )
        self.assertEqual(report.total_attributed, 1)
        self.assertEqual(report.attributed_events[0].exposure_id, "e_early")
        self.assertEqual(report.attributed_events[0].variant_id, "ctrl_gbdt")
        self.assertEqual(report.rejected_future_leakage, 1)

    def test_attribution_window_half_open_expiry_rejected(self) -> None:
        exposures = [
            {
                "exposure_id": "e1",
                "request_id": "req_1",
                "user_id": "u_1",
                "layer_id": "recall_layer",
                "variant_id": "ctrl_bm25",
                "exposure_ts": 5000,
            }
        ]
        conversions = [
            {"event_id": "c_edge_ok", "user_id": "u_1", "request_id": "req_1", "event_type": "order", "event_ts": 5599, "gmv": 50.0},
            {"event_id": "c_edge_expired", "user_id": "u_1", "request_id": "req_1", "event_type": "order", "event_ts": 5600, "gmv": 99.0},
        ]
        report = self.svc.attribute_layer(
            layer_id="recall_layer",
            control_variant_id="ctrl_bm25",
            exposures=exposures,
            conversions=conversions,
            attribution_window_sec=600,
        )
        self.assertEqual(report.total_attributed, 1)
        self.assertEqual(report.rejected_window_expired, 1)

    def test_zero_positive_treatment_bucket_safe_metrics(self) -> None:
        """zero conversions in treatment must produce finite Wilson CI, smoothed CVR, and no ZeroDivisionError."""
        summaries = self.svc.summarize_counts_safely(
            control_variant_id="ctrl_gbdt",
            bucket_counts=[
                {"variant_id": "ctrl_gbdt", "exposures": 200, "conversions": 20, "total_gmv": 4000.0},
                {"variant_id": "treat_zero", "exposures": 200, "conversions": 0, "total_gmv": 0.0},
            ],
        )
        by_id = {m.variant_id: m for m in summaries}
        treat = by_id["treat_zero"]
        self.assertTrue(treat.degraded_zero_positive)
        self.assertEqual(treat.raw_cvr, 0.0)
        self.assertEqual(treat.avg_order_value, 0.0)
        self.assertGreater(treat.smoothed_cvr, 0.0)
        self.assertGreaterEqual(treat.wilson_ci_low, 0.0)
        self.assertGreater(treat.wilson_ci_high, 0.0)
        self.assertTrue(math.isfinite(treat.wilson_ci_high))
        self.assertEqual(treat.lift_status, "zero_positive_treatment")
        self.assertAlmostEqual(treat.relative_lift_vs_control or 0.0, -1.0, places=6)

    def test_zero_positive_control_baseline_guards_relative_lift(self) -> None:
        """zero conversions in control baseline must set relative_lift_vs_control=None instead of dividing by zero."""
        summaries = self.svc.summarize_counts_safely(
            control_variant_id="ctrl_zero",
            bucket_counts=[
                {"variant_id": "ctrl_zero", "exposures": 100, "conversions": 0, "total_gmv": 0.0},
                {"variant_id": "treat_pos", "exposures": 100, "conversions": 5, "total_gmv": 500.0},
                {"variant_id": "treat_empty", "exposures": 0, "conversions": 0, "total_gmv": 0.0},
            ],
        )
        by_id = {m.variant_id: m for m in summaries}
        self.assertIsNone(by_id["treat_pos"].relative_lift_vs_control)
        self.assertEqual(by_id["treat_pos"].lift_status, "zero_baseline_guard")
        self.assertTrue(by_id["treat_empty"].degraded_zero_positive)
        self.assertEqual(by_id["treat_empty"].wilson_ci_high, 0.0)

    def test_duplicate_conversion_event_deduplicated(self) -> None:
        exposures = [
            {
                "exposure_id": "e1",
                "request_id": "req_1",
                "user_id": "u_1",
                "layer_id": "fine_rank_layer",
                "variant_id": "ctrl_gbdt",
                "exposure_ts": 1000,
            }
        ]
        conversions = [
            {"event_id": "dup_1", "user_id": "u_1", "request_id": "req_1", "event_type": "order", "event_ts": 1050, "gmv": 100.0},
            {"event_id": "dup_1", "user_id": "u_1", "request_id": "req_1", "event_type": "order", "event_ts": 1050, "gmv": 100.0},
        ]
        report = self.svc.attribute_layer(
            layer_id="fine_rank_layer",
            control_variant_id="ctrl_gbdt",
            exposures=exposures,
            conversions=conversions,
        )
        self.assertEqual(report.total_attributed, 1)
        self.assertEqual(report.total_rejected, 1)
        self.assertEqual(report.rejected_events[0].reason, "duplicate_event_id")


if __name__ == "__main__":
    unittest.main()
