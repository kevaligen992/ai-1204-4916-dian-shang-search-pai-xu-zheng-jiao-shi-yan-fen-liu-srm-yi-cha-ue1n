"""SQLite WAL-backed finite state machine for automatic SRM circuit breaking."""

from __future__ import annotations

import time
from typing import Any

from search_ab_sentinel.core import AbStateDB, PolicyConfig, compute_canonical_digest
from search_ab_sentinel.srm_chi2_watchdog.contracts import SrmCheckReport

from .contracts import (
    BreakerSnapshot,
    BreakerState,
    BreakerTransition,
    LayerBreakerStatus,
)


def _row_to_status(row: Any) -> LayerBreakerStatus:
    return LayerBreakerStatus(
        layer_id=str(row["layer_id"]),
        state=BreakerState(str(row["state"])),
        breaker_epoch=int(row["breaker_epoch"]),
        fallback_variant_id=str(row["fallback_variant_id"]),
        consecutive_breaches=int(row["consecutive_breaches"]),
        clean_probe_checks=int(row["clean_probe_checks"]),
        last_chi2_stat=float(row["last_chi2_stat"]),
        last_p_value=float(row["last_p_value"]),
        last_reason=str(row["last_reason"]),
        tripped_ts=int(row["tripped_ts"]) if row["tripped_ts"] is not None else None,
        updated_ts=int(row["updated_ts"]),
    )


