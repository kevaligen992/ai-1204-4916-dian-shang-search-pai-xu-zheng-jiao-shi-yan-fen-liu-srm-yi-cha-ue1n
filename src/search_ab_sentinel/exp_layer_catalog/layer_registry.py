"""SQLite WAL registry enforcing slot overlap interception and optimistic locking."""

from __future__ import annotations

import json
import time
from typing import Any

from search_ab_sentinel.core import AbStateDB, compute_canonical_digest

from .contracts import (
    CatalogSnapshot,
    LayerConfig,
    LayerRevision,
    LayerValidationError,
    StaleVersionConflictError,
    VariantAllocation,
    WindowOverlapConflictError,
)


TOTAL_WEIGHT_BPS = 10000


def intervals_overlap_half_open(
    start_a: int,
    end_a: int,
    start_b: int,
    end_b: int,
) -> bool:
    """Return True iff half-open intervals [start_a, end_a) and [start_b, end_b) intersect.

    Exact boundary handoff where end_a == start_b or end_b == start_a is strictly non-overlapping.
    """
    return start_a < end_b and start_b < end_a


def compute_layer_digest(config: LayerConfig) -> str:
    """Compute a stable fingerprint over routing-relevant layer fields."""
    payload = {
        "layer_id": config.layer_id,
        "experiment_id": config.experiment_id,
        "slot_id": config.slot_id,
        "layer_salt": config.layer_salt,
        "control_variant_id": config.control_variant_id,
        "effective_start_ts": config.effective_start_ts,
        "effective_end_ts": config.effective_end_ts,
        "variants": [v.to_dict() for v in config.variants],
        "crowd_rule": config.crowd_rule,
        "status": config.status,
        "version": config.version,
    }
    return compute_canonical_digest(payload)


def validate_layer_config(config: LayerConfig) -> None:
    """Validate structural invariants of an orthogonal experiment layer."""
    if not config.layer_id.strip():
        raise LayerValidationError("layer_id must not be empty")
    if not config.experiment_id.strip():
        raise LayerValidationError("experiment_id must not be empty")
    if not config.slot_id.strip():
        raise LayerValidationError("slot_id must not be empty")
    if not config.layer_salt.strip():
        raise LayerValidationError("layer_salt must not be empty")
    if config.effective_start_ts >= config.effective_end_ts:
        raise LayerValidationError(
            f"effective window [{config.effective_start_ts}, {config.effective_end_ts}) must satisfy start < end"
        )
    if len(config.variants) < 2:
        raise LayerValidationError("each layer must define at least 2 variants (control + treatment)")
    seen_ids: set[str] = set()
    total_bps = 0
    for variant in config.variants:
        if not variant.variant_id.strip():
            raise LayerValidationError("variant_id must not be empty")
        if variant.variant_id in seen_ids:
            raise LayerValidationError(f"duplicate variant_id={variant.variant_id}")
        if variant.weight_bps < 0 or variant.weight_bps > TOTAL_WEIGHT_BPS:
            raise LayerValidationError(
                f"variant={variant.variant_id} weight_bps={variant.weight_bps} out of [0, {TOTAL_WEIGHT_BPS}]"
            )
        seen_ids.add(variant.variant_id)
        total_bps += variant.weight_bps
    if total_bps != TOTAL_WEIGHT_BPS:
        raise LayerValidationError(
            f"layer={config.layer_id} variant weight_bps must sum to {TOTAL_WEIGHT_BPS}, got {total_bps}"
        )
    if config.control_variant_id not in seen_ids:
        raise LayerValidationError(
            f"control_variant_id={config.control_variant_id} not present in variants={sorted(seen_ids)}"
        )


def _row_to_layer(row: Any) -> LayerConfig:
    variants_raw = json.loads(row["variants_json"])
    crowd_rule = json.loads(row["crowd_rule_json"])
    return LayerConfig(
        layer_id=str(row["layer_id"]),
        experiment_id=str(row["experiment_id"]),
        slot_id=str(row["slot_id"]),
        layer_salt=str(row["layer_salt"]),
        control_variant_id=str(row["control_variant_id"]),
        effective_start_ts=int(row["effective_start_ts"]),
        effective_end_ts=int(row["effective_end_ts"]),
        variants=tuple(VariantAllocation.from_dict(v) for v in variants_raw),
        crowd_rule=crowd_rule if isinstance(crowd_rule, dict) else {},
        status=str(row["status"]),
        version=int(row["version"]),
        config_digest=str(row["config_digest"]),
        updated_ts=int(row["updated_ts"]),
    )


