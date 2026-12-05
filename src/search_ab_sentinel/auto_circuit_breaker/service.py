"""Service facade for SRM-triggered experiment circuit breaking (M6)."""

from __future__ import annotations

from search_ab_sentinel.core import AbStateDB, PolicyConfig
from search_ab_sentinel.exp_layer_catalog.contracts import LayerConfig
from search_ab_sentinel.srm_chi2_watchdog.contracts import SrmCheckReport

from .breaker_fsm import CircuitBreakerFSM
from .contracts import (
    BreakerSnapshot,
    BreakerState,
    BreakerTransition,
    LayerBreakerStatus,
)


class AutoCircuitBreakerService:
    """Coordinates SRM watchdog alerts with persisted per-layer fallback states."""

    def __init__(self, db: AbStateDB, policy: PolicyConfig | None = None) -> None:
        self._policy = policy or PolicyConfig()
        self._fsm = CircuitBreakerFSM(db, policy=self._policy)

    def initialize_layers(
        self,
        layers: tuple[LayerConfig, ...] | list[LayerConfig],
        now_ts: int | None = None,
    ) -> list[LayerBreakerStatus]:
        return [
            self._fsm.ensure_layer_initialized(
                layer_id=layer.layer_id,
                control_variant_id=layer.control_variant_id,
                now_ts=now_ts,
            )
            for layer in layers
        ]

    def process_srm_report(
        self,
        report: SrmCheckReport,
        layer: LayerConfig | None = None,
        control_variant_id: str | None = None,
    ) -> tuple[LayerBreakerStatus, BreakerTransition | None]:
        ctrl = control_variant_id or (layer.control_variant_id if layer is not None else "")
        if not ctrl:
            existing = self._fsm.get_status(report.layer_id)
            if existing is None:
                raise ValueError(f"control_variant_id required to initialize layer={report.layer_id}")
            ctrl = existing.fallback_variant_id
        return self._fsm.apply_srm_report(report, control_variant_id=ctrl)

    def manual_trip(
        self,
        layer_id: str,
        control_variant_id: str,
        reason: str = "operator_manual_trip",
        now_ts: int | None = None,
    ) -> tuple[LayerBreakerStatus, BreakerTransition | None]:
        return self._fsm.force_state(
            layer_id=layer_id,
            target_state=BreakerState.TRIPPED,
            control_variant_id=control_variant_id,
            reason=reason,
            now_ts=now_ts,
        )

    def manual_reset(
        self,
        layer_id: str,
        control_variant_id: str,
        reason: str = "operator_manual_reset",
        now_ts: int | None = None,
    ) -> tuple[LayerBreakerStatus, BreakerTransition | None]:
        return self._fsm.force_state(
            layer_id=layer_id,
            target_state=BreakerState.CLOSED,
            control_variant_id=control_variant_id,
            reason=reason,
            now_ts=now_ts,
        )

    def get_layer_status(self, layer_id: str) -> LayerBreakerStatus | None:
        return self._fsm.get_status(layer_id)

    def get_breaker_snapshot(self, snapshot_ts: int | None = None) -> BreakerSnapshot:
        return self._fsm.load_snapshot(snapshot_ts=snapshot_ts)

    def list_transitions(self, layer_id: str | None = None) -> list[BreakerTransition]:
        return self._fsm.list_transitions(layer_id=layer_id)
