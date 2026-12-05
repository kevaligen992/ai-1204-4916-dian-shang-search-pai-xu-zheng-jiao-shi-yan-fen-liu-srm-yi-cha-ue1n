"""Public contracts for experiment layer SRM circuit breaker state machine (M6)."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any


class BreakerState(str, Enum):
    """Operational state of a single orthogonal experiment layer circuit breaker."""

    CLOSED = "CLOSED"
    TRIPPED = "TRIPPED"
    HALF_OPEN = "HALF_OPEN"


@dataclass(frozen=True)
class LayerBreakerStatus:
    """Persisted circuit breaker status for one experiment layer."""

    layer_id: str
    state: BreakerState
    breaker_epoch: int
    fallback_variant_id: str
    consecutive_breaches: int
    clean_probe_checks: int
    last_chi2_stat: float
    last_p_value: float
    last_reason: str
    tripped_ts: int | None
    updated_ts: int

    @property
    def forces_control_fallback(self) -> bool:
        return self.state == BreakerState.TRIPPED

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer_id": self.layer_id,
            "state": self.state.value,
            "breaker_epoch": self.breaker_epoch,
            "fallback_variant_id": self.fallback_variant_id,
            "forces_control_fallback": self.forces_control_fallback,
            "consecutive_breaches": self.consecutive_breaches,
            "clean_probe_checks": self.clean_probe_checks,
            "last_chi2_stat": round(self.last_chi2_stat, 6),
            "last_p_value": self.last_p_value,
            "last_reason": self.last_reason,
            "tripped_ts": self.tripped_ts,
            "updated_ts": self.updated_ts,
        }


@dataclass(frozen=True)
class BreakerTransition:
    """Audit record emitted whenever a layer circuit breaker changes state."""

    transition_id: int
    layer_id: str
    from_state: BreakerState
    to_state: BreakerState
    breaker_epoch: int
    trigger_reason: str
    chi2_stat: float
    p_value: float
    transitioned_ts: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "transition_id": self.transition_id,
            "layer_id": self.layer_id,
            "from_state": self.from_state.value,
            "to_state": self.to_state.value,
            "breaker_epoch": self.breaker_epoch,
            "trigger_reason": self.trigger_reason,
            "chi2_stat": round(self.chi2_stat, 6),
            "p_value": self.p_value,
            "transitioned_ts": self.transitioned_ts,
        }


@dataclass(frozen=True)
class BreakerSnapshot:
    """Composite snapshot of all layer circuit breaker states and their cache-busting digest."""

    states: tuple[LayerBreakerStatus, ...]
    breaker_digest: str
    snapshot_ts: int

    def state_map(self) -> dict[str, LayerBreakerStatus]:
        return {item.layer_id: item for item in self.states}

    def tripped_layers(self) -> tuple[str, ...]:
        return tuple(item.layer_id for item in self.states if item.state == BreakerState.TRIPPED)

    def to_dict(self) -> dict[str, Any]:
        return {
            "breaker_digest": self.breaker_digest,
            "snapshot_ts": self.snapshot_ts,
            "tripped_layers": list(self.tripped_layers()),
            "states": [item.to_dict() for item in self.states],
        }