class ExpLayerRegistry:
    """SQLite WAL-backed registry for orthogonal experiment layer configurations."""

    def __init__(self, db: AbStateDB) -> None:
        self._db = db

    def _assert_no_slot_overlap(
        self,
        conn: Any,
        candidate: LayerConfig,
        exclude_layer_id: str | None = None,
    ) -> None:
        """Intercept overlapping active effective windows in the same slot."""
        rows = conn.execute(
            """
            SELECT layer_id, effective_start_ts, effective_end_ts
            FROM exp_layers
            WHERE slot_id = ? AND status = 'ACTIVE'
            ORDER BY effective_start_ts ASC
            """,
            (candidate.slot_id,),
        ).fetchall()
        for row in rows:
            existing_id = str(row["layer_id"])
            if exclude_layer_id is not None and existing_id == exclude_layer_id:
                continue
            other_start = int(row["effective_start_ts"])
            other_end = int(row["effective_end_ts"])
            if intervals_overlap_half_open(
                candidate.effective_start_ts,
                candidate.effective_end_ts,
                other_start,
                other_end,
            ):
                raise WindowOverlapConflictError(
                    slot_id=candidate.slot_id,
                    candidate_layer_id=candidate.layer_id,
                    conflicting_layer_id=existing_id,
                    candidate_window=(candidate.effective_start_ts, candidate.effective_end_ts),
                    conflicting_window=(other_start, other_end),
                )

    def register_layer(
        self,
        config: LayerConfig,
        now_ts: int | None = None,
        change_reason: str = "initial_registration",
    ) -> LayerConfig:
        """Persist a new orthogonal layer after validating invariants and slot window disjointness."""
        validate_layer_config(config)
        ts = int(now_ts if now_ts is not None else time.time())
        normalized = LayerConfig(
            layer_id=config.layer_id,
            experiment_id=config.experiment_id,
            slot_id=config.slot_id,
            layer_salt=config.layer_salt,
            control_variant_id=config.control_variant_id,
            effective_start_ts=config.effective_start_ts,
            effective_end_ts=config.effective_end_ts,
            variants=config.variants,
            crowd_rule=config.crowd_rule,
            status="ACTIVE",
            version=1,
            config_digest="",
            updated_ts=ts,
        )
        digest = compute_layer_digest(normalized)
        stored = LayerConfig(**{**normalized.__dict__, "config_digest": digest})
        variants_json = json.dumps([v.to_dict() for v in stored.variants], ensure_ascii=False)
        crowd_json = json.dumps(stored.crowd_rule, sort_keys=True, ensure_ascii=False)

        with self._db.transaction() as conn:
            existing = conn.execute(
                "SELECT version FROM exp_layers WHERE layer_id = ?",
                (stored.layer_id,),
            ).fetchone()
            if existing is not None:
                raise LayerValidationError(
                    f"layer_id={stored.layer_id} already exists at version={existing['version']}; use update_layer"
                )
            self._assert_no_slot_overlap(conn, stored, exclude_layer_id=None)
            conn.execute(
                """
                INSERT INTO exp_layers (
                    layer_id, experiment_id, slot_id, layer_salt, control_variant_id,
                    effective_start_ts, effective_end_ts, variants_json, crowd_rule_json,
                    status, version, config_digest, updated_ts
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    stored.layer_id,
                    stored.experiment_id,
                    stored.slot_id,
                    stored.layer_salt,
                    stored.control_variant_id,
                    stored.effective_start_ts,
                    stored.effective_end_ts,
                    variants_json,
                    crowd_json,
                    stored.status,
                    stored.version,
                    stored.config_digest,
                    stored.updated_ts,
                ),
            )
            conn.execute(
                """
                INSERT INTO exp_layer_revisions (
                    layer_id, version, experiment_id, slot_id, layer_salt,
                    variants_json, config_digest, change_reason, committed_ts
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    stored.layer_id,
                    stored.version,
                    stored.experiment_id,
                    stored.slot_id,
                    stored.layer_salt,
                    variants_json,
                    stored.config_digest,
                    change_reason,
                    ts,
                ),
            )
        return stored

    def update_layer(
        self,
        config: LayerConfig,
        expected_version: int,
        now_ts: int | None = None,
        change_reason: str = "config_update",
    ) -> LayerConfig:
        """Update an existing layer using optimistic concurrency control and overlap check."""
        validate_layer_config(config)
        ts = int(now_ts if now_ts is not None else time.time())

        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT version, crowd_rule_json, status FROM exp_layers WHERE layer_id = ?",
                (config.layer_id,),
            ).fetchone()
            if row is None:
                raise LayerValidationError(f"cannot update unknown layer_id={config.layer_id}")
            actual_version = int(row["version"])
            if actual_version != expected_version:
                raise StaleVersionConflictError(
                    layer_id=config.layer_id,
                    expected_version=expected_version,
                    actual_version=actual_version,
                )
            preserved_rule = config.crowd_rule if config.crowd_rule else json.loads(row["crowd_rule_json"])
            next_version = expected_version + 1
            candidate = LayerConfig(
                layer_id=config.layer_id,
                experiment_id=config.experiment_id,
                slot_id=config.slot_id,
                layer_salt=config.layer_salt,
                control_variant_id=config.control_variant_id,
                effective_start_ts=config.effective_start_ts,
                effective_end_ts=config.effective_end_ts,
                variants=config.variants,
                crowd_rule=preserved_rule,
                status=config.status or str(row["status"]),
                version=next_version,
                config_digest="",
                updated_ts=ts,
            )
            digest = compute_layer_digest(candidate)
            updated = LayerConfig(**{**candidate.__dict__, "config_digest": digest})
            if updated.status == "ACTIVE":
                self._assert_no_slot_overlap(conn, updated, exclude_layer_id=updated.layer_id)

            variants_json = json.dumps([v.to_dict() for v in updated.variants], ensure_ascii=False)
            crowd_json = json.dumps(updated.crowd_rule, sort_keys=True, ensure_ascii=False)
            cursor = conn.execute(
                """
                UPDATE exp_layers
                SET experiment_id = ?, slot_id = ?, layer_salt = ?, control_variant_id = ?,
                    effective_start_ts = ?, effective_end_ts = ?, variants_json = ?,
                    crowd_rule_json = ?, status = ?, version = ?, config_digest = ?, updated_ts = ?
                WHERE layer_id = ? AND version = ?
                """,
                (
                    updated.experiment_id,
                    updated.slot_id,
                    updated.layer_salt,
                    updated.control_variant_id,
                    updated.effective_start_ts,
                    updated.effective_end_ts,
                    variants_json,
                    crowd_json,
                    updated.status,
                    updated.version,
                    updated.config_digest,
                    updated.updated_ts,
                    updated.layer_id,
                    expected_version,
                ),
            )
            if cursor.rowcount != 1:
                latest_row = conn.execute(
                    "SELECT version FROM exp_layers WHERE layer_id = ?",
                    (updated.layer_id,),
                ).fetchone()
                latest_v = int(latest_row["version"]) if latest_row else -1
                raise StaleVersionConflictError(updated.layer_id, expected_version, latest_v)

            conn.execute(
                """
                INSERT INTO exp_layer_revisions (
                    layer_id, version, experiment_id, slot_id, layer_salt,
                    variants_json, config_digest, change_reason, committed_ts
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    updated.layer_id,
                    updated.version,
                    updated.experiment_id,
                    updated.slot_id,
                    updated.layer_salt,
                    variants_json,
                    updated.config_digest,
                    change_reason,
                    ts,
                ),
            )
        return updated

    def deactivate_layer(
        self,
        layer_id: str,
        expected_version: int,
        now_ts: int | None = None,
        reason: str = "retired",
    ) -> LayerConfig:
        """Retire a layer using optimistic concurrency control."""
        existing = self.get_layer(layer_id)
        if existing is None:
            raise LayerValidationError(f"cannot deactivate unknown layer_id={layer_id}")
        retired_cfg = LayerConfig(**{**existing.__dict__, "status": "INACTIVE"})
        return self.update_layer(
            retired_cfg,
            expected_version=expected_version,
            now_ts=now_ts,
            change_reason=reason,
        )

    def get_layer(self, layer_id: str) -> LayerConfig | None:
        with self._db.read_only() as conn:
            row = conn.execute(
                "SELECT * FROM exp_layers WHERE layer_id = ?",
                (layer_id,),
            ).fetchone()
            return _row_to_layer(row) if row is not None else None

    def load_active_snapshot(self, snapshot_ts: int | None = None) -> CatalogSnapshot:
        """Return all ACTIVE layers and a composite catalog digest for cache invalidation."""
        ts = int(snapshot_ts if snapshot_ts is not None else time.time())
        with self._db.read_only() as conn:
            rows = conn.execute(
                "SELECT * FROM exp_layers WHERE status = 'ACTIVE' ORDER BY layer_id ASC"
            ).fetchall()
        layers = tuple(_row_to_layer(row) for row in rows)
        digest_input = [
            {
                "layer_id": layer.layer_id,
                "version": layer.version,
                "config_digest": layer.config_digest,
            }
            for layer in layers
        ]
        catalog_digest = compute_canonical_digest(digest_input)
        return CatalogSnapshot(layers=layers, catalog_digest=catalog_digest, snapshot_ts=ts)

    def list_revisions(self, layer_id: str | None = None) -> list[LayerRevision]:
        with self._db.read_only() as conn:
            if layer_id:
                rows = conn.execute(
                    "SELECT * FROM exp_layer_revisions WHERE layer_id = ? ORDER BY revision_id ASC",
                    (layer_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM exp_layer_revisions ORDER BY revision_id ASC"
                ).fetchall()
        result: list[LayerRevision] = []
        for row in rows:
            variants = tuple(VariantAllocation.from_dict(v) for v in json.loads(row["variants_json"]))
            result.append(
                LayerRevision(
                    revision_id=int(row["revision_id"]),
                    layer_id=str(row["layer_id"]),
                    version=int(row["version"]),
                    experiment_id=str(row["experiment_id"]),
                    slot_id=str(row["slot_id"]),
                    layer_salt=str(row["layer_salt"]),
                    variants=variants,
                    config_digest=str(row["config_digest"]),
                    change_reason=str(row["change_reason"]),
                    committed_ts=int(row["committed_ts"]),
                )
            )
        return result
