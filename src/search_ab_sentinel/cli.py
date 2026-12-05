"""CLI entrypoint for search_ab_sentinel (demo, degraded, assign, watchdog, ledger)."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from search_ab_sentinel.auto_circuit_breaker import AutoCircuitBreakerService
from search_ab_sentinel.core import AbStateDB, PolicyConfig, load_policy_config
from search_ab_sentinel.crowd_rule_matcher import CrowdRuleMatcherService
from search_ab_sentinel.exp_layer_catalog import ExpLayerCatalogService
from search_ab_sentinel.exposure_attribution import ExposureAttributionService, ExposureRecord
from search_ab_sentinel.salt_hash_assigner import SaltHashAssignerService
from search_ab_sentinel.search_exp_ledger import (
    ExperimentClosureService,
    SearchExpLedgerService,
)
from search_ab_sentinel.srm_chi2_watchdog import SrmChi2WatchdogService


def _project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _load_sample_json(filename: str) -> dict[str, Any]:
    path = _project_root() / "sample_data" / filename
    return json.loads(path.read_text(encoding="utf-8"))


def _load_json_arg(value: str | None) -> Any:
    """Accept either an inline JSON document or a path to a JSON file."""
    if value is None:
        return []
    candidate = Path(value)
    if candidate.is_file():
        return json.loads(candidate.read_text(encoding="utf-8"))
    return json.loads(value)


def _load_closeout_inputs(
    exposures_json: str | None,
    conversions_json: str | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    return _load_json_arg(exposures_json), _load_json_arg(conversions_json)


class SentinelOrchestrator:
    """Wires all 7 domain modules over a shared SQLite WAL database."""

    def __init__(
        self,
        db_path: str | Path = ":memory:",
        policy: PolicyConfig | None = None,
    ) -> None:
        self.policy = policy or load_policy_config(_project_root() / "configs" / "search_ab_policy.json")
        self.db = AbStateDB(db_path=db_path)
        self.catalog = ExpLayerCatalogService(self.db)
        self.crowd = CrowdRuleMatcherService()
        self.attribution = ExposureAttributionService(policy=self.policy)
        self.watchdog = SrmChi2WatchdogService(policy=self.policy)
        self.breaker = AutoCircuitBreakerService(self.db, policy=self.policy)
        self.assigner = SaltHashAssignerService(policy=self.policy, crowd_matcher=self.crowd)
        self.ledger = SearchExpLedgerService(self.db, policy=self.policy)
        self.closure = ExperimentClosureService(self.db, policy=self.policy)

    def bootstrap_sample_catalog(self, now_ts: int = 1764806400) -> dict[str, Any]:
        sample = _load_sample_json("layer_catalog_v1_v2.json")
        snapshot = self.catalog.get_active_snapshot(snapshot_ts=now_ts)
        if not snapshot.layers:
            layers = self.catalog.register_batch(sample["layers_v1"], now_ts=now_ts)
            self.breaker.initialize_layers(layers, now_ts=now_ts)
            snapshot = self.catalog.get_active_snapshot(snapshot_ts=now_ts)
        return snapshot.to_dict()

    def run_demo(self, export_path: str | Path | None = None) -> dict[str, Any]:
        """Run end-to-end orthogonal assignment, SRM trip, cache invalidation, fallback, and reconciliation."""
        catalog_data = _load_sample_json("layer_catalog_v1_v2.json")
        traffic_data = _load_sample_json("search_traffic_normal.json")
        srm_data = _load_sample_json("srm_imbalanced_stream.json")

        base_ts = int(traffic_data["base_ts"])
        layers = self.catalog.register_batch(catalog_data["layers_v1"], now_ts=base_ts - 3600)
        self.breaker.initialize_layers(layers, now_ts=base_ts - 3600)

        cat_snap_v1 = self.catalog.get_active_snapshot(snapshot_ts=base_ts)
        brk_snap_v1 = self.breaker.get_breaker_snapshot(snapshot_ts=base_ts)

        normal_envelopes = self.assigner.assign_batch(
            traffic_data["requests"],
            catalog_snapshot=cat_snap_v1,
            breaker_snapshot=brk_snap_v1,
        )
        # Repeat first request to demonstrate warm routing cache hit before breaker trip
        warm_probe = self.assigner.assign_request(
            traffic_data["requests"][0],
            catalog_snapshot=cat_snap_v1,
            breaker_snapshot=brk_snap_v1,
        )
        self.ledger.record_envelopes(normal_envelopes)

        exposures = [
            ExposureRecord(
                exposure_id=f"exp_{dec.decision_id}",
                request_id=dec.request_id,
                user_id=dec.user_id,
                layer_id=dec.layer_id,
                variant_id=dec.variant_id,
                exposure_ts=dec.decided_ts,
            )
            for env in normal_envelopes
            for dec in env.decisions
        ]
        fine_layer = self.catalog.get_layer("fine_rank_layer")
        assert fine_layer is not None
        attr_report = self.attribution.attribute_for_layer_config(
            fine_layer,
            exposures=exposures,
            conversions=traffic_data["conversion_events"],
        )

        healthy_srm_input = srm_data["healthy_layer_check"]
        healthy_srm = self.watchdog.check_srm(
            layer_id=healthy_srm_input["layer_id"],
            expected_weights_bps=healthy_srm_input["expected_weights_bps"],
            observed_counts=healthy_srm_input["observed_exposure_counts"],
            check_ts=int(srm_data["check_ts"]),
        )
        self.ledger.record_srm_check(healthy_srm)
        recall_layer = self.catalog.get_layer("recall_layer")
        assert recall_layer is not None
        healthy_status, _ = self.breaker.process_srm_report(healthy_srm, layer=recall_layer)

        breach_srm = self.watchdog.check_srm(
            layer_id=srm_data["layer_id"],
            expected_weights_bps=srm_data["expected_weights_bps"],
            observed_counts=srm_data["observed_exposure_counts"],
            check_ts=int(srm_data["check_ts"]),
        )
        self.ledger.record_srm_check(breach_srm)
        tripped_status, trip_transition = self.breaker.process_srm_report(breach_srm, layer=fine_layer)

        # Post-trip routing: breaker digest changed -> cache invalidates -> 100% control fallback on fine_rank_layer
        brk_snap_v2 = self.breaker.get_breaker_snapshot(snapshot_ts=int(srm_data["check_ts"]) + 60)
        post_trip_envelopes = self.assigner.assign_batch(
            srm_data["post_trip_probe_requests"],
            catalog_snapshot=cat_snap_v1,
            breaker_snapshot=brk_snap_v2,
        )
        self.ledger.record_envelopes(post_trip_envelopes)

        reconciliation = self.ledger.reconcile(
            layers=cat_snap_v1.layers,
            attribution_reports=[attr_report],
            now_ts=int(srm_data["check_ts"]) + 120,
        )

        export_info: dict[str, Any] | None = None
        if export_path is not None:
            exp_res = self.ledger.export_reconciliation(
                reconciliation,
                target_path=export_path,
                extra_context={
                    "catalog_digest": cat_snap_v1.catalog_digest,
                    "breaker_digest_before": brk_snap_v1.breaker_digest,
                    "breaker_digest_after": brk_snap_v2.breaker_digest,
                },
            )
            export_info = exp_res.to_dict()

        return {
            "mode": "demo",
            "db_journal_mode": self.db.journal_mode(),
            "catalog_digest": cat_snap_v1.catalog_digest,
            "breaker_digest_transition": {
                "before": brk_snap_v1.breaker_digest,
                "after": brk_snap_v2.breaker_digest,
                "changed": brk_snap_v1.breaker_digest != brk_snap_v2.breaker_digest,
            },
            "warm_cache_probe_hits": sum(1 for d in warm_probe.decisions if d.cache_hit),
            "routing_cache_stats": self.assigner.cache_stats().to_dict(),
            "normal_requests_routed": len(normal_envelopes),
            "attribution_summary": {
                "layer_id": attr_report.layer_id,
                "total_exposures": attr_report.total_exposures,
                "total_attributed": attr_report.total_attributed,
                "total_rejected": attr_report.total_rejected,
                "bucket_metrics": [m.to_dict() for m in attr_report.bucket_metrics],
            },
            "srm_watchdog": {
                "healthy_layer": healthy_srm.to_dict(),
                "healthy_breaker_state": healthy_status.state.value,
                "breached_layer": breach_srm.to_dict(),
                "tripped_breaker_state": tripped_status.to_dict(),
                "transition": trip_transition.to_dict() if trip_transition else None,
            },
            "post_trip_fallback_check": {
                "probe_count": len(post_trip_envelopes),
                "fine_rank_variants": [
                    env.variant_by_layer().get("fine_rank_layer")
                    for env in post_trip_envelopes
                ],
                "all_forced_control": all(
                    dec.variant_id == fine_layer.control_variant_id and dec.forced_control_fallback
                    for env in post_trip_envelopes
                    for dec in env.decisions
                    if dec.layer_id == "fine_rank_layer"
                ),
            },
            "reconciliation": reconciliation.to_dict(),
            "ledger_counts": self.ledger.snapshot_counts().to_dict(),
            "export": export_info,
        }

    def run_degraded(self) -> dict[str, Any]:
        """Run degraded, conflict, anti-leakage, and numerical stability edge cases."""
        catalog_data = _load_sample_json("layer_catalog_v1_v2.json")
        degraded_data = _load_sample_json("degraded_integrity_cases.json")
        num_data = _load_sample_json("numerical_edge_metrics.json")

        base_ts = 1764806400
        self.catalog.register_batch(catalog_data["layers_v1"], now_ts=base_ts)

        # overlapping effective window intercepted; adjacent handoff allowed
        overlap_res = self.catalog.try_register_checked(
            catalog_data["overlap_conflict_candidate"],
            now_ts=base_ts + 10,
        )
        adjacent_res = self.catalog.try_register_checked(
            catalog_data["adjacent_handoff_candidate"],
            now_ts=base_ts + 20,
        )

        # advance v1 -> v2, then reject stale expected_version=1 commit
        v2_res = self.catalog.try_update_checked(
            catalog_data["layer_v2_update"],
            expected_version=1,
            now_ts=base_ts + 30,
        )
        stale_res = self.catalog.try_update_checked(
            degraded_data["stale_version_update"],
            expected_version=1,
            now_ts=base_ts + 40,
        )

        # half-open [start, end) release window boundary validation
        boundary_spec = num_data["half_open_window_boundaries"]
        boundary_probes = self.crowd.probe_window_boundaries(
            windows=boundary_spec["windows"],
            timestamps=[item["ts"] for item in boundary_spec["probe_timestamps"]],
        )

        #  & future conversion leakage quarantine + zero-positive bucket metrics
        leak_attr = self.attribution.attribute_layer(
            layer_id="fine_rank_layer",
            control_variant_id="ctrl_gbdt",
            exposures=degraded_data["leakage_exposures"],
            conversions=degraded_data["leakage_conversions"],
            attribution_window_sec=3600,
            expected_variants=("ctrl_gbdt", "treat_din_transformer"),
        )
        zero_bucket_spec = degraded_data["zero_positive_bucket"]
        zero_bucket_metrics = self.attribution.summarize_counts_safely(
            control_variant_id="ctrl_gbdt",
            bucket_counts=[zero_bucket_spec["control"], zero_bucket_spec["treatment_zero"]],
        )

        # Welford variance on 1e5 + eps large-offset constant-variance series
        offset_spec = num_data["large_offset_constant_variance"]
        welford_effect = self.watchdog.evaluate_metric_effect(
            control_values=offset_spec["control_values"],
            treatment_values=offset_spec["treatment_values"],
        )

        # LogSumExp stability on extreme log-odds (+/-400)
        extreme_spec = num_data["extreme_log_odds_cases"]
        pos_posterior = self.watchdog.evaluate_log_odds_posterior(
            {f"v{i}": val for i, val in enumerate(extreme_spec["positive_extreme"])}
        )
        neg_posterior = self.watchdog.evaluate_log_odds_posterior(
            {f"v{i}": val for i, val in enumerate(extreme_spec["negative_extreme"])}
        )
        mixed_posterior = self.watchdog.evaluate_log_odds_posterior(
            {f"v{i}": val for i, val in enumerate(extreme_spec["mixed_extreme"])}
        )

        # routing cache invalidation across config version digest mutation
        snap_before = self.catalog.get_active_snapshot(snapshot_ts=base_ts + 50)
        brk_snap = self.breaker.get_breaker_snapshot(snapshot_ts=base_ts + 50)
        sample_req = {
            "request_id": "req_cache_1",
            "user_id": "u_cache_probe",
            "query": "trail shoes",
            "category": "apparel",
            "channel": "app_ios",
            "segment": "vip_plus",
            "city_tier": 1,
            "request_ts": 1764900100,
        }
        self.assigner.assign_request(sample_req, snap_before, brk_snap)
        self.assigner.assign_request(sample_req, snap_before, brk_snap)
        stats_before_invalidation = self.assigner.cache_stats()

        self.catalog.update_from_dict(
            {
                **catalog_data["layer_v2_update"],
                "layer_salt": "salt_finerank_2026_beta_v3",
            },
            expected_version=2,
            now_ts=base_ts + 60,
        )
        snap_after = self.catalog.get_active_snapshot(snapshot_ts=base_ts + 60)
        self.assigner.assign_request(sample_req, snap_after, brk_snap)
        stats_after_invalidation = self.assigner.cache_stats()

        return {
            "mode": "degraded",
            "guard_25_overlap_intercepted": overlap_res,
            "guard_25_adjacent_handoff_accepted": adjacent_res["accepted"],
            "guard_26_v2_committed": v2_res["accepted"],
            "guard_26_stale_commit_rejected": stale_res,
            "guard_23_half_open_boundaries": boundary_probes,
            "guard_42_attribution_anti_leakage": {
                "total_attributed": leak_attr.total_attributed,
                "rejected_future_leakage": leak_attr.rejected_future_leakage,
                "rejected_window_expired": leak_attr.rejected_window_expired,
                "rejected_events": [r.to_dict() for r in leak_attr.rejected_events],
            },
            "guard_43_zero_positive_bucket": [m.to_dict() for m in zero_bucket_metrics],
            "guard_31_welford_large_offset": welford_effect.to_dict(),
            "guard_32_logsumexp_extreme_odds": {
                "positive_400": pos_posterior.to_dict(),
                "negative_400": neg_posterior.to_dict(),
                "mixed_400": mixed_posterior.to_dict(),
            },
            "guard_54_cache_invalidation": {
                "before": stats_before_invalidation.to_dict(),
                "after": stats_after_invalidation.to_dict(),
                "invalidations_incremented": (
                    stats_after_invalidation.invalidations > stats_before_invalidation.invalidations
                ),
            },
        }

    def close(self) -> None:
        self.db.close()


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="search_ab_sentinel",
        description="E-commerce search ranking orthogonal A/B assignment and SRM circuit breaker CLI",
    )
    parser.add_argument(
        "--db-path",
        default=None,
        help="Path to SQLite WAL database (default: :memory: for demo/degraded, else SENTINEL_DB_PATH)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_demo = sub.add_parser("demo", help="Run full end-to-end assignment, SRM trip, fallback, and ledger demo")
    p_demo.add_argument("--export-path", default=None, help="Optional path for atomic JSON reconciliation export")

    sub.add_parser("degraded", help="Run degraded conflict, anti-leakage, and numerical stability scenarios")

    p_assign = sub.add_parser("assign", help="Assign a search request across active orthogonal layers")
    p_assign.add_argument("--request-id", default="req_cli_001")
    p_assign.add_argument("--user-id", default="u_cli_1001")
    p_assign.add_argument("--query", default="wireless headphones")
    p_assign.add_argument("--category", default="electronics")
    p_assign.add_argument("--channel", default="app_ios")
    p_assign.add_argument("--segment", default="high_freq")
    p_assign.add_argument("--city-tier", type=int, default=1)
    p_assign.add_argument("--request-ts", type=int, default=1764900100)

    p_watch = sub.add_parser("watchdog", help="Evaluate SRM chi-square test and advance circuit breaker FSM")
    p_watch.add_argument("--layer-id", default="fine_rank_layer")
    p_watch.add_argument("--observed-json", default=None, help="JSON object mapping variant_id -> exposure count")
    p_watch.add_argument("--check-ts", type=int, default=1764903600)

    p_ledger = sub.add_parser("ledger", help="Reconcile SQLite WAL ledger and optionally export atomic JSON")
    p_ledger.add_argument("--export-path", default=None)

    p_close = sub.add_parser(
        "closeout",
        help="Render a mature-window go-live verdict and persist an idempotent closeout receipt",
    )
    p_close.add_argument("--closure-id", required=True, help="Stable closure number (结案号); retries are idempotent")
    p_close.add_argument("--layer-id", default="fine_rank_layer")
    p_close.add_argument("--exposures-json", default=None, help="Path/inline JSON array of exposure records")
    p_close.add_argument("--conversions-json", default=None, help="Path/inline JSON array of conversion events")
    p_close.add_argument("--cutoff-ts", type=int, default=None)
    p_close.add_argument("--now-ts", type=int, default=None)
    p_close.add_argument("--rollback", action="store_true", help="Re-judge an existing receipt to ROLLBACK after a breaker trip")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.db_path is not None:
        resolved_db_path = args.db_path
    elif args.command in ("demo", "degraded"):
        resolved_db_path = ":memory:"
    else:
        resolved_db_path = os.environ.get("SENTINEL_DB_PATH", ":memory:")
    orch = SentinelOrchestrator(db_path=resolved_db_path)
    try:
        if args.command == "demo":
            result = orch.run_demo(export_path=args.export_path)
        elif args.command == "degraded":
            result = orch.run_degraded()
        elif args.command == "assign":
            orch.bootstrap_sample_catalog()
            cat_snap = orch.catalog.get_active_snapshot(snapshot_ts=args.request_ts)
            brk_snap = orch.breaker.get_breaker_snapshot(snapshot_ts=args.request_ts)
            env = orch.assigner.assign_request(
                {
                    "request_id": args.request_id,
                    "user_id": args.user_id,
                    "query": args.query,
                    "category": args.category,
                    "channel": args.channel,
                    "segment": args.segment,
                    "city_tier": args.city_tier,
                    "request_ts": args.request_ts,
                },
                catalog_snapshot=cat_snap,
                breaker_snapshot=brk_snap,
            )
            orch.ledger.record_envelope(env)
            result = {
                "command": "assign",
                "envelope": env.to_dict(),
                "cache_stats": orch.assigner.cache_stats().to_dict(),
            }
        elif args.command == "watchdog":
            orch.bootstrap_sample_catalog()
            layer = orch.catalog.get_layer(args.layer_id)
            if layer is None:
                raise SystemExit(f"unknown layer_id={args.layer_id}")
            if args.observed_json:
                observed = {str(k): int(v) for k, v in json.loads(args.observed_json).items()}
            else:
                srm_sample = _load_sample_json("srm_imbalanced_stream.json")
                observed = dict(srm_sample["observed_exposure_counts"])
            report = orch.watchdog.check_srm(
                layer_id=layer.layer_id,
                expected_weights_bps=layer.expected_weights_bps(),
                observed_counts=observed,
                check_ts=args.check_ts,
            )
            orch.ledger.record_srm_check(report)
            status, transition = orch.breaker.process_srm_report(report, layer=layer)
            result = {
                "command": "watchdog",
                "srm_report": report.to_dict(),
                "breaker_status": status.to_dict(),
                "transition": transition.to_dict() if transition else None,
            }
        elif args.command == "ledger":
            orch.bootstrap_sample_catalog()
            cat_snap = orch.catalog.get_active_snapshot()
            recon = orch.ledger.reconcile(layers=cat_snap.layers)
            export_res = None
            if args.export_path:
                export_res = orch.ledger.export_reconciliation(recon, args.export_path).to_dict()
            result = {
                "command": "ledger",
                "ledger_counts": orch.ledger.snapshot_counts().to_dict(),
                "reconciliation": recon.to_dict(),
                "export": export_res,
            }
        elif args.command == "closeout":
            if args.rollback:
                receipt, revision = orch.closure.apply_post_closeout_rollback(
                    args.closure_id,
                    now_ts=args.now_ts,
                )
                result = {
                    "command": "closeout",
                    "action": "rollback",
                    "receipt": receipt.to_dict(),
                    "revision": revision.to_dict() if revision else None,
                }
            else:
                orch.bootstrap_sample_catalog()
                layer = orch.catalog.get_layer(args.layer_id)
                if layer is None:
                    raise SystemExit(f"unknown layer_id={args.layer_id}")
                exposures, conversions = _load_closeout_inputs(
                    args.exposures_json,
                    args.conversions_json,
                )
                receipt, created = orch.closure.close_experiment(
                    closure_id=args.closure_id,
                    layer_id=layer.layer_id,
                    experiment_id=layer.experiment_id,
                    control_variant_id=layer.control_variant_id,
                    exposures=exposures,
                    conversions=conversions,
                    cutoff_ts=args.cutoff_ts,
                    now_ts=args.now_ts,
                    expected_variants=layer.variant_ids(),
                )
                result = {
                    "command": "closeout",
                    "action": "verdict",
                    "created": created,
                    "receipt": receipt.to_dict(),
                }
        else:
            raise SystemExit(f"unsupported command={args.command}")
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    finally:
        orch.close()


if __name__ == "__main__":
    sys.exit(main())
