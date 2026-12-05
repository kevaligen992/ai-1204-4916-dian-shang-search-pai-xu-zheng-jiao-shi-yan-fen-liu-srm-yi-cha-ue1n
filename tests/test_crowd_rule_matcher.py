"""Unit tests for M3 crowd_rule_matcher ( half-open [start, end) release window boundaries)."""

from __future__ import annotations

import unittest

from search_ab_sentinel.crowd_rule_matcher import (
    CrowdRuleMatcherService,
    CrowdRuleValidationError,
    ReleaseWindow,
)


def _req(
    user_id: str = "u_1001",
    channel: str = "app_ios",
    segment: str = "high_freq",
    category: str = "electronics",
    city_tier: int = 1,
    request_ts: int = 1764850000,
) -> dict:
    return {
        "request_id": f"req_{user_id}_{request_ts}",
        "user_id": user_id,
        "query": "wireless keyboard",
        "category": category,
        "channel": channel,
        "segment": segment,
        "city_tier": city_tier,
        "request_ts": request_ts,
    }


class TestCrowdRuleMatcher(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = CrowdRuleMatcherService()

    def test_half_open_window_exact_boundaries(self) -> None:
        """[start, end) includes start_ts and strictly excludes end_ts without double membership."""
        windows = [
            ReleaseWindow(window_id="stage_1", start_ts=1000, end_ts=2000, ramp_bps=5000),
            ReleaseWindow(window_id="stage_2", start_ts=2000, end_ts=3000, ramp_bps=10000),
        ]
        probes = self.svc.probe_window_boundaries(windows, [999, 1000, 1999, 2000, 2999, 3000])
        matched = [p["matched_window_id"] for p in probes]
        self.assertEqual(matched, [None, "stage_1", "stage_1", "stage_2", "stage_2", None])

        # Verify at exact boundary ts=2000, stage_1 is False and stage_2 is True (never both)
        boundary_2000 = probes[3]["membership_flags"]
        self.assertFalse(boundary_2000["stage_1"])
        self.assertTrue(boundary_2000["stage_2"])

    def test_rejects_inverted_and_overlapping_release_windows(self) -> None:
        """malformed or overlapping rollout windows must raise CrowdRuleValidationError."""
        with self.assertRaises(CrowdRuleValidationError):
            self.svc.probe_window_boundaries(
                [ReleaseWindow(window_id="bad", start_ts=2000, end_ts=2000, ramp_bps=10000)],
                [2000],
            )
        with self.assertRaises(CrowdRuleValidationError):
            self.svc.probe_window_boundaries(
                [
                    ReleaseWindow(window_id="w1", start_ts=1000, end_ts=2001, ramp_bps=5000),
                    ReleaseWindow(window_id="w2", start_ts=2000, end_ts=3000, ramp_bps=10000),
                ],
                [2000],
            )

    def test_channel_segment_city_and_excluded_category_filters(self) -> None:
        rule = {
            "rule_id": "rule_mobile_core",
            "allowed_channels": ["app_ios", "app_android"],
            "allowed_segments": ["vip_plus", "high_freq"],
            "allowed_city_tiers": [1, 2],
            "excluded_categories": ["restricted_pharma"],
        }
        ok = self.svc.match_request(_req(channel="app_ios", segment="vip_plus", city_tier=1), rule)
        self.assertTrue(ok.matched)

        bad_chan = self.svc.match_request(_req(channel="mini_app", segment="vip_plus"), rule)
        self.assertFalse(bad_chan.matched)
        self.assertIn("channel:mini_app", bad_chan.failed_predicates)

        bad_cat = self.svc.match_request(_req(category="restricted_pharma"), rule)
        self.assertFalse(bad_cat.matched)
        self.assertIn("excluded_category:restricted_pharma", bad_cat.failed_predicates)

    def test_whitelist_and_blacklist_precedence(self) -> None:
        rule = {
            "rule_id": "rule_overrides",
            "allowed_channels": ["app_ios"],
            "whitelist_users": ["u_qa_white", "u_both"],
            "blacklist_users": ["u_both", "u_blocked"],
            "release_windows": [{"window_id": "w1", "start_ts": 1000, "end_ts": 2000, "ramp_bps": 10000}],
        }
        # Blacklist takes strict precedence over whitelist
        both = self.svc.match_request(_req(user_id="u_both", request_ts=1500), rule)
        self.assertFalse(both.matched)
        self.assertEqual(both.reason, "user_blacklisted")

        # Whitelist bypasses channel filter while staying inside layer effective window
        white = self.svc.match_request(_req(user_id="u_qa_white", channel="web_h5", request_ts=1500), rule, layer_window=(1000, 2000))
        self.assertTrue(white.matched)
        self.assertEqual(white.reason, "user_whitelisted")

    def test_partial_ramp_quota_deterministic_holdout(self) -> None:
        rule = {
            "rule_id": "rule_ramp_50",
            "release_windows": [{"window_id": "w50", "start_ts": 1000, "end_ts": 2000, "ramp_bps": 5000}],
        }
        reqs = [_req(user_id=f"u_ramp_{i}", request_ts=1500) for i in range(400)]
        results = self.svc.match_batch(reqs, rule)
        matched_cnt = sum(1 for r in results if r.matched)
        self.assertGreater(matched_cnt, 150)
        self.assertLess(matched_cnt, 250)

    def test_layer_effective_window_half_open_enforced(self) -> None:
        rule = {"rule_id": "rule_open"}
        at_start = self.svc.match_request(_req(request_ts=1000), rule, layer_window=(1000, 2000))
        at_end = self.svc.match_request(_req(request_ts=2000), rule, layer_window=(1000, 2000))
        self.assertTrue(at_start.matched)
        self.assertFalse(at_end.matched)
        self.assertEqual(at_end.reason, "outside_layer_effective_window")


if __name__ == "__main__":
    unittest.main()
