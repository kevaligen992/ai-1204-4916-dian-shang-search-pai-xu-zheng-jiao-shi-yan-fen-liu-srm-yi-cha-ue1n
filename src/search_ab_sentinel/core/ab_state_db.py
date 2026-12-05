"""SQLite WAL state database and policy loader for search_ab_sentinel."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import sqlite3
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS exp_layers (
    layer_id TEXT PRIMARY KEY,
    experiment_id TEXT NOT NULL,
    slot_id TEXT NOT NULL,
    layer_salt TEXT NOT NULL,
    control_variant_id TEXT NOT NULL,
    effective_start_ts INTEGER NOT NULL,
    effective_end_ts INTEGER NOT NULL,
    variants_json TEXT NOT NULL,
    crowd_rule_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    version INTEGER NOT NULL DEFAULT 1,
    config_digest TEXT NOT NULL,
    updated_ts INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_exp_layers_slot_status
    ON exp_layers(slot_id, status);

CREATE TABLE IF NOT EXISTS exp_layer_revisions (
    revision_id INTEGER PRIMARY KEY AUTOINCREMENT,
    layer_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    experiment_id TEXT NOT NULL,
    slot_id TEXT NOT NULL,
    layer_salt TEXT NOT NULL,
    variants_json TEXT NOT NULL,
    config_digest TEXT NOT NULL,
    change_reason TEXT NOT NULL,
    committed_ts INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS layer_circuit_states (
    layer_id TEXT PRIMARY KEY,
    state TEXT NOT NULL,
    breaker_epoch INTEGER NOT NULL DEFAULT 0,
    fallback_variant_id TEXT NOT NULL,
    consecutive_breaches INTEGER NOT NULL DEFAULT 0,
    clean_probe_checks INTEGER NOT NULL DEFAULT 0,
    last_chi2_stat REAL NOT NULL DEFAULT 0.0,
    last_p_value REAL NOT NULL DEFAULT 1.0,
    last_reason TEXT NOT NULL DEFAULT 'initial',
    tripped_ts INTEGER,
    updated_ts INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS breaker_transitions (
    transition_id INTEGER PRIMARY KEY AUTOINCREMENT,
    layer_id TEXT NOT NULL,
    from_state TEXT NOT NULL,
    to_state TEXT NOT NULL,
    breaker_epoch INTEGER NOT NULL,
    trigger_reason TEXT NOT NULL,
    chi2_stat REAL NOT NULL,
    p_value REAL NOT NULL,
    transitioned_ts INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS assignment_ledger (
    decision_id TEXT PRIMARY KEY,
    request_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    layer_id TEXT NOT NULL,
    experiment_id TEXT NOT NULL,
    variant_id TEXT NOT NULL,
    bucket_slot INTEGER NOT NULL,
    layer_version INTEGER NOT NULL,
    breaker_epoch INTEGER NOT NULL,
    forced_control_fallback INTEGER NOT NULL,
    crowd_matched INTEGER NOT NULL,
    cache_hit INTEGER NOT NULL,
    catalog_digest TEXT NOT NULL,
    breaker_digest TEXT NOT NULL,
    decided_ts INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_assignment_ledger_layer
    ON assignment_ledger(layer_id, decided_ts);

CREATE TABLE IF NOT EXISTS srm_audit_log (
    check_id TEXT PRIMARY KEY,
    layer_id TEXT NOT NULL,
    check_ts INTEGER NOT NULL,
    total_exposures INTEGER NOT NULL,
    chi2_stat REAL NOT NULL,
    p_value REAL NOT NULL,
    max_relative_drift REAL NOT NULL,
    is_srm_breach INTEGER NOT NULL,
    observed_json TEXT NOT NULL,
    expected_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS reconciliation_runs (
    run_id TEXT PRIMARY KEY,
    created_ts INTEGER NOT NULL,
    total_requests INTEGER NOT NULL,
    total_decisions INTEGER NOT NULL,
    conserved INTEGER NOT NULL,
    report_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS experiment_closure_receipts (
    closure_id TEXT PRIMARY KEY,
    layer_id TEXT NOT NULL,
    experiment_id TEXT NOT NULL,
    control_variant_id TEXT NOT NULL,
    decision TEXT NOT NULL,
    current_decision TEXT,
    decided_ts INTEGER NOT NULL,
    cutoff_ts INTEGER NOT NULL,
    attribution_window_sec INTEGER NOT NULL,
    min_mature_exposures_per_variant INTEGER NOT NULL,
    release_min_relative_lift REAL NOT NULL,
    release_min_wilson_lower_bound REAL NOT NULL,
    breaker_epoch_at_decision INTEGER NOT NULL,
    breaker_state_at_decision TEXT NOT NULL,
    reason_codes_json TEXT NOT NULL,
    late_conversion_recomputed INTEGER NOT NULL DEFAULT 0,
    evidence_digest TEXT NOT NULL,
    maturity_json TEXT NOT NULL,
    bucket_metrics_json TEXT NOT NULL,
    receipt_json TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_closure_receipts_layer
    ON experiment_closure_receipts(layer_id, decided_ts);

CREATE TABLE IF NOT EXISTS experiment_closure_revisions (
    revision_id INTEGER PRIMARY KEY AUTOINCREMENT,
    closure_id TEXT NOT NULL,
    layer_id TEXT NOT NULL,
    from_decision TEXT NOT NULL,
    to_decision TEXT NOT NULL,
    breaker_epoch INTEGER NOT NULL,
    breaker_state TEXT NOT NULL,
    reason TEXT NOT NULL,
    revised_ts INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_closure_revisions_closure
    ON experiment_closure_revisions(closure_id, revision_id);
"""