class CircuitBreakerFSM:
    """Persisted FSM governing CLOSED -> TRIPPED -> HALF_OPEN -> CLOSED transitions."""

    def __init__(self, db: AbStateDB, policy: PolicyConfig | None = None) -> None:
        self._db = db
        self._policy = policy or PolicyConfig()

    def ensure_layer_initialized(
        self,
        layer_id: str,
        control_variant_id: str,
        now_ts: int | None = None,
    ) -> LayerBreakerStatus:
        """Create a CLOSED circuit breaker record for a layer if not yet tracked."""
        ts = int(now_ts if now_ts is not None else time.time())
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM layer_circuit_states WHERE layer_id = ?",
                (layer_id,),
            ).fetchone()
            if row is not None:
                if str(row["fallback_variant_id"]) != control_variant_id:
                    conn.execute(
                        "UPDATE layer_circuit_states SET fallback_variant_id = ?, updated_ts = ? WHERE layer_id = ?",
                        (control_variant_id, ts, layer_id),
                    )
                    row = conn.execute(
                        "SELECT * FROM layer_circuit_states WHERE layer_id = ?",
                        (layer_id,),
                    ).fetchone()
                return _row_to_status(row)

            conn.execute(
                """
                INSERT INTO layer_circuit_states (
                    layer_id, state, breaker_epoch, fallback_variant_id,
                    consecutive_breaches, clean_probe_checks, last_chi2_stat,
                    last_p_value, last_reason, tripped_ts, updated_ts
                ) VALUES (?, ?, 0, ?, 0, 0, 0.0, 1.0, 'initialized', NULL, ?)
                """,
                (layer_id, BreakerState.CLOSED.value, control_variant_id, ts),
            )
            created = conn.execute(
                "SELECT * FROM layer_circuit_states WHERE layer_id = ?",
                (layer_id,),
            ).fetchone()
            return _row_to_status(created)

    def apply_srm_report(
        self,
        report: SrmCheckReport,
        control_variant_id: str,
    ) -> tuple[LayerBreakerStatus, BreakerTransition | None]:
        """Advance the circuit breaker state machine using an SRM check report."""
        ts = report.check_ts
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM layer_circuit_states WHERE layer_id = ?",
                (report.layer_id,),
            ).fetchone()
            if row is None:
                conn.execute(
                    """
                    INSERT INTO layer_circuit_states (
                        layer_id, state, breaker_epoch, fallback_variant_id,
                        consecutive_breaches, clean_probe_checks, last_chi2_stat,
                        last_p_value, last_reason, tripped_ts, updated_ts
                    ) VALUES (?, ?, 0, ?, 0, 0, 0.0, 1.0, 'initialized', NULL, ?)
                    """,
                    (report.layer_id, BreakerState.CLOSED.value, control_variant_id, ts),
                )
                row = conn.execute(
                    "SELECT * FROM layer_circuit_states WHERE layer_id = ?",
                    (report.layer_id,),
                ).fetchone()

            current = _row_to_status(row)
            next_state = current.state
            next_epoch = current.breaker_epoch
            breaches = current.consecutive_breaches
            clean_probes = current.clean_probe_checks
            tripped_ts = current.tripped_ts
            reason = f"srm_status:{report.status}"

            if report.status == "insufficient_sample":
                reason = "insufficient_sample_noop"
            elif report.is_srm_breach:
                breaches += 1
                clean_probes = 0
                if current.state == BreakerState.CLOSED:
                    if breaches >= self._policy.consecutive_breaches_to_trip:
                        next_state = BreakerState.TRIPPED
                        next_epoch += 1
                        tripped_ts = ts
                        reason = (
                            f"srm_breach_tripped:chi2={report.chi2_stat:.4f},"
                            f"p={report.p_value:.3e},drift={report.max_relative_drift:.4f}"
                        )
                elif current.state == BreakerState.HALF_OPEN:
                    next_state = BreakerState.TRIPPED
                    next_epoch += 1
                    tripped_ts = ts
                    reason = f"half_open_probe_failed:p={report.p_value:.3e}"
                else:
                    reason = f"already_tripped_breach:p={report.p_value:.3e}"
            else:
                breaches = 0
                if current.state == BreakerState.TRIPPED:
                    elapsed = ts - (tripped_ts or ts)
                    if elapsed >= self._policy.breaker_cooldown_sec:
                        next_state = BreakerState.HALF_OPEN
                        next_epoch += 1
                        clean_probes = 1
                        reason = "cooldown_elapsed_entering_half_open"
                    else:
                        reason = "tripped_cooldown_active"
                elif current.state == BreakerState.HALF_OPEN:
                    clean_probes += 1
                    if clean_probes >= self._policy.probe_clean_checks_to_close:
                        next_state = BreakerState.CLOSED
                        next_epoch += 1
                        clean_probes = 0
                        tripped_ts = None
                        reason = "half_open_probe_recovered_closed"
                    else:
                        reason = f"half_open_clean_probe_{clean_probes}"
                else:
                    reason = "healthy_closed"

            conn.execute(
                """
                UPDATE layer_circuit_states
                SET state = ?, breaker_epoch = ?, fallback_variant_id = ?,
                    consecutive_breaches = ?, clean_probe_checks = ?,
                    last_chi2_stat = ?, last_p_value = ?, last_reason = ?,
                    tripped_ts = ?, updated_ts = ?
                WHERE layer_id = ?
                """,
                (
                    next_state.value,
                    next_epoch,
                    control_variant_id,
                    breaches,
                    clean_probes,
                    report.chi2_stat,
                    report.p_value,
                    reason,
                    tripped_ts,
                    ts,
                    report.layer_id,
                ),
            )

            transition: BreakerTransition | None = None
            if next_state != current.state:
                cur = conn.execute(
                    """
                    INSERT INTO breaker_transitions (
                        layer_id, from_state, to_state, breaker_epoch,
                        trigger_reason, chi2_stat, p_value, transitioned_ts
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        report.layer_id,
                        current.state.value,
                        next_state.value,
                        next_epoch,
                        reason,
                        report.chi2_stat,
                        report.p_value,
                        ts,
                    ),
                )
                transition = BreakerTransition(
                    transition_id=int(cur.lastrowid),
                    layer_id=report.layer_id,
                    from_state=current.state,
                    to_state=next_state,
                    breaker_epoch=next_epoch,
                    trigger_reason=reason,
                    chi2_stat=report.chi2_stat,
                    p_value=report.p_value,
                    transitioned_ts=ts,
                )

            updated_row = conn.execute(
                "SELECT * FROM layer_circuit_states WHERE layer_id = ?",
                (report.layer_id,),
            ).fetchone()
            return _row_to_status(updated_row), transition

    def force_state(
        self,
        layer_id: str,
        target_state: BreakerState,
        control_variant_id: str,
        reason: str,
        now_ts: int | None = None,
    ) -> tuple[LayerBreakerStatus, BreakerTransition | None]:
        """Manually trip or reset a layer breaker while incrementing breaker_epoch."""
        ts = int(now_ts if now_ts is not None else time.time())
        current = self.ensure_layer_initialized(layer_id, control_variant_id, now_ts=ts)
        with self._db.transaction() as conn:
            next_epoch = current.breaker_epoch + (1 if target_state != current.state else 0)
            tripped_ts = ts if target_state == BreakerState.TRIPPED else None
            conn.execute(
                """
                UPDATE layer_circuit_states
                SET state = ?, breaker_epoch = ?, fallback_variant_id = ?,
                    consecutive_breaches = 0, clean_probe_checks = 0,
                    last_reason = ?, tripped_ts = ?, updated_ts = ?
                WHERE layer_id = ?
                """,
                (
                    target_state.value,
                    next_epoch,
                    control_variant_id,
                    reason,
                    tripped_ts,
                    ts,
                    layer_id,
                ),
            )
            transition: BreakerTransition | None = None
            if target_state != current.state:
                cur = conn.execute(
                    """
                    INSERT INTO breaker_transitions (
                        layer_id, from_state, to_state, breaker_epoch,
                        trigger_reason, chi2_stat, p_value, transitioned_ts
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        layer_id,
                        current.state.value,
                        target_state.value,
                        next_epoch,
                        reason,
                        current.last_chi2_stat,
                        current.last_p_value,
                        ts,
                    ),
                )
                transition = BreakerTransition(
                    transition_id=int(cur.lastrowid),
                    layer_id=layer_id,
                    from_state=current.state,
                    to_state=target_state,
                    breaker_epoch=next_epoch,
                    trigger_reason=reason,
                    chi2_stat=current.last_chi2_stat,
                    p_value=current.last_p_value,
                    transitioned_ts=ts,
                )
            updated = conn.execute(
                "SELECT * FROM layer_circuit_states WHERE layer_id = ?",
                (layer_id,),
            ).fetchone()
            return _row_to_status(updated), transition

    def get_status(self, layer_id: str) -> LayerBreakerStatus | None:
        with self._db.read_only() as conn:
            row = conn.execute(
                "SELECT * FROM layer_circuit_states WHERE layer_id = ?",
                (layer_id,),
            ).fetchone()
            return _row_to_status(row) if row is not None else None

    def load_snapshot(self, snapshot_ts: int | None = None) -> BreakerSnapshot:
        """Load all persisted circuit breaker states and compute a cache-busting digest."""
        ts = int(snapshot_ts if snapshot_ts is not None else time.time())
        with self._db.read_only() as conn:
            rows = conn.execute(
                "SELECT * FROM layer_circuit_states ORDER BY layer_id ASC"
            ).fetchall()
        states = tuple(_row_to_status(row) for row in rows)
        digest_input = [
            {
                "layer_id": st.layer_id,
                "state": st.state.value,
                "breaker_epoch": st.breaker_epoch,
                "fallback_variant_id": st.fallback_variant_id,
            }
            for st in states
        ]
        breaker_digest = compute_canonical_digest(digest_input)
        return BreakerSnapshot(states=states, breaker_digest=breaker_digest, snapshot_ts=ts)

    def list_transitions(self, layer_id: str | None = None) -> list[BreakerTransition]:
        with self._db.read_only() as conn:
            if layer_id:
                rows = conn.execute(
                    "SELECT * FROM breaker_transitions WHERE layer_id = ? ORDER BY transition_id ASC",
                    (layer_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM breaker_transitions ORDER BY transition_id ASC"
                ).fetchall()
        return [
            BreakerTransition(
                transition_id=int(row["transition_id"]),
                layer_id=str(row["layer_id"]),
                from_state=BreakerState(str(row["from_state"])),
                to_state=BreakerState(str(row["to_state"])),
                breaker_epoch=int(row["breaker_epoch"]),
                trigger_reason=str(row["trigger_reason"]),
                chi2_stat=float(row["chi2_stat"]),
                p_value=float(row["p_value"]),
                transitioned_ts=int(row["transitioned_ts"]),
            )
            for row in rows
        ]
