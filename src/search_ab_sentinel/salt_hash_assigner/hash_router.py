"""Deterministic salted hash router with digest-keyed cache invalidation."""

from __future__ import annotations

import hashlib
from collections import OrderedDict

from search_ab_sentinel.auto_circuit_breaker.contracts import (
    BreakerSnapshot,
    BreakerState,
    LayerBreakerStatus,
)
from search_ab_sentinel.core import PolicyConfig
from search_ab_sentinel.crowd_rule_matcher.contracts import SearchRequestContext
from search_ab_sentinel.crowd_rule_matcher.service import CrowdRuleMatcherService
from search_ab_sentinel.exp_layer_catalog.contracts import (
    CatalogSnapshot,
    LayerConfig,
    VariantAllocation,
)

from .contracts import (
    AssignmentEnvelope,
    LayerAssignmentDecision,
    OrthogonalityAuditResult,
    RoutingCacheStats,
)


def compute_orthogonal_bucket(
    user_id: str,
    layer_id: str,
    layer_salt: str,
    total_buckets: int = 10000,
) -> int:
    """Hash (layer_id, layer_salt, user_id) deterministically into [0, total_buckets)."""
    material = f"{layer_id}|{layer_salt}|{user_id}".encode("utf-8")
    digest = hashlib.sha256(material).digest()
    integer_hash = int.from_bytes(digest[:8], byteorder="big", signed=False)
    return integer_hash % total_buckets


def select_variant_for_bucket(
    bucket_slot: int,
    variants: tuple[VariantAllocation, ...],
) -> VariantAllocation:
    """Map a bucket slot in [0, 10000) to the cumulative weight interval of a variant."""
    cursor = 0
    for variant in variants:
        cursor += variant.weight_bps
        if bucket_slot < cursor:
            return variant
    return variants[-1]


def _find_variant(layer: LayerConfig, variant_id: str) -> VariantAllocation:
    for item in layer.variants:
        if item.variant_id == variant_id:
            return item
    return layer.variants[0]


def _make_decision_id(request_id: str, layer_id: str, layer_version: int, breaker_epoch: int) -> str:
    seed = f"{request_id}|{layer_id}|v{layer_version}|e{breaker_epoch}".encode("utf-8")
    return "dec_" + hashlib.sha256(seed).hexdigest()[:16]


