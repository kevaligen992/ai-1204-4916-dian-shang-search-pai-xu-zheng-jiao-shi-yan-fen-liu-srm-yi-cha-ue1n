"""End-to-end integration tests for search_ab_sentinel (cross-module propagation, CLI, HTTP API)."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from search_ab_sentinel.api import SentinelApiApp, dispatch
from search_ab_sentinel.cli import SentinelOrchestrator, main as cli_main


class TestEndToEndSearchAbSentinel(unittest.TestCase):
    def test_full_cross_module_propagation_and_atomic_export(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_file = Path(tmp) / "sentinel_e2e.sqlite3"
            export_file = Path(tmp) / "exports" / "recon.json"
            orch = SentinelOrchestrator(db_path=db_file)
            try:
                result = orch.run_demo(export_path=export_file)
                self.assertEqual(result["db_journal_mode"], "wal")
                self.assertTrue(result["breaker_digest_transition"]["changed"])
                self.assertTrue(result["srm_watchdog"]["breached_layer"]["is_srm_breach"])
                self.assertEqual(result["srm_watchdog"]["tripped_breaker_state"]["state"], "TRIPPED")
                self.assertEqual(result["srm_watchdog"]["healthy_breaker_state"], "CLOSED")
                self.assertTrue(result["post_trip_fallback_check"]["all_forced_control"])
                self.assertGreaterEqual(result["routing_cache_stats"]["invalidations"], 1)
                self.assertTrue(result["reconciliation"]["conserved"])
                self.assertTrue(export_file.is_file())
            finally:
                orch.close()

    def test_cli_demo_and_degraded_emit_valid_json(self) -> None:
        buf_demo = io.StringIO()
        with redirect_stdout(buf_demo):
            rc_demo = cli_main(["--db-path", ":memory:", "demo"])
        self.assertEqual(rc_demo, 0)
        demo_json = json.loads(buf_demo.getvalue())
        self.assertEqual(demo_json["mode"], "demo")
        self.assertTrue(demo_json["reconciliation"]["conserved"])

        buf_deg = io.StringIO()
        with redirect_stdout(buf_deg):
            rc_deg = cli_main(["--db-path", ":memory:", "degraded"])
        self.assertEqual(rc_deg, 0)
        deg_json = json.loads(buf_deg.getvalue())
        self.assertEqual(deg_json["mode"], "degraded")
        self.assertFalse(deg_json["guard_25_overlap_intercepted"]["accepted"])
        self.assertTrue(deg_json["guard_25_adjacent_handoff_accepted"])
        self.assertFalse(deg_json["guard_26_stale_commit_rejected"]["accepted"])
        self.assertEqual(deg_json["guard_42_attribution_anti_leakage"]["rejected_future_leakage"], 1)
        self.assertTrue(deg_json["guard_54_cache_invalidation"]["invalidations_incremented"])

    def test_cli_assign_watchdog_and_ledger_subcommands(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "cli_flow.sqlite3")
            out_assign = io.StringIO()
            with redirect_stdout(out_assign):
                rc1 = cli_main(["--db-path", db_path, "assign", "--user-id", "u_cli_42", "--request-id", "r_cli_42"])
            self.assertEqual(rc1, 0)
            assign_data = json.loads(out_assign.getvalue())
            self.assertEqual(assign_data["command"], "assign")
            self.assertEqual(len(assign_data["envelope"]["decisions"]), 3)

            out_watch = io.StringIO()
            with redirect_stdout(out_watch):
                rc2 = cli_main(["--db-path", db_path, "watchdog", "--layer-id", "fine_rank_layer"])
            self.assertEqual(rc2, 0)
            watch_data = json.loads(out_watch.getvalue())
            self.assertEqual(watch_data["breaker_status"]["state"], "TRIPPED")

            out_ledger = io.StringIO()
            with redirect_stdout(out_ledger):
                rc3 = cli_main(["--db-path", db_path, "ledger"])
            self.assertEqual(rc3, 0)
            ledger_data = json.loads(out_ledger.getvalue())
            self.assertTrue(ledger_data["reconciliation"]["conserved"])
            self.assertEqual(ledger_data["ledger_counts"]["unique_requests"], 1)

    def test_http_dispatch_healthz_routes_and_full_api_workflow(self) -> None:
        app = SentinelApiApp(db_path=":memory:", bootstrap_sample=True)
        try:
            code_h, body_h = dispatch("GET", "/healthz", app=app)
            self.assertEqual(code_h, 200)
            self.assertEqual(body_h["status"], "ok")

            code_r, body_r = dispatch("GET", "/routes", app=app)
            self.assertEqual(code_r, 200)
            paths = {item["path"] for item in body_r["routes"]}
            self.assertIn("/api/v1/assign", paths)
            self.assertIn("/api/v1/watchdog/srm", paths)

            code_a, body_a = dispatch(
                "POST",
                "/api/v1/assign",
                {
                    "request_id": "api_req_1",
                    "user_id": "u_api_1",
                    "query": "laptop stand",
                    "category": "electronics",
                    "channel": "app_ios",
                    "segment": "vip_plus",
                    "city_tier": 1,
                    "request_ts": 1764900100,
                },
                app=app,
            )
            self.assertEqual(code_a, 200)
            self.assertIn("fine_rank_layer", body_a["envelope"]["layer_variants"])

            code_w, body_w = dispatch(
                "POST",
                "/api/v1/watchdog/srm",
                {
                    "layer_id": "fine_rank_layer",
                    "observed_counts": {"ctrl_gbdt": 1350, "treat_din_transformer": 650},
                    "check_ts": 1764903600,
                },
                app=app,
            )
            self.assertEqual(code_w, 200)
            self.assertEqual(body_w["breaker_status"]["state"], "TRIPPED")

            code_l, body_l = dispatch("GET", "/api/v1/ledger/reconcile", app=app)
            self.assertEqual(code_l, 200)
            self.assertTrue(body_l["reconciliation"]["conserved"])
        finally:
            app.close()

    def test_http_dispatch_conflict_status_codes_for_overlap_and_stale_version(self) -> None:
        app = SentinelApiApp(db_path=":memory:", bootstrap_sample=True)
        try:
            code_ov, body_ov = dispatch(
                "POST",
                "/api/v1/layers",
                {
                    "layer_id": "conflict_layer",
                    "experiment_id": "exp_conflict",
                    "slot_id": "slot_finerank_main",
                    "layer_salt": "salt_c",
                    "control_variant_id": "ctrl_gbdt",
                    "effective_start_ts": 1764900000,
                    "effective_end_ts": 1765500000,
                    "variants": [
                        {"variant_id": "ctrl_gbdt", "weight_bps": 5000},
                        {"variant_id": "treat_x", "weight_bps": 5000},
                    ],
                },
                app=app,
            )
            self.assertEqual(code_ov, 409)
            self.assertEqual(body_ov["error_type"], "window_overlap_conflict")

            code_st, body_st = dispatch(
                "POST",
                "/api/v1/layers/update",
                {
                    "layer_id": "fine_rank_layer",
                    "expected_version": 99,
                    "experiment_id": "exp_finerank_ltr_v1",
                    "slot_id": "slot_finerank_main",
                    "layer_salt": "salt_stale",
                    "control_variant_id": "ctrl_gbdt",
                    "effective_start_ts": 1764806400,
                    "effective_end_ts": 1765411200,
                    "variants": [
                        {"variant_id": "ctrl_gbdt", "weight_bps": 5000},
                        {"variant_id": "treat_din_transformer", "weight_bps": 5000},
                    ],
                },
                app=app,
            )
            self.assertEqual(code_st, 409)
            self.assertEqual(body_st["error_type"], "stale_version_conflict")
        finally:
            app.close()


if __name__ == "__main__":
    unittest.main()
