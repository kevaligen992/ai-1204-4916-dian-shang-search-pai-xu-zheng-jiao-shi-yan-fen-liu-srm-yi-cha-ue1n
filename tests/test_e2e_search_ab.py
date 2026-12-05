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

    def _build_mature_closure_payload(self, closure_id: str, base_ts: int = 1_764_900_000) -> dict:
        per_variant = 12
        window = 3600
        exposures = []
        conversions = []
        for i in range(per_variant):
            exposures.append(
                {
                    "exposure_id": f"e_ctrl_{i}",
                    "request_id": f"req_e_ctrl_{i}",
                    "user_id": f"u_ctrl_{i}",
                    "layer_id": "fine_rank_layer",
                    "variant_id": "ctrl_gbdt",
                    "exposure_ts": base_ts + i,
                }
            )
            exposures.append(
                {
                    "exposure_id": f"e_treat_{i}",
                    "request_id": f"req_e_treat_{i}",
                    "user_id": f"u_treat_{i}",
                    "layer_id": "fine_rank_layer",
                    "variant_id": "treat_din_transformer",
                    "exposure_ts": base_ts + i,
                }
            )
        for i in range(10):
            conversions.append(
                {
                    "event_id": f"c_t_{i}",
                    "user_id": f"u_treat_{i}",
                    "request_id": f"req_e_treat_{i}",
                    "event_type": "order",
                    "event_ts": base_ts + 500 + i,
                    "gmv": 120.0,
                }
            )
        for i in range(2):
            conversions.append(
                {
                    "event_id": f"c_c_{i}",
                    "user_id": f"u_ctrl_{i}",
                    "request_id": f"req_e_ctrl_{i}",
                    "event_type": "order",
                    "event_ts": base_ts + 500 + i,
                    "gmv": 80.0,
                }
            )
        return {
            "closure_id": closure_id,
            "layer_id": "fine_rank_layer",
            "exposures": exposures,
            "conversions": conversions,
            "cutoff_ts": base_ts + window + 1000,
            "attribution_window_sec": window,
        }

    def test_http_closeout_verdict_idempotent_receipt_and_breaker_rollback(self) -> None:
        app = SentinelApiApp(db_path=":memory:", bootstrap_sample=True)
        try:
            code_r, body_r = dispatch("GET", "/routes", app=app)
            self.assertEqual(code_r, 200)
            paths = {item["path"] for item in body_r["routes"]}
            self.assertIn("/api/v1/closure/decide", paths)
            self.assertIn("/api/v1/closure/rollback", paths)

            payload = self._build_mature_closure_payload("close_e2e_1")
            code_c1, body_c1 = dispatch("POST", "/api/v1/closure/decide", payload, app=app)
            self.assertEqual(code_c1, 200)
            self.assertTrue(body_c1["created"])
            receipt = body_c1["receipt"]
            self.assertEqual(receipt["closure_id"], "close_e2e_1")
            self.assertIn(receipt["decision"], ("RELEASE", "PENDING"))
            self.assertEqual(receipt["maturity"]["mature_exposures"], 24)
            self.assertEqual(receipt["maturity"]["immature_exposures"], 0)

            # Same closure number retry must not create a second receipt.
            code_c2, body_c2 = dispatch("POST", "/api/v1/closure/decide", payload, app=app)
            self.assertEqual(code_c2, 200)
            self.assertFalse(body_c2["created"])
            self.assertEqual(body_c2["receipt"]["evidence_digest"], receipt["evidence_digest"])

            code_list, body_list = dispatch(
                "GET", "/api/v1/closure/receipts?closure_id=close_e2e_1", app=app
            )
            self.assertEqual(code_list, 200)
            self.assertEqual(body_list["receipt"]["closure_id"], "close_e2e_1")

            # Trip the layer breaker, then re-judge the receipt to rollback.
            code_trip, body_trip = dispatch(
                "POST",
                "/api/v1/breakers/reset",
                {"layer_id": "fine_rank_layer", "action": "trip"},
                app=app,
            )
            self.assertEqual(code_trip, 200)
            self.assertEqual(body_trip["breaker_status"]["state"], "TRIPPED")

            code_rb, body_rb = dispatch(
                "POST",
                "/api/v1/closure/rollback",
                {"closure_id": "close_e2e_1"},
                app=app,
            )
            self.assertEqual(code_rb, 200)
            self.assertIsNotNone(body_rb["revision"])
            self.assertEqual(body_rb["receipt"]["current_decision"], "ROLLBACK")
            self.assertEqual(body_rb["receipt"]["effective_decision"], "ROLLBACK")
            # Original verdict/evidence retained on the same receipt.
            self.assertEqual(body_rb["receipt"]["decision"], receipt["decision"])
            self.assertEqual(body_rb["receipt"]["evidence_digest"], receipt["evidence_digest"])

            # Rollback retry is a no-op (no extra revision).
            code_rb2, body_rb2 = dispatch(
                "POST",
                "/api/v1/closure/rollback",
                {"closure_id": "close_e2e_1"},
                app=app,
            )
            self.assertEqual(code_rb2, 200)
            self.assertIsNone(body_rb2["revision"])
            self.assertEqual(len(body_rb2["receipt"]["revisions"]), 1)

            # Unknown closure number yields 404.
            code_missing, _ = dispatch(
                "GET", "/api/v1/closure/receipts?closure_id=nope", app=app
            )
            self.assertEqual(code_missing, 404)
        finally:
            app.close()

    def test_http_closeout_pending_windows_immature_and_unknown_layer(self) -> None:
        app = SentinelApiApp(db_path=":memory:", bootstrap_sample=True)
        try:
            base_ts = 1_764_900_000
            payload = {
                "closure_id": "close_e2e_pending",
                "layer_id": "fine_rank_layer",
                "exposures": [
                    {
                        "exposure_id": "e_fresh",
                        "request_id": "req_fresh",
                        "user_id": "u_fresh",
                        "layer_id": "fine_rank_layer",
                        "variant_id": "ctrl_gbdt",
                        "exposure_ts": base_ts,
                    }
                ],
                "conversions": [],
                "cutoff_ts": base_ts + 10,
                "attribution_window_sec": 3600,
            }
            code_c, body_c = dispatch("POST", "/api/v1/closure/decide", payload, app=app)
            self.assertEqual(code_c, 200)
            self.assertEqual(body_c["receipt"]["decision"], "PENDING")
            self.assertEqual(body_c["receipt"]["maturity"]["mature_exposures"], 0)
            self.assertEqual(body_c["receipt"]["maturity"]["immature_exposures"], 1)

            code_unknown, body_unknown = dispatch(
                "POST",
                "/api/v1/closure/decide",
                {**payload, "closure_id": "close_x", "layer_id": "ghost_layer"},
                app=app,
            )
            self.assertEqual(code_unknown, 404)
            self.assertIn("not found", body_unknown["error"])
        finally:
            app.close()

    def test_cli_closeout_verdict_then_breaker_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "closure_flow.sqlite3")
            base_ts = 1_764_900_000
            exposures = []
            conversions = []
            for i in range(12):
                exposures.append(
                    {
                        "exposure_id": f"e_ctrl_{i}",
                        "request_id": f"req_e_ctrl_{i}",
                        "user_id": f"u_ctrl_{i}",
                        "layer_id": "fine_rank_layer",
                        "variant_id": "ctrl_gbdt",
                        "exposure_ts": base_ts + i,
                    }
                )
                exposures.append(
                    {
                        "exposure_id": f"e_treat_{i}",
                        "request_id": f"req_e_treat_{i}",
                        "user_id": f"u_treat_{i}",
                        "layer_id": "fine_rank_layer",
                        "variant_id": "treat_din_transformer",
                        "exposure_ts": base_ts + i,
                    }
                )
            for i in range(10):
                conversions.append(
                    {
                        "event_id": f"c_t_{i}",
                        "user_id": f"u_treat_{i}",
                        "request_id": f"req_e_treat_{i}",
                        "event_type": "order",
                        "event_ts": base_ts + 400 + i,
                        "gmv": 120.0,
                    }
                )
            exp_path = Path(tmp) / "exposures.json"
            conv_path = Path(tmp) / "conversions.json"
            exp_path.write_text(json.dumps(exposures), encoding="utf-8")
            conv_path.write_text(json.dumps(conversions), encoding="utf-8")

            out_first = io.StringIO()
            with redirect_stdout(out_first):
                rc1 = cli_main(
                    [
                        "--db-path", db_path, "closeout",
                        "--closure-id", "close_cli_1",
                        "--layer-id", "fine_rank_layer",
                        "--exposures-json", str(exp_path),
                        "--conversions-json", str(conv_path),
                        "--cutoff-ts", str(base_ts + 4600),
                    ]
                )
            self.assertEqual(rc1, 0)
            first = json.loads(out_first.getvalue())
            self.assertEqual(first["command"], "closeout")
            self.assertTrue(first["created"])
            self.assertEqual(first["receipt"]["maturity"]["mature_exposures"], 24)

            # Idempotent retry of the same closure number.
            out_retry = io.StringIO()
            with redirect_stdout(out_retry):
                rc2 = cli_main(
                    [
                        "--db-path", db_path, "closeout",
                        "--closure-id", "close_cli_1",
                        "--layer-id", "fine_rank_layer",
                        "--exposures-json", str(exp_path),
                        "--conversions-json", str(conv_path),
                        "--cutoff-ts", str(base_ts + 9999),
                    ]
                )
            self.assertEqual(rc2, 0)
            retry = json.loads(out_retry.getvalue())
            self.assertFalse(retry["created"])
            self.assertEqual(
                retry["receipt"]["evidence_digest"], first["receipt"]["evidence_digest"]
            )

            # Trip the breaker, then re-judge via the rollback flag.
            out_trip = io.StringIO()
            with redirect_stdout(out_trip):
                cli_main(["--db-path", db_path, "watchdog", "--layer-id", "fine_rank_layer"])
            out_rb = io.StringIO()
            with redirect_stdout(out_rb):
                rc3 = cli_main(
                    [
                        "--db-path", db_path, "closeout",
                        "--closure-id", "close_cli_1",
                        "--rollback",
                    ]
                )
            self.assertEqual(rc3, 0)
            rolled = json.loads(out_rb.getvalue())
            self.assertEqual(rolled["action"], "rollback")
            self.assertEqual(rolled["receipt"]["effective_decision"], "ROLLBACK")
            self.assertIsNotNone(rolled["revision"])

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
