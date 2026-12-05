"""Service facade for orthogonal multi-layer search traffic assignment (M2)."""

from __future__ import annotations

from typing import Any

from search_ab_sentinel.auto_circuit_breaker.contracts import BreakerSnapshot
from search_ab_sentinel.core import PolicyConfig
from search_ab_sentinel.crowd_rule_matcher.contracts import SearchRequestContext
from search_ab_sentinel.crowd_rule_matcher.service import CrowdRuleMatcherService
from search_ab_sentinel.exp_layer_catalog.contracts import CatalogSnapshot, LayerConfig

from .contracts import (
    AssignmentEnvelope,
    OrthogonalityAuditResult,
    RoutingCacheStats,
)
from .hash_router import SaltHashRouter, compute_orthogonal_bucket


class SaltHashAssignerService:
    """Coordinates salted orthogonal bucket routing with live catalog and breaker snapshots."""

    def __init__(
        self,
        policy: PolicyConfig | None = None,
        crowd_matcher: CrowdRuleMatcherService | None = None,
    ) -> None:
        self._policy = policy or PolicyConfig()
        self._crowd = crowd_matcher or CrowdRuleMatcherService()
        self._router = SaltHashRouter(policy=self._policy, crowd_matcher=self._crowd)

    def assign_request(
        self,
        request: SearchRequestContext | dict[str, Any],
        catalog_snapshot: CatalogSnapshot,
        breaker_snapshot: BreakerSnapshot,
    ) -> AssignmentEnvelope:
        ctx = self._crowd.parse_request(request)
        return self._router.assign_request(
            request=ctx,
            catalog_snapshot=catalog_snapshot,
            breaker_snapshot=breaker_snapshot,
        )

    def assign_batch(
        self,
        requests: list[SearchRequestContext | dict[str, Any]],
        catalog_snapshot: CatalogSnapshot,
        breaker_snapshot: BreakerSnapshot,
    ) -> list[AssignmentEnvelope]:
        return [
            self.assign_request(req, catalog_snapshot=catalog_snapshot, breaker_snapshot=breaker_snapshot)
            for req in requests
        ]

    def bucket_for_user(self, user_id: str, layer_id: str, layer_salt: str) -> int:
        return compute_orthogonal_bucket(
            user_id=user_id,
            layer_id=layer_id,
            layer_salt=layer_salt,
            total_buckets=self._policy.hash_buckets_total,
        )

    def cache_stats(self) -> RoutingCacheStats:
        return self._router.cache_stats()

    def clear_cache(self) -> None:
        self._router.clear_cache()

    def audit_orthogonality(
        self,
        user_ids: list[str],
        layer_a: LayerConfig,
        layer_b: LayerConfig,
        tolerance: float = 0.08,
    ) -> OrthogonalityAuditResult:
        return self._router.audit_orthogonality(
            user_ids=user_ids,
            layer_a=layer_a,
            layer_b=layer_b,
            tolerance=tolerance,
        )