def compute_canonical_digest(payload: Any) -> str:
    """Compute a deterministic SHA-256 hex digest over canonical JSON."""
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


@dataclass(frozen=True)
class PolicyConfig:
    """Runtime policy thresholds loaded from configs/search_ab_policy.json."""

    hash_buckets_total: int = 10000
    routing_cache_max_entries: int = 4096
    attribution_window_sec: int = 3600
    srm_alpha_threshold: float = 0.001
    srm_min_total_exposures: int = 100
    srm_max_relative_drift: float = 0.05
    smoothing_prior_alpha: float = 0.5
    smoothing_prior_beta: float = 0.5
    z_confidence: float = 1.959963984540054
    consecutive_breaches_to_trip: int = 1
    breaker_cooldown_sec: int = 900
    half_open_probe_ratio: float = 0.1
    probe_clean_checks_to_close: int = 2
    auto_fallback_to_control: bool = True
    conservation_tolerance: int = 0
    export_indent: int = 2
    # Experiment closeout (M7) verdict policy
    closure_min_mature_exposures_per_variant: int = 100
    closure_release_min_relative_lift: float = 0.0
    closure_release_min_wilson_lower_bound: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "hash_buckets_total": self.hash_buckets_total,
            "routing_cache_max_entries": self.routing_cache_max_entries,
            "attribution_window_sec": self.attribution_window_sec,
            "srm_alpha_threshold": self.srm_alpha_threshold,
            "srm_min_total_exposures": self.srm_min_total_exposures,
            "srm_max_relative_drift": self.srm_max_relative_drift,
            "consecutive_breaches_to_trip": self.consecutive_breaches_to_trip,
            "breaker_cooldown_sec": self.breaker_cooldown_sec,
            "half_open_probe_ratio": self.half_open_probe_ratio,
            "probe_clean_checks_to_close": self.probe_clean_checks_to_close,
            "auto_fallback_to_control": self.auto_fallback_to_control,
        }


