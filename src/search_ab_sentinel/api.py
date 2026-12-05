"""Stdlib ThreadingHTTPServer HTTP API and pure dispatch router for search_ab_sentinel."""

from __future__ import annotations

import json
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlparse

from search_ab_sentinel.cli import SentinelOrchestrator
from search_ab_sentinel.exp_layer_catalog import (
    LayerValidationError,
    StaleVersionConflictError,
    WindowOverlapConflictError,
)


ROUTE_TABLE = [
    {"method": "GET", "path": "/healthz", "description": "Service and SQLite WAL liveness check"},
    {"method": "GET", "path": "/routes", "description": "List all registered HTTP API endpoints"},
    {"method": "GET", "path": "/api/v1/layers", "description": "Get active orthogonal experiment layer catalog snapshot"},
    {"method": "POST", "path": "/api/v1/layers", "description": "Register a new orthogonal layer with overlap interception"},
    {"method": "POST", "path": "/api/v1/layers/update", "description": "Update an existing layer with optimistic version lock"},
    {"method": "POST", "path": "/api/v1/assign", "description": "Assign a search request across orthogonal layers"},
    {"method": "POST", "path": "/api/v1/attribution", "description": "Run causal exposure-to-conversion attribution"},
    {"method": "POST", "path": "/api/v1/watchdog/srm", "description": "Run SRM chi-square audit and advance circuit breaker FSM"},
    {"method": "GET", "path": "/api/v1/breakers", "description": "Inspect persisted circuit breaker states and transitions"},
    {"method": "POST", "path": "/api/v1/breakers/reset", "description": "Manually reset or trip a layer circuit breaker"},
    {"method": "GET", "path": "/api/v1/ledger/reconcile", "description": "Run traffic conservation reconciliation over SQLite WAL"},
    {"method": "POST", "path": "/api/v1/closure/decide", "description": "Render a mature-window go-live verdict and persist an idempotent closeout receipt"},
    {"method": "GET", "path": "/api/v1/closure/receipts", "description": "List closeout receipts, optionally filtered by layer_id or closure_id"},
    {"method": "POST", "path": "/api/v1/closure/rollback", "description": "Re-judge a closeout receipt to ROLLBACK after its layer breaker trips"},
    {"method": "POST", "path": "/api/v1/demo/run", "description": "Execute end-to-end demonstration pipeline in an isolated store"},
]


