"""SQLite WAL ledger persistence, traffic conservation reconciliation, and atomic JSON export."""

from __future__ import annotations

import hashlib
import json
import os
import time
import uuid
from collections import defaultdict
from pathlib import Path
from typing import Any

from search_ab_sentinel.core import AbStateDB, PolicyConfig
from search_ab_sentinel.exp_layer_catalog.contracts import LayerConfig
from search_ab_sentinel.exposure_attribution.contracts import AttributionReport
from search_ab_sentinel.salt_hash_assigner.contracts import (
    AssignmentEnvelope,
    LayerAssignmentDecision,
)
from search_ab_sentinel.srm_chi2_watchdog.contracts import SrmCheckReport

from .contracts import (
    LayerConservationSummary,
    LedgerExportResult,
    LedgerSnapshotSummary,
    ReconciliationReport,
)


def atomic_write_json(target_path: str | Path, payload: dict[str, Any], indent: int = 2) -> tuple[int, str]:
    """Write JSON atomically via temp file + fsync + os.replace to prevent partial writes."""
    dest = Path(target_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, ensure_ascii=False, indent=indent, sort_keys=True) + "\n"
    raw_bytes = serialized.encode("utf-8")
    tmp_name = f".{dest.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    tmp_path = dest.parent / tmp_name

    try:
        with open(tmp_path, "wb") as handle:
            handle.write(raw_bytes)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, dest)
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise

    digest = hashlib.sha256(raw_bytes).hexdigest()
    return len(raw_bytes), digest