def load_policy_config(path: str | Path | None = None) -> PolicyConfig:
    """Load policy thresholds from JSON, falling back to safe defaults."""
    candidate = Path(path) if path else Path(
        os.environ.get("SENTINEL_POLICY_PATH", "configs/search_ab_policy.json")
    )
    if not candidate.is_file():
        return PolicyConfig()
    data = json.loads(candidate.read_text(encoding="utf-8"))
    srm = data.get("srm_watchdog") or {}
    breaker = data.get("circuit_breaker") or {}
    ledger = data.get("ledger") or {}
    closure = data.get("closure") or {}
    return PolicyConfig(
        hash_buckets_total=int(data.get("hash_buckets_total", 10000)),
        routing_cache_max_entries=int(data.get("routing_cache_max_entries", 4096)),
        attribution_window_sec=int(data.get("attribution_window_sec", 3600)),
        srm_alpha_threshold=float(srm.get("alpha_threshold", 0.001)),
        srm_min_total_exposures=int(srm.get("min_total_exposures", 100)),
        srm_max_relative_drift=float(srm.get("max_relative_drift", 0.05)),
        smoothing_prior_alpha=float(srm.get("smoothing_prior_alpha", 0.5)),
        smoothing_prior_beta=float(srm.get("smoothing_prior_beta", 0.5)),
        z_confidence=float(srm.get("z_confidence", 1.959963984540054)),
        consecutive_breaches_to_trip=int(breaker.get("consecutive_breaches_to_trip", 1)),
        breaker_cooldown_sec=int(breaker.get("cooldown_sec", 900)),
        half_open_probe_ratio=float(breaker.get("half_open_probe_ratio", 0.1)),
        probe_clean_checks_to_close=int(breaker.get("probe_clean_checks_to_close", 2)),
        auto_fallback_to_control=bool(breaker.get("auto_fallback_to_control", True)),
        conservation_tolerance=int(ledger.get("conservation_tolerance", 0)),
        export_indent=int(ledger.get("export_indent", 2)),
        closure_min_mature_exposures_per_variant=int(
            closure.get("min_mature_exposures_per_variant", 100)
        ),
        closure_release_min_relative_lift=float(
            closure.get("release_min_relative_lift", 0.0)
        ),
        closure_release_min_wilson_lower_bound=float(
            closure.get("release_min_wilson_lower_bound", 0.0)
        ),
    )


class AbStateDB:
    """Thread-safe SQLite WAL database wrapper for experiment state and audit ledgers."""

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self._db_path = str(db_path)
        self._lock = threading.RLock()
        self._memory_conn: sqlite3.Connection | None = None
        if self._db_path != ":memory:":
            parent = Path(self._db_path).parent
            parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @property
    def db_path(self) -> str:
        return self._db_path

    def _open_connection(self) -> sqlite3.Connection:
        if self._db_path == ":memory:":
            if self._memory_conn is None:
                conn = sqlite3.connect(":memory:", check_same_thread=False)
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA foreign_keys=ON;")
                self._memory_conn = conn
            return self._memory_conn
        conn = sqlite3.connect(self._db_path, timeout=10.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _init_schema(self) -> None:
        with self.transaction() as conn:
            conn.executescript(SCHEMA_SQL)

    @contextlib.contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Execute statements inside an atomic SQLite transaction."""
        with self._lock:
            conn = self._open_connection()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                if self._db_path != ":memory:":
                    conn.close()

    @contextlib.contextmanager
    def read_only(self) -> Iterator[sqlite3.Connection]:
        """Open a read connection synchronized with the WAL lock."""
        with self._lock:
            conn = self._open_connection()
            try:
                yield conn
            finally:
                if self._db_path != ":memory:":
                    conn.close()

    def journal_mode(self) -> str:
        with self.read_only() as conn:
            row = conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]).lower() if row else "unknown"

    def close(self) -> None:
        with self._lock:
            if self._memory_conn is not None:
                self._memory_conn.close()
                self._memory_conn = None
