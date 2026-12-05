"""Deterministic crowd predicate evaluation and half-open [start, end) window matching."""

from __future__ import annotations

import hashlib

from .contracts import (
    CrowdMatchResult,
    CrowdRuleConfig,
    CrowdRuleValidationError,
    ReleaseWindow,
    SearchRequestContext,
)


MAX_RAMP_BPS = 10000


def is_in_half_open_window(event_ts: int, window: ReleaseWindow) -> bool:
    """Return True iff event_ts lies in the half-open interval [start_ts, end_ts).

    Using half-open bounds ensures start_ts is included while end_ts is strictly excluded,
    eliminating boundary double-counting across adjacent phased rollout windows.
    """
    return window.start_ts <= event_ts < window.end_ts


def validate_release_windows(windows: tuple[ReleaseWindow, ...]) -> tuple[ReleaseWindow, ...]:
    """Validate and sort phased release windows, rejecting inverted or overlapping ranges."""
    if not windows:
        return ()
    for win in windows:
        if not win.window_id.strip():
            raise CrowdRuleValidationError("release window_id must not be empty")
        if win.start_ts >= win.end_ts:
            raise CrowdRuleValidationError(
                f"release window={win.window_id} invalid half-open bounds [{win.start_ts}, {win.end_ts})"
            )
        if win.ramp_bps < 0 or win.ramp_bps > MAX_RAMP_BPS:
            raise CrowdRuleValidationError(
                f"release window={win.window_id} ramp_bps={win.ramp_bps} out of [0, {MAX_RAMP_BPS}]"
            )
    ordered = tuple(sorted(windows, key=lambda w: (w.start_ts, w.end_ts)))
    for idx in range(len(ordered) - 1):
        current = ordered[idx]
        nxt = ordered[idx + 1]
        if current.end_ts > nxt.start_ts:
            raise CrowdRuleValidationError(
                f"overlapping release windows: {current.window_id}[{current.start_ts}, {current.end_ts}) "
                f"and {nxt.window_id}[{nxt.start_ts}, {nxt.end_ts})"
            )
    return ordered


def resolve_active_window(
    event_ts: int,
    windows: tuple[ReleaseWindow, ...],
) -> ReleaseWindow | None:
    """Locate the unique half-open [start_ts, end_ts) window containing event_ts."""
    ordered = validate_release_windows(windows)
    for win in ordered:
        if is_in_half_open_window(event_ts, win):
            return win
    return None


def compute_ramp_gate_bucket(user_id: str, rule_id: str, window_id: str) -> int:
    """Compute a deterministic ramp bucket in [0, 10000) independent of layer variant salt."""
    seed = f"ramp_gate|{rule_id}|{window_id}|{user_id}".encode("utf-8")
    digest = hashlib.sha256(seed).digest()
    val = int.from_bytes(digest[:8], byteorder="big", signed=False)
    return val % MAX_RAMP_BPS


def evaluate_crowd_rule(
    request: SearchRequestContext,
    rule: CrowdRuleConfig,
    layer_window: tuple[int, int] | None = None,
) -> CrowdMatchResult:
    """Evaluate user/query crowd filters, half-open window bounds, and ramp quota."""
    if request.user_id in rule.blacklist_users:
        return CrowdMatchResult(
            matched=False,
            rule_id=rule.rule_id,
            reason="user_blacklisted",
            failed_predicates=("blacklist_users",),
        )

    if layer_window is not None:
        layer_start, layer_end = layer_window
        if not (layer_start <= request.request_ts < layer_end):
            return CrowdMatchResult(
                matched=False,
                rule_id=rule.rule_id,
                reason="outside_layer_effective_window",
                failed_predicates=("layer_effective_window",),
            )

    if request.user_id in rule.whitelist_users:
        return CrowdMatchResult(
            matched=True,
            rule_id=rule.rule_id,
            reason="user_whitelisted",
            matched_window_id="whitelist_bypass",
            active_ramp_bps=MAX_RAMP_BPS,
            ramp_bucket=0,
        )

    failures: list[str] = []
    if rule.allowed_channels and request.channel not in rule.allowed_channels:
        failures.append(f"channel:{request.channel}")
    if rule.allowed_segments and request.segment not in rule.allowed_segments:
        failures.append(f"segment:{request.segment}")
    if rule.allowed_city_tiers and request.city_tier not in rule.allowed_city_tiers:
        failures.append(f"city_tier:{request.city_tier}")
    if rule.excluded_categories and request.category in rule.excluded_categories:
        failures.append(f"excluded_category:{request.category}")

    if failures:
        return CrowdMatchResult(
            matched=False,
            rule_id=rule.rule_id,
            reason="crowd_predicate_mismatch",
            failed_predicates=tuple(failures),
        )

    if not rule.release_windows:
        return CrowdMatchResult(
            matched=True,
            rule_id=rule.rule_id,
            reason="matched_unbounded",
            matched_window_id="always_open",
            active_ramp_bps=MAX_RAMP_BPS,
            ramp_bucket=0,
        )

    active_window = resolve_active_window(request.request_ts, rule.release_windows)
    if active_window is None:
        return CrowdMatchResult(
            matched=False,
            rule_id=rule.rule_id,
            reason="outside_release_window",
            failed_predicates=("release_windows",),
        )

    if active_window.ramp_bps == 0:
        return CrowdMatchResult(
            matched=False,
            rule_id=rule.rule_id,
            reason="window_ramp_zero",
            matched_window_id=active_window.window_id,
            active_ramp_bps=0,
            failed_predicates=("ramp_quota",),
        )

    ramp_bucket = compute_ramp_gate_bucket(request.user_id, rule.rule_id, active_window.window_id)
    if ramp_bucket >= active_window.ramp_bps:
        return CrowdMatchResult(
            matched=False,
            rule_id=rule.rule_id,
            reason="ramp_quota_holdout",
            matched_window_id=active_window.window_id,
            active_ramp_bps=active_window.ramp_bps,
            ramp_bucket=ramp_bucket,
            failed_predicates=("ramp_quota",),
        )

    return CrowdMatchResult(
        matched=True,
        rule_id=rule.rule_id,
        reason="matched_release_window",
        matched_window_id=active_window.window_id,
        active_ramp_bps=active_window.ramp_bps,
        ramp_bucket=ramp_bucket,
    )
