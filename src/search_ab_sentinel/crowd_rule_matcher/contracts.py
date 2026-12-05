"""Public contracts for search crowd rule matching and half-open rollout windows (M3)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


class CrowdRuleValidationError(ValueError):
    """Raised when crowd targeting rules or half-open release windows are malformed."""


@dataclass(frozen=True)
class ReleaseWindow:
    """Half-open traffic release window [start_ts, end_ts) with basis-point ramp quota."""

    window_id: str
    start_ts: int
    end_ts: int
    ramp_bps: int = 10000

    def to_dict(self) -> dict[str, Any]:
        return {
            "window_id": self.window_id,
            "start_ts": self.start_ts,
            "end_ts": self.end_ts,
            "ramp_bps": self.ramp_bps,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ReleaseWindow":
        return cls(
            window_id=str(raw["window_id"]),
            start_ts=int(raw["start_ts"]),
            end_ts=int(raw["end_ts"]),
            ramp_bps=int(raw.get("ramp_bps", 10000)),
        )


@dataclass(frozen=True)
class SearchRequestContext:
    """Normalized incoming e-commerce search request attributes."""

    request_id: str
    user_id: str
    query: str
    category: str
    channel: str
    segment: str
    city_tier: int
    request_ts: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "user_id": self.user_id,
            "query": self.query,
            "category": self.category,
            "channel": self.channel,
            "segment": self.segment,
            "city_tier": self.city_tier,
            "request_ts": self.request_ts,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "SearchRequestContext":
        return cls(
            request_id=str(raw["request_id"]),
            user_id=str(raw["user_id"]),
            query=str(raw.get("query", "")),
            category=str(raw.get("category", "general")),
            channel=str(raw.get("channel", "app_ios")),
            segment=str(raw.get("segment", "standard")),
            city_tier=int(raw.get("city_tier", 1)),
            request_ts=int(raw["request_ts"]),
        )


@dataclass(frozen=True)
class CrowdRuleConfig:
    """Audience targeting and phased rollout schedule for an experiment layer."""

    rule_id: str
    allowed_channels: tuple[str, ...] = ()
    allowed_segments: tuple[str, ...] = ()
    allowed_city_tiers: tuple[int, ...] = ()
    excluded_categories: tuple[str, ...] = ()
    whitelist_users: tuple[str, ...] = ()
    blacklist_users: tuple[str, ...] = ()
    release_windows: tuple[ReleaseWindow, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "allowed_channels": list(self.allowed_channels),
            "allowed_segments": list(self.allowed_segments),
            "allowed_city_tiers": list(self.allowed_city_tiers),
            "excluded_categories": list(self.excluded_categories),
            "whitelist_users": list(self.whitelist_users),
            "blacklist_users": list(self.blacklist_users),
            "release_windows": [w.to_dict() for w in self.release_windows],
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "CrowdRuleConfig":
        if not raw:
            return cls(rule_id="default_open")
        windows = tuple(
            ReleaseWindow.from_dict(item)
            for item in raw.get("release_windows", [])
        )
        return cls(
            rule_id=str(raw.get("rule_id", "default_rule")),
            allowed_channels=tuple(str(x) for x in raw.get("allowed_channels", [])),
            allowed_segments=tuple(str(x) for x in raw.get("allowed_segments", [])),
            allowed_city_tiers=tuple(int(x) for x in raw.get("allowed_city_tiers", [])),
            excluded_categories=tuple(str(x) for x in raw.get("excluded_categories", [])),
            whitelist_users=tuple(str(x) for x in raw.get("whitelist_users", [])),
            blacklist_users=tuple(str(x) for x in raw.get("blacklist_users", [])),
            release_windows=windows,
        )


@dataclass(frozen=True)
class CrowdMatchResult:
    """Outcome of evaluating audience targeting and half-open release window eligibility."""

    matched: bool
    rule_id: str
    reason: str
    matched_window_id: str | None = None
    active_ramp_bps: int = 0
    ramp_bucket: int | None = None
    failed_predicates: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "matched": self.matched,
            "rule_id": self.rule_id,
            "reason": self.reason,
            "matched_window_id": self.matched_window_id,
            "active_ramp_bps": self.active_ramp_bps,
            "ramp_bucket": self.ramp_bucket,
            "failed_predicates": list(self.failed_predicates),
        }