class SaltHashRouter:
    """Multi-layer orthogonal router whose cache auto-invalidates on config or breaker digest drift."""

    def __init__(
        self,
        policy: PolicyConfig | None = None,
        crowd_matcher: CrowdRuleMatcherService | None = None,
    ) -> None:
        self._policy = policy or PolicyConfig()
        self._crowd = crowd_matcher or CrowdRuleMatcherService()
        self._active_fingerprint: str = ""
        self._cache: OrderedDict[tuple[str, str, str, str, str, int, str], tuple[str, str, int, bool, bool, str]] = (
            OrderedDict()
        )
        self._hits = 0
        self._misses = 0
        self._invalidations = 0
        self._evictions = 0

    def _sync_fingerprint(self, catalog_digest: str, breaker_digest: str) -> str:
        """Invalidate all cached routing decisions immediately whenever catalog or breaker digest mutates."""
        fingerprint = f"{catalog_digest}:{breaker_digest}"
        if self._active_fingerprint and self._active_fingerprint != fingerprint:
            self._cache.clear()
            self._invalidations += 1
        self._active_fingerprint = fingerprint
        return fingerprint

    def cache_stats(self) -> RoutingCacheStats:
        return RoutingCacheStats(
            active_fingerprint=self._active_fingerprint,
            entries=len(self._cache),
            hits=self._hits,
            misses=self._misses,
            invalidations=self._invalidations,
            evictions=self._evictions,
        )

    def clear_cache(self) -> None:
        if self._cache:
            self._cache.clear()
            self._invalidations += 1

    def _assign_single_layer(
        self,
        request: SearchRequestContext,
        layer: LayerConfig,
        breaker_status: LayerBreakerStatus | None,
        catalog_digest: str,
        breaker_digest: str,
        fingerprint: str,
    ) -> LayerAssignmentDecision:
        breaker_epoch = breaker_status.breaker_epoch if breaker_status is not None else 0
        crowd_res = self._crowd.match_request(
            request=request,
            rule=layer.crowd_rule,
            layer_window=(layer.effective_start_ts, layer.effective_end_ts),
        )
        window_tag = crowd_res.matched_window_id or f"unmatched:{crowd_res.reason}"
        cache_key = (
            fingerprint,
            layer.layer_id,
            request.user_id,
            request.channel,
            request.segment,
            request.city_tier,
            f"{request.category}|{window_tag}|{crowd_res.matched}",
        )

        cached = self._cache.get(cache_key)
        if cached is not None:
            self._cache.move_to_end(cache_key)
            self._hits += 1
            variant_id, rank_profile, bucket_slot, forced_ctrl, crowd_ok, reason = cached
            return LayerAssignmentDecision(
                decision_id=_make_decision_id(request.request_id, layer.layer_id, layer.version, breaker_epoch),
                request_id=request.request_id,
                user_id=request.user_id,
                layer_id=layer.layer_id,
                experiment_id=layer.experiment_id,
                variant_id=variant_id,
                rank_profile=rank_profile,
                bucket_slot=bucket_slot,
                layer_version=layer.version,
                breaker_epoch=breaker_epoch,
                forced_control_fallback=forced_ctrl,
                crowd_matched=crowd_ok,
                cache_hit=True,
                reason=reason,
                catalog_digest=catalog_digest,
                breaker_digest=breaker_digest,
                decided_ts=request.request_ts,
            )

        self._misses += 1
        control_variant = _find_variant(layer, layer.control_variant_id)
        bucket_slot = compute_orthogonal_bucket(
            user_id=request.user_id,
            layer_id=layer.layer_id,
            layer_salt=layer.layer_salt,
            total_buckets=self._policy.hash_buckets_total,
        )

        if breaker_status is not None and breaker_status.state == BreakerState.TRIPPED:
            fallback_variant = _find_variant(layer, breaker_status.fallback_variant_id)
            chosen_id = fallback_variant.variant_id
            chosen_profile = fallback_variant.rank_profile
            forced_ctrl = True
            reason = "circuit_breaker_tripped_control_fallback"
        elif not crowd_res.matched:
            chosen_id = control_variant.variant_id
            chosen_profile = control_variant.rank_profile
            forced_ctrl = False
            reason = f"crowd_unmatched_default_control:{crowd_res.reason}"
        elif breaker_status is not None and breaker_status.state == BreakerState.HALF_OPEN:
            probe_limit = int(self._policy.half_open_probe_ratio * self._policy.hash_buckets_total)
            probe_slot = compute_orthogonal_bucket(
                user_id=request.user_id,
                layer_id=f"{layer.layer_id}:probe",
                layer_salt=f"{layer.layer_salt}:e{breaker_epoch}",
                total_buckets=self._policy.hash_buckets_total,
            )
            if probe_slot >= probe_limit:
                fallback_variant = _find_variant(layer, breaker_status.fallback_variant_id)
                chosen_id = fallback_variant.variant_id
                chosen_profile = fallback_variant.rank_profile
                forced_ctrl = True
                reason = "circuit_breaker_half_open_holdback"
            else:
                picked = select_variant_for_bucket(bucket_slot, layer.variants)
                chosen_id = picked.variant_id
                chosen_profile = picked.rank_profile
                forced_ctrl = False
                reason = "circuit_breaker_half_open_probe_assigned"
        else:
            picked = select_variant_for_bucket(bucket_slot, layer.variants)
            chosen_id = picked.variant_id
            chosen_profile = picked.rank_profile
            forced_ctrl = False
            reason = "salted_hash_assigned"

        self._cache[cache_key] = (
            chosen_id,
            chosen_profile,
            bucket_slot,
            forced_ctrl,
            crowd_res.matched,
            reason,
        )
        if len(self._cache) > self._policy.routing_cache_max_entries:
            self._cache.popitem(last=False)
            self._evictions += 1

        return LayerAssignmentDecision(
            decision_id=_make_decision_id(request.request_id, layer.layer_id, layer.version, breaker_epoch),
            request_id=request.request_id,
            user_id=request.user_id,
            layer_id=layer.layer_id,
            experiment_id=layer.experiment_id,
            variant_id=chosen_id,
            rank_profile=chosen_profile,
            bucket_slot=bucket_slot,
            layer_version=layer.version,
            breaker_epoch=breaker_epoch,
            forced_control_fallback=forced_ctrl,
            crowd_matched=crowd_res.matched,
            cache_hit=False,
            reason=reason,
            catalog_digest=catalog_digest,
            breaker_digest=breaker_digest,
            decided_ts=request.request_ts,
        )

    def assign_request(
        self,
        request: SearchRequestContext,
        catalog_snapshot: CatalogSnapshot,
        breaker_snapshot: BreakerSnapshot,
    ) -> AssignmentEnvelope:
        """Route a search request deterministically across all active orthogonal layers."""
        fingerprint = self._sync_fingerprint(
            catalog_snapshot.catalog_digest,
            breaker_snapshot.breaker_digest,
        )
        breaker_map = breaker_snapshot.state_map()
        decisions: list[LayerAssignmentDecision] = []
        for layer in catalog_snapshot.layers:
            decisions.append(
                self._assign_single_layer(
                    request=request,
                    layer=layer,
                    breaker_status=breaker_map.get(layer.layer_id),
                    catalog_digest=catalog_snapshot.catalog_digest,
                    breaker_digest=breaker_snapshot.breaker_digest,
                    fingerprint=fingerprint,
                )
            )
        return AssignmentEnvelope(
            request_id=request.request_id,
            user_id=request.user_id,
            request_ts=request.request_ts,
            catalog_digest=catalog_snapshot.catalog_digest,
            breaker_digest=breaker_snapshot.breaker_digest,
            decisions=tuple(decisions),
        )

    def audit_orthogonality(
        self,
        user_ids: list[str],
        layer_a: LayerConfig,
        layer_b: LayerConfig,
        tolerance: float = 0.08,
    ) -> OrthogonalityAuditResult:
        """Cross-tabulate two layers over synthetic or live user IDs to verify salt independence."""
        joint: dict[str, dict[str, int]] = {
            va.variant_id: {vb.variant_id: 0 for vb in layer_b.variants}
            for va in layer_a.variants
        }
        total = len(user_ids)
        for uid in user_ids:
            slot_a = compute_orthogonal_bucket(uid, layer_a.layer_id, layer_a.layer_salt, self._policy.hash_buckets_total)
            slot_b = compute_orthogonal_bucket(uid, layer_b.layer_id, layer_b.layer_salt, self._policy.hash_buckets_total)
            var_a = select_variant_for_bucket(slot_a, layer_a.variants).variant_id
            var_b = select_variant_for_bucket(slot_b, layer_b.variants).variant_id
            joint[var_a][var_b] += 1

        max_dev = 0.0
        if total > 0:
            for va in layer_a.variants:
                pa = va.weight_bps / 10000.0
                for vb in layer_b.variants:
                    pb = vb.weight_bps / 10000.0
                    expected_prob = pa * pb
                    observed_prob = joint[va.variant_id][vb.variant_id] / total
                    dev = abs(observed_prob - expected_prob)
                    if dev > max_dev:
                        max_dev = dev

        return OrthogonalityAuditResult(
            layer_a=layer_a.layer_id,
            layer_b=layer_b.layer_id,
            sample_size=total,
            joint_counts=joint,
            max_cell_deviation=max_dev,
            is_orthogonal=(max_dev <= tolerance),
        )
