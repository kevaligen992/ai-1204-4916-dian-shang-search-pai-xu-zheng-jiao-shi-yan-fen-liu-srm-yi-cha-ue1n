"""Service facade for crowd rule evaluation and rollout window audits (M3)."""

from __future__ import annotations

from typing import Any

from search_ab_sentinel.core import compute_canonical_digest

from .contracts import (
    CrowdMatchResult,
    CrowdRuleConfig,
    ReleaseWindow,
    SearchRequestContext,
)
from .rule_evaluator import (
    evaluate_crowd_rule,
    is_in_half_open_window,
    resolve_active_window,
    validate_release_windows,
)


class CrowdRuleMatcherService:
    """Stateless evaluator for search audience rules and half-open rollout schedules."""

    def parse_rule(self, raw_rule: dict[str, Any] | CrowdRuleConfig | None) -> CrowdRuleConfig:
        if isinstance(raw_rule, CrowdRuleConfig):
            return raw_rule
        return CrowdRuleConfig.from_dict(raw_rule or {})

    def parse_request(self, raw_request: dict[str, Any] | SearchRequestContext) -> SearchRequestContext:
        if isinstance(raw_request, SearchRequestContext):
            return raw_request
        return SearchRequestContext.from_dict(raw_request)

    def rule_digest(self, rule: CrowdRuleConfig) -> str:
        return compute_canonical_digest(rule.to_dict())

    def match_request(
        self,
        request: SearchRequestContext | dict[str, Any],
        rule: CrowdRuleConfig | dict[str, Any] | None,
        layer_window: tuple[int, int] | None = None,
    ) -> CrowdMatchResult:
        ctx = self.parse_request(request)
        cfg = self.parse_rule(rule)
        return evaluate_crowd_rule(ctx, cfg, layer_window=layer_window)

    def match_batch(
        self,
        requests: list[SearchRequestContext | dict[str, Any]],
        rule: CrowdRuleConfig | dict[str, Any] | None,
        layer_window: tuple[int, int] | None = None,
    ) -> list[CrowdMatchResult]:
        cfg = self.parse_rule(rule)
        return [
            evaluate_crowd_rule(self.parse_request(req), cfg, layer_window=layer_window)
            for req in requests
        ]

    def probe_window_boundaries(
        self,
        windows: list[ReleaseWindow | dict[str, Any]],
        timestamps: list[int],
    ) -> list[dict[str, Any]]:
        """Evaluate a list of probe timestamps against half-open [start, end) rollout windows."""
        parsed = tuple(
            w if isinstance(w, ReleaseWindow) else ReleaseWindow.from_dict(w)
            for w in windows
        )
        ordered = validate_release_windows(parsed)
        results: list[dict[str, Any]] = []
        for ts in timestamps:
            active = resolve_active_window(ts, ordered)
            results.append(
                {
                    "ts": ts,
                    "matched_window_id": active.window_id if active else None,
                    "ramp_bps": active.ramp_bps if active else 0,
                    "membership_flags": {
                        win.window_id: is_in_half_open_window(ts, win)
                        for win in ordered
                    },
                }
            )
        return results
