"""Public contracts and exceptions for orthogonal experiment layer catalog (M1)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


class LayerValidationError(ValueError):
    """Raised when an experiment layer definition violates domain invariants."""


class WindowOverlapConflictError(ValueError):
    """Raised when an experiment effective window overlaps another active layer in the same slot."""

    def __init__(
        self,
        slot_id: str,
        candidate_layer_id: str,
        conflicting_layer_id: str,
        candidate_window: tuple[int, int],
        conflicting_window: tuple[int, int],
    ) -> None:
        self.slot_id = slot_id
        self.candidate_layer_id = candidate_layer_id
        self.conflicting_layer_id = conflicting_layer_id
        self.candidate_window = candidate_window
        self.conflicting_window = conflicting_window
        super().__init__(
            f"slot={slot_id} window overlap: candidate={candidate_layer_id}{candidate_window} "
            f"conflicts with active={conflicting_layer_id}{conflicting_window}"
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "error_type": "window_overlap_conflict",
            "slot_id": self.slot_id,
            "candidate_layer_id": self.candidate_layer_id,
            "conflicting_layer_id": self.conflicting_layer_id,
            "candidate_window": list(self.candidate_window),
            "conflicting_window": list(self.conflicting_window),
        }


class StaleVersionConflictError(RuntimeError):
    """Raised when an optimistic-locked layer update uses an outdated version."""

    def __init__(self, layer_id: str, expected_version: int, actual_version: int) -> None:
        self.layer_id = layer_id
        self.expected_version = expected_version
        self.actual_version = actual_version
        super().__init__(
            f"stale version commit rejected for layer={layer_id}: "
            f"expected_version={expected_version}, actual_version={actual_version}"
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "error_type": "stale_version_conflict",
            "layer_id": self.layer_id,
            "expected_version": self.expected_version,
            "actual_version": self.actual_version,
        }


@dataclass(frozen=True)
class VariantAllocation:
    """Traffic weight allocation for a single variant inside an orthogonal layer."""

    variant_id: str
    weight_bps: int
    rank_profile: str = "default"

    def to_dict(self) -> dict[str, Any]:
        return {
            "variant_id": self.variant_id,
            "weight_bps": self.weight_bps,
            "rank_profile": self.rank_profile,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "VariantAllocation":
        return cls(
            variant_id=str(raw["variant_id"]),
            weight_bps=int(raw["weight_bps"]),
            rank_profile=str(raw.get("rank_profile", "default")),
        )


@dataclass(frozen=True)
class LayerConfig:
    """Versioned orthogonal experiment layer definition persisted in SQLite WAL."""

    layer_id: str
    experiment_id: str
    slot_id: str
    layer_salt: str
    control_variant_id: str
    effective_start_ts: int
    effective_end_ts: int
    variants: tuple[VariantAllocation, ...]
    crowd_rule: dict[str, Any] = field(default_factory=dict)
    status: str = "ACTIVE"
    version: int = 1
    config_digest: str = ""
    updated_ts: int = 0

    def expected_weights_bps(self) -> dict[str, int]:
        return {item.variant_id: item.weight_bps for item in self.variants}

    def variant_ids(self) -> tuple[str, ...]:
        return tuple(item.variant_id for item in self.variants)

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer_id": self.layer_id,
            "experiment_id": self.experiment_id,
            "slot_id": self.slot_id,
            "layer_salt": self.layer_salt,
            "control_variant_id": self.control_variant_id,
            "effective_start_ts": self.effective_start_ts,
            "effective_end_ts": self.effective_end_ts,
            "variants": [v.to_dict() for v in self.variants],
            "crowd_rule": self.crowd_rule,
            "status": self.status,
            "version": self.version,
            "config_digest": self.config_digest,
            "updated_ts": self.updated_ts,
        }


@dataclass(frozen=True)
class LayerRevision:
    """Immutable audit revision recorded on every layer registration or update."""

    revision_id: int
    layer_id: str
    version: int
    experiment_id: str
    slot_id: str
    layer_salt: str
    variants: tuple[VariantAllocation, ...]
    config_digest: str
    change_reason: str
    committed_ts: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "revision_id": self.revision_id,
            "layer_id": self.layer_id,
            "version": self.version,
            "experiment_id": self.experiment_id,
            "slot_id": self.slot_id,
            "layer_salt": self.layer_salt,
            "variants": [v.to_dict() for v in self.variants],
            "config_digest": self.config_digest,
            "change_reason": self.change_reason,
            "committed_ts": self.committed_ts,
        }


@dataclass(frozen=True)
class CatalogSnapshot:
    """Point-in-time snapshot of all active orthogonal layers and their composite digest."""

    layers: tuple[LayerConfig, ...]
    catalog_digest: str
    snapshot_ts: int

    def layer_map(self) -> dict[str, LayerConfig]:
        return {layer.layer_id: layer for layer in self.layers}

    def to_dict(self) -> dict[str, Any]:
        return {
            "catalog_digest": self.catalog_digest,
            "snapshot_ts": self.snapshot_ts,
            "layer_count": len(self.layers),
            "layers": [layer.to_dict() for layer in self.layers],
        }