class SentinelApiApp:
    """Testable HTTP API dispatcher backed by SentinelOrchestrator."""

    def __init__(self, db_path: str = ":memory:", bootstrap_sample: bool = True) -> None:
        self.orchestrator = SentinelOrchestrator(db_path=db_path)
        if bootstrap_sample:
            self.orchestrator.bootstrap_sample_catalog()

    def dispatch(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        """Pure request dispatcher usable by both ThreadingHTTPServer and unit tests."""
        verb = method.upper().strip()
        clean_path = urlparse(path).path.rstrip("/") or "/"
        body = payload or {}

        try:
            if verb == "GET" and clean_path == "/healthz":
                return 200, {
                    "status": "ok",
                    "service": "search_ab_sentinel",
                    "journal_mode": self.orchestrator.db.journal_mode(),
                    "ledger_counts": self.orchestrator.ledger.snapshot_counts().to_dict(),
                }

            if verb == "GET" and clean_path == "/routes":
                return 200, {"service": "search_ab_sentinel", "routes": ROUTE_TABLE}

            if verb == "GET" and clean_path == "/api/v1/layers":
                snap = self.orchestrator.catalog.get_active_snapshot()
                return 200, snap.to_dict()

            if verb == "POST" and clean_path == "/api/v1/layers":
                stored = self.orchestrator.catalog.register_from_dict(body)
                self.orchestrator.breaker.initialize_layers([stored])
                return 201, {"layer": stored.to_dict()}

            if verb == "POST" and clean_path == "/api/v1/layers/update":
                if "expected_version" not in body:
                    return 400, {"error": "expected_version is required for optimistic locking"}
                updated = self.orchestrator.catalog.update_from_dict(
                    body,
                    expected_version=int(body["expected_version"]),
                )
                return 200, {"layer": updated.to_dict()}

            if verb == "POST" and clean_path == "/api/v1/assign":
                req_ts = int(body.get("request_ts", 1764900100))
                cat_snap = self.orchestrator.catalog.get_active_snapshot(snapshot_ts=req_ts)
                brk_snap = self.orchestrator.breaker.get_breaker_snapshot(snapshot_ts=req_ts)
                envelope = self.orchestrator.assigner.assign_request(body, cat_snap, brk_snap)
                self.orchestrator.ledger.record_envelope(envelope)
                return 200, {
                    "envelope": envelope.to_dict(),
                    "cache_stats": self.orchestrator.assigner.cache_stats().to_dict(),
                }

            if verb == "POST" and clean_path == "/api/v1/attribution":
                layer_id = str(body["layer_id"])
                layer = self.orchestrator.catalog.get_layer(layer_id)
                control_id = str(
                    body.get("control_variant_id")
                    or (layer.control_variant_id if layer is not None else "")
                )
                if not control_id:
                    return 400, {"error": f"control_variant_id required for unknown layer_id={layer_id}"}
                report = self.orchestrator.attribution.attribute_layer(
                    layer_id=layer_id,
                    control_variant_id=control_id,
                    exposures=list(body.get("exposures", [])),
                    conversions=list(body.get("conversions", [])),
                    attribution_window_sec=body.get("attribution_window_sec"),
                    expected_variants=layer.variant_ids() if layer is not None else (),
                )
                return 200, report.to_dict()

            if verb == "POST" and clean_path == "/api/v1/watchdog/srm":
                layer_id = str(body["layer_id"])
                layer = self.orchestrator.catalog.get_layer(layer_id)
                if layer is None:
                    return 404, {"error": f"layer_id={layer_id} not found"}
                expected_weights = body.get("expected_weights_bps") or layer.expected_weights_bps()
                observed = {str(k): int(v) for k, v in dict(body["observed_counts"]).items()}
                srm_report = self.orchestrator.watchdog.check_srm(
                    layer_id=layer_id,
                    expected_weights_bps={str(k): int(v) for k, v in expected_weights.items()},
                    observed_counts=observed,
                    check_ts=body.get("check_ts"),
                    alpha_threshold=body.get("alpha_threshold"),
                    min_total_exposures=body.get("min_total_exposures"),
                )
                self.orchestrator.ledger.record_srm_check(srm_report)
                status, transition = self.orchestrator.breaker.process_srm_report(srm_report, layer=layer)
                return 200, {
                    "srm_report": srm_report.to_dict(),
                    "breaker_status": status.to_dict(),
                    "transition": transition.to_dict() if transition else None,
                }

            if verb == "GET" and clean_path == "/api/v1/breakers":
                snap = self.orchestrator.breaker.get_breaker_snapshot()
                transitions = [t.to_dict() for t in self.orchestrator.breaker.list_transitions()]
                return 200, {
                    "snapshot": snap.to_dict(),
                    "transitions": transitions,
                }

            if verb == "POST" and clean_path == "/api/v1/breakers/reset":
                layer_id = str(body["layer_id"])
                layer = self.orchestrator.catalog.get_layer(layer_id)
                if layer is None:
                    return 404, {"error": f"layer_id={layer_id} not found"}
                action = str(body.get("action", "reset")).lower()
                reason = str(body.get("reason", f"api_{action}"))
                if action == "trip":
                    status, trans = self.orchestrator.breaker.manual_trip(
                        layer_id=layer_id,
                        control_variant_id=layer.control_variant_id,
                        reason=reason,
                    )
                else:
                    status, trans = self.orchestrator.breaker.manual_reset(
                        layer_id=layer_id,
                        control_variant_id=layer.control_variant_id,
                        reason=reason,
                    )
                return 200, {
                    "breaker_status": status.to_dict(),
                    "transition": trans.to_dict() if trans else None,
                }

            if verb == "GET" and clean_path == "/api/v1/ledger/reconcile":
                cat_snap = self.orchestrator.catalog.get_active_snapshot()
                recon = self.orchestrator.ledger.reconcile(layers=cat_snap.layers)
                return 200, {
                    "reconciliation": recon.to_dict(),
                    "ledger_counts": self.orchestrator.ledger.snapshot_counts().to_dict(),
                }

            if verb == "POST" and clean_path == "/api/v1/closure/decide":
                closure_id = str(body["closure_id"])
                layer_id = str(body.get("layer_id", "fine_rank_layer"))
                layer = self.orchestrator.catalog.get_layer(layer_id)
                if layer is None:
                    return 404, {"error": f"layer_id={layer_id} not found"}
                receipt, created = self.orchestrator.closure.close_experiment(
                    closure_id=closure_id,
                    layer_id=layer.layer_id,
                    experiment_id=layer.experiment_id,
                    control_variant_id=layer.control_variant_id,
                    exposures=list(body.get("exposures", [])),
                    conversions=list(body.get("conversions", [])),
                    cutoff_ts=body.get("cutoff_ts"),
                    now_ts=body.get("now_ts"),
                    attribution_window_sec=body.get("attribution_window_sec"),
                    expected_variants=layer.variant_ids(),
                )
                return 200, {
                    "created": created,
                    "receipt": receipt.to_dict(),
                }

            if verb == "GET" and clean_path == "/api/v1/closure/receipts":
                query = urlparse(path).query
                params = dict(item.split("=", 1) for item in query.split("&") if "=" in item)
                closure_id = params.get("closure_id")
                if closure_id:
                    receipt = self.orchestrator.closure.get_receipt(closure_id)
                    if receipt is None:
                        return 404, {"error": f"closure_id={closure_id} not found"}
                    return 200, {"receipt": receipt.to_dict()}
                layer_id = params.get("layer_id")
                receipts = self.orchestrator.closure.list_receipts(layer_id=layer_id)
                return 200, {"receipts": [item.to_dict() for item in receipts]}

            if verb == "POST" and clean_path == "/api/v1/closure/rollback":
                closure_id = str(body["closure_id"])
                try:
                    receipt, revision = self.orchestrator.closure.apply_post_closeout_rollback(
                        closure_id,
                        reason=str(body.get("reason", "post_closeout_breaker_tripped")),
                        now_ts=body.get("now_ts"),
                    )
                except KeyError as exc:
                    return 404, {"error": str(exc)}
                except ValueError as exc:
                    return 409, {"error": str(exc)}
                return 200, {
                    "receipt": receipt.to_dict(),
                    "revision": revision.to_dict() if revision else None,
                }

            if verb == "POST" and clean_path == "/api/v1/demo/run":
                ephemeral = SentinelOrchestrator(db_path=":memory:")
                try:
                    return 200, ephemeral.run_demo()
                finally:
                    ephemeral.close()

            return 404, {"error": f"route not found: {verb} {clean_path}"}
        except WindowOverlapConflictError as exc:
            return 409, exc.to_dict()
        except StaleVersionConflictError as exc:
            return 409, exc.to_dict()
        except (LayerValidationError, KeyError, ValueError, TypeError) as exc:
            return 400, {"error": str(exc)}

    def close(self) -> None:
        self.orchestrator.close()


_DEFAULT_APP: SentinelApiApp | None = None


def dispatch(
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
    app: SentinelApiApp | None = None,
) -> tuple[int, dict[str, Any]]:
    """Module-level pure HTTP dispatch function for tests and embedded integrations."""
    global _DEFAULT_APP
    target = app
    if target is None:
        if _DEFAULT_APP is None:
            _DEFAULT_APP = SentinelApiApp(db_path=":memory:", bootstrap_sample=True)
        target = _DEFAULT_APP
    return target.dispatch(method, path, payload)


def make_handler(app: SentinelApiApp) -> type[BaseHTTPRequestHandler]:
    class SentinelRequestHandler(BaseHTTPRequestHandler):
        def _send_json(self, status_code: int, data: dict[str, Any]) -> None:
            raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _read_json_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0:
                return {}
            raw = self.rfile.read(length)
            return json.loads(raw.decode("utf-8"))

        def do_GET(self) -> None:  # noqa: N802
            code, data = app.dispatch("GET", self.path, None)
            self._send_json(code, data)

        def do_POST(self) -> None:  # noqa: N802
            try:
                body = self._read_json_body()
            except json.JSONDecodeError as exc:
                self._send_json(400, {"error": f"invalid json body: {exc}"})
                return
            code, data = app.dispatch("POST", self.path, body)
            self._send_json(code, data)

        def log_message(self, format: str, *args: Any) -> None:
            return

    return SentinelRequestHandler


def create_server(
    host: str = "0.0.0.0",
    port: int = 8000,
    db_path: str = ":memory:",
) -> tuple[ThreadingHTTPServer, SentinelApiApp]:
    app = SentinelApiApp(db_path=db_path, bootstrap_sample=True)
    server = ThreadingHTTPServer((host, port), make_handler(app))
    return server, app


def main() -> int:
    host = os.environ.get("SENTINEL_HOST", "0.0.0.0")
    port = int(os.environ.get("SENTINEL_PORT", "8000"))
    db_path = os.environ.get("SENTINEL_DB_PATH", "data/search_ab_sentinel.sqlite3")
    server, app = create_server(host=host, port=port, db_path=db_path)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        app.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