class SearchExpLedgerStore:
    """SQLite WAL ledger storing routing decisions, SRM audits, and conservation proofs."""

    def __init__(self, db: AbStateDB, policy: PolicyConfig | None = None) -> None:
        self._db = db
        self._policy = policy or PolicyConfig()

    def record_decisions(self, decisions: list[LayerAssignmentDecision]) -> int:
        """Persist assignment decisions idempotently in a single SQLite WAL transaction."""
        if not decisions:
            return 0
        inserted = 0
        with self._db.transaction() as conn:
            for dec in decisions:
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO assignment_ledger (
                        decision_id, request_id, user_id, layer_id, experiment_id,
                        variant_id, bucket_slot, layer_version, breaker_epoch,
                        forced_control_fallback, crowd_matched, cache_hit,
                        catalog_digest, breaker_digest, decided_ts
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        dec.decision_id,
                        dec.request_id,
                        dec.user_id,
                        dec.layer_id,
                        dec.experiment_id,
                        dec.variant_id,
                        dec.bucket_slot,
                        dec.layer_version,
                        dec.breaker_epoch,
                        1 if dec.forced_control_fallback else 0,
                        1 if dec.crowd_matched else 0,
                        1 if dec.cache_hit else 0,
                        dec.catalog_digest,
                        dec.breaker_digest,
                        dec.decided_ts,
                    ),
                )
                inserted += cur.rowcount
        return inserted

    def record_envelopes(self, envelopes: list[AssignmentEnvelope]) -> int:
        flat: list[LayerAssignmentDecision] = []
        for env in envelopes:
            flat.extend(env.decisions)
        return self.record_decisions(flat)

    def record_srm_check(self, report: SrmCheckReport) -> bool:
        """Persist an SRM chi-square check report into srm_audit_log."""
        observed = {item.variant_id: item.observed_count for item in report.variant_drifts}
        expected = {item.variant_id: round(item.expected_count, 4) for item in report.variant_drifts}
        with self._db.transaction() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO srm_audit_log (
                    check_id, layer_id, check_ts, total_exposures,
                    chi2_stat, p_value, max_relative_drift, is_srm_breach,
                    observed_json, expected_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    report.check_id,
                    report.layer_id,
                    report.check_ts,
                    report.total_exposures,
                    report.chi2_stat,
                    report.p_value,
                    report.max_relative_drift,
                    1 if report.is_srm_breach else 0,
                    json.dumps(observed, sort_keys=True),
                    json.dumps(expected, sort_keys=True),
                ),
            )
            return cur.rowcount == 1

    def reconcile_conservation(
        self,
        layers: tuple[LayerConfig, ...] | list[LayerConfig],
        attribution_reports: list[AttributionReport] | None = None,
        now_ts: int | None = None,
    ) -> ReconciliationReport:
        """Verify traffic conservation invariants across SQLite WAL assignment and audit tables."""
        ts = int(now_ts if now_ts is not None else time.time())
        run_id = f"recon_{ts}_{uuid.uuid4().hex[:8]}"
        control_by_layer = {layer.layer_id: layer.control_variant_id for layer in layers}

        with self._db.read_only() as conn:
            decision_rows = conn.execute("SELECT * FROM assignment_ledger ORDER BY decided_ts ASC").fetchall()
            srm_rows = conn.execute("SELECT layer_id, is_srm_breach FROM srm_audit_log").fetchall()
            trans_rows = conn.execute("SELECT layer_id FROM breaker_transitions").fetchall()

        unique_requests = {str(row["request_id"]) for row in decision_rows}
        rows_by_layer: dict[str, list[Any]] = defaultdict(list)
        for row in decision_rows:
            rows_by_layer[str(row["layer_id"])].append(row)

        srm_total_by_layer: dict[str, int] = defaultdict(int)
        srm_breach_by_layer: dict[str, int] = defaultdict(int)
        for row in srm_rows:
            lid = str(row["layer_id"])
            srm_total_by_layer[lid] += 1
            if int(row["is_srm_breach"]) == 1:
                srm_breach_by_layer[lid] += 1

        trans_by_layer: dict[str, int] = defaultdict(int)
        for row in trans_rows:
            trans_by_layer[str(row["layer_id"])] += 1

        all_layer_ids = sorted(set(control_by_layer.keys()) | set(rows_by_layer.keys()))
        summaries: list[LayerConservationSummary] = []
        overall_conserved = True

        for lid in all_layer_ids:
            lrows = rows_by_layer.get(lid, [])
            ctrl_vid = control_by_layer.get(lid, "")
            total_dec = len(lrows)
            matched_cnt = 0
            unmatched_cnt = 0
            fallback_cnt = 0
            cache_hit_cnt = 0
            variant_counts: dict[str, int] = defaultdict(int)
            anomalies: list[str] = []

            for row in lrows:
                vid = str(row["variant_id"])
                variant_counts[vid] += 1
                if int(row["crowd_matched"]) == 1:
                    matched_cnt += 1
                else:
                    unmatched_cnt += 1
                if int(row["forced_control_fallback"]) == 1:
                    fallback_cnt += 1
                    if ctrl_vid and vid != ctrl_vid:
                        anomalies.append(
                            f"fallback_routed_to_non_control:decision={row['decision_id']},variant={vid}"
                        )
                if int(row["cache_hit"]) == 1:
                    cache_hit_cnt += 1

            sum_variants = sum(variant_counts.values())
            if abs(sum_variants - total_dec) > self._policy.conservation_tolerance:
                anomalies.append(f"variant_sum_mismatch:{sum_variants}!={total_dec}")
            if matched_cnt + unmatched_cnt != total_dec:
                anomalies.append(f"crowd_partition_mismatch:{matched_cnt}+{unmatched_cnt}!={total_dec}")
            if ctrl_vid and fallback_cnt > variant_counts.get(ctrl_vid, 0):
                anomalies.append(f"fallback_exceeds_control_count:{fallback_cnt}>{variant_counts.get(ctrl_vid, 0)}")

            layer_ok = len(anomalies) == 0
            if not layer_ok:
                overall_conserved = False

            summaries.append(
                LayerConservationSummary(
                    layer_id=lid,
                    control_variant_id=ctrl_vid,
                    total_decisions=total_dec,
                    crowd_matched_decisions=matched_cnt,
                    crowd_unmatched_decisions=unmatched_cnt,
                    forced_control_fallbacks=fallback_cnt,
                    cache_hit_decisions=cache_hit_cnt,
                    variant_counts=dict(sorted(variant_counts.items())),
                    srm_checks_recorded=srm_total_by_layer.get(lid, 0),
                    srm_breaches_recorded=srm_breach_by_layer.get(lid, 0),
                    breaker_transitions_recorded=trans_by_layer.get(lid, 0),
                    conserved=layer_ok,
                    anomalies=tuple(anomalies),
                )
            )

        attr_checks: dict[str, dict[str, Any]] = {}
        for attr in attribution_reports or []:
            exp_sum = sum(attr.exposure_counts.values())
            exp_conserved = exp_sum == attr.total_exposures
            conv_conserved = (
                len(attr.attributed_events) == attr.total_attributed
                and len(attr.rejected_events) == attr.total_rejected
            )
            attr_ok = exp_conserved and conv_conserved
            if not attr_ok:
                overall_conserved = False
            attr_checks[attr.layer_id] = {
                "exposure_sum": exp_sum,
                "total_exposures": attr.total_exposures,
                "total_attributed": attr.total_attributed,
                "total_rejected": attr.total_rejected,
                "rejected_future_leakage": attr.rejected_future_leakage,
                "conserved": attr_ok,
            }

        report = ReconciliationReport(
            run_id=run_id,
            created_ts=ts,
            total_unique_requests=len(unique_requests),
            total_decisions=len(decision_rows),
            conserved=overall_conserved,
            layer_summaries=tuple(summaries),
            attribution_checks=attr_checks,
        )

        with self._db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO reconciliation_runs (
                    run_id, created_ts, total_requests, total_decisions, conserved, report_json
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    report.run_id,
                    report.created_ts,
                    report.total_unique_requests,
                    report.total_decisions,
                    1 if report.conserved else 0,
                    json.dumps(report.to_dict(), ensure_ascii=False),
                ),
            )
        return report

    def snapshot_counts(self) -> LedgerSnapshotSummary:
        with self._db.read_only() as conn:
            assign_cnt = int(conn.execute("SELECT COUNT(*) FROM assignment_ledger").fetchone()[0])
            req_cnt = int(conn.execute("SELECT COUNT(DISTINCT request_id) FROM assignment_ledger").fetchone()[0])
            srm_cnt = int(conn.execute("SELECT COUNT(*) FROM srm_audit_log").fetchone()[0])
            trans_cnt = int(conn.execute("SELECT COUNT(*) FROM breaker_transitions").fetchone()[0])
            recon_cnt = int(conn.execute("SELECT COUNT(*) FROM reconciliation_runs").fetchone()[0])
        return LedgerSnapshotSummary(
            assignment_rows=assign_cnt,
            unique_requests=req_cnt,
            srm_audit_rows=srm_cnt,
            breaker_transition_rows=trans_cnt,
            reconciliation_run_rows=recon_cnt,
        )

    def export_report_atomic(
        self,
        report: ReconciliationReport,
        target_path: str | Path,
        extra_context: dict[str, Any] | None = None,
    ) -> LedgerExportResult:
        """Atomically persist a reconciliation report + metadata to JSON."""
        payload = {
            "schema": "search_ab_sentinel.reconciliation.v1",
            "reconciliation": report.to_dict(),
            "ledger_counts": self.snapshot_counts().to_dict(),
            "extra_context": extra_context or {},
        }
        size, digest = atomic_write_json(target_path, payload, indent=self._policy.export_indent)
        return LedgerExportResult(
            export_path=str(Path(target_path)),
            bytes_written=size,
            sha256_digest=digest,
            run_id=report.run_id,
            conserved=report.conserved,
        )
