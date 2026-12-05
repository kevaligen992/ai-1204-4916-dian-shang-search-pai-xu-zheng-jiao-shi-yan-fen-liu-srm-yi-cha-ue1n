"""Service facade for orthogonal experiment layer catalog operations (M1)."""

from __future__ import annotations

from typing import Any

from search_ab_sentinel.core import AbStateDB

from .contracts import (
    CatalogSnapshot,
    LayerConfig,
    LayerRevision,
    StaleVersionConflictError,
    VariantAllocation,
    WindowOverlapConflictError,
)
from .layer_registry import ExpLayerRegistry


class ExpLayerCatalogService:
    """High-level facade for registering, versioning, and snapshotting experiment layers."""

    def __init__(self, db: AbStateDB) -> None:
        self._registry = ExpLayerRegistry(db)

    @staticmethod
    def build_layer_config(payload: dict[str, Any]) -> LayerConfig:
        """Parse an API or JSON payload dictionary into a typed LayerConfig."""
        variants = tuple(
            VariantAllocation.from_dict(item)
            for item in payload.get("variants", [])
        )
        return LayerConfig(
            layer_id=str(payload["layer_id"]),
            experiment_id=str(payload["experiment_id"]),
            slot_id=str(payload["slot_id"]),
            layer_salt=str(payload["layer_salt"]),
            control_variant_id=str(payload["control_variant_id"]),
            effective_start_ts=int(payload["effective_start_ts"]),
            effective_end_ts=int(payload["effective_end_ts"]),
            variants=variants,
            crowd_rule=dict(payload.get("crowd_rule") or {}),
            status=str(payload.get("status", "ACTIVE")),
            version=int(payload.get("version", 1)),
        )

    def register_from_dict(
        self,
        payload: dict[str, Any],
        now_ts: int | None = None,
        change_reason: str = "initial_registration",
    ) -> LayerConfig:
        config = self.build_layer_config(payload)
        return self._registry.register_layer(config, now_ts=now_ts, change_reason=change_reason)

    def register_batch(
        self,
        payloads: list[dict[str, Any]],
        now_ts: int | None = None,
    ) -> list[LayerConfig]:
        registered: list[LayerConfig] = []
        for item in payloads:
            registered.append(self.register_from_dict(item, now_ts=now_ts))
        return registered

    def update_from_dict(
        self,
        payload: dict[str, Any],
        expected_version: int | None = None,
        now_ts: int | None = None,
        change_reason: str = "config_update",
    ) -> LayerConfig:
        config = self.build_layer_config(payload)
        version_guard = (
            int(expected_version)
            if expected_version is not None
            else int(payload["expected_version"])
        )
        return self._registry.update_layer(
            config,
            expected_version=version_guard,
            now_ts=now_ts,
            change_reason=change_reason,
        )

    def try_register_checked(
        self,
        payload: dict[str, Any],
        now_ts: int | None = None,
    ) -> dict[str, Any]:
        """Attempt registration and return a structured result capturing overlap conflicts."""
        try:
            stored = self.register_from_dict(payload, now_ts=now_ts)
            return {"accepted": True, "layer": stored.to_dict(), "conflict": None}
        except WindowOverlapConflictError as exc:
            return {"accepted": False, "layer": None, "conflict": exc.to_dict()}

    def try_update_checked(
        self,
        payload: dict[str, Any],
        expected_version: int,
        now_ts: int | None = None,
    ) -> dict[str, Any]:
        """Attempt optimistic-locked update and capture stale-version or overlap conflicts."""
        try:
            updated = self.update_from_dict(payload, expected_version=expected_version, now_ts=now_ts)
            return {"accepted": True, "layer": updated.to_dict(), "conflict": None}
        except (StaleVersionConflictError, WindowOverlapConflictError) as exc:
            return {"accepted": False, "layer": None, "conflict": exc.to_dict()}

    def deactivate_layer(
        self,
        layer_id: str,
        expected_version: int,
        now_ts: int | None = None,
        reason: str = "retired",
    ) -> LayerConfig:
        return self._registry.deactivate_layer(
            layer_id=layer_id,
            expected_version=expected_version,
            now_ts=now_ts,
            reason=reason,
        )

    def get_layer(self, layer_id: str) -> LayerConfig | None:
        return self._registry.get_layer(layer_id)

    def get_active_snapshot(self, snapshot_ts: int | None = None) -> CatalogSnapshot:
        return self._registry.load_active_snapshot(snapshot_ts=snapshot_ts)

    def list_revisions(self, layer_id: str | None = None) -> list[LayerRevision]:
        return self._registry.list_revisions(layer_id=layer_id)
