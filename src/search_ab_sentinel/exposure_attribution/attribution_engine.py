"""Causal exposure-to-conversion attribution engine and zero-positive safe metrics."""

from __future__ import annotations

import math
from collections import defaultdict

from .contracts import (
    AttributedConversion,
    AttributionReport,
    BucketMetricSummary,
    ConversionEvent,
    ExposureRecord,
    RejectedConversion,
)


def compute_wilson_interval(
    successes: int,
    trials: int,
    z_value: float = 1.959963984540054,
) -> tuple[float, float]:
    """Compute a finite Wilson score confidence interval safe for 0 trials or 0 successes."""
    if trials <= 0:
        return (0.0, 0.0)
    clamped = max(0, min(successes, trials))
    p_hat = clamped / trials
    z2 = z_value * z_value
    denom = 1.0 + z2 / trials
    center = (p_hat + z2 / (2.0 * trials)) / denom
    radical = math.sqrt((p_hat * (1.0 - p_hat) / trials) + (z2 / (4.0 * trials * trials)))
    margin = (z_value * radical) / denom
    low = max(0.0, center - margin)
    high = min(1.0, center + margin)
    return (low, high)


def compute_bucket_summary(
    variant_id: str,
    exposures: int,
    conversions: int,
    total_gmv: float,
    prior_alpha: float = 0.5,
    prior_beta: float = 0.5,
    z_value: float = 1.959963984540054,
) -> BucketMetricSummary:
    """Compute conversion, GMV, and confidence metrics without division-by-zero on empty positive buckets."""
    safe_exposures = max(0, exposures)
    safe_conversions = max(0, conversions)
    raw_cvr = (safe_conversions / safe_exposures) if safe_exposures > 0 else 0.0
    smoothed_denom = safe_exposures + prior_alpha + prior_beta
    smoothed_cvr = (safe_conversions + prior_alpha) / smoothed_denom if smoothed_denom > 0 else 0.0
    wilson_low, wilson_high = compute_wilson_interval(safe_conversions, safe_exposures, z_value=z_value)
    avg_gmv_per_exposure = (total_gmv / safe_exposures) if safe_exposures > 0 else 0.0
    avg_order_value = (total_gmv / safe_conversions) if safe_conversions > 0 else 0.0
    degraded_zero = safe_exposures == 0 or safe_conversions == 0
    return BucketMetricSummary(
        variant_id=variant_id,
        exposures=safe_exposures,
        conversions=safe_conversions,
        total_gmv=total_gmv,
        raw_cvr=raw_cvr,
        smoothed_cvr=smoothed_cvr,
        wilson_ci_low=wilson_low,
        wilson_ci_high=wilson_high,
        avg_gmv_per_exposure=avg_gmv_per_exposure,
        avg_order_value=avg_order_value,
        degraded_zero_positive=degraded_zero,
    )


def attach_relative_lifts(
    summaries: list[BucketMetricSummary],
    control_variant_id: str,
) -> tuple[BucketMetricSummary, ...]:
    """Attach safe relative lift vs control while guarding zero-conversion baselines."""
    ctrl = next((item for item in summaries if item.variant_id == control_variant_id), None)
    ctrl_cvr = ctrl.raw_cvr if ctrl is not None else 0.0

    enriched: list[BucketMetricSummary] = []
    for item in summaries:
        if item.variant_id == control_variant_id:
            status = "zero_baseline_guard" if item.conversions == 0 else "baseline"
            enriched.append(
                BucketMetricSummary(
                    **{**item.__dict__, "relative_lift_vs_control": 0.0, "lift_status": status}
                )
            )
            continue

        if ctrl is None or ctrl.exposures == 0 or ctrl_cvr <= 0.0:
            enriched.append(
                BucketMetricSummary(
                    **{
                        **item.__dict__,
                        "relative_lift_vs_control": None,
                        "lift_status": "zero_baseline_guard",
                    }
                )
            )
            continue

        lift = (item.raw_cvr - ctrl_cvr) / ctrl_cvr
        status = "zero_positive_treatment" if item.conversions == 0 else "computed"
        enriched.append(
            BucketMetricSummary(
                **{
                    **item.__dict__,
                    "relative_lift_vs_control": lift,
                    "lift_status": status,
                }
            )
        )
    return tuple(enriched)


def run_causal_attribution(
    layer_id: str,
    control_variant_id: str,
    exposures: list[ExposureRecord],
    conversions: list[ConversionEvent],
    attribution_window_sec: int = 3600,
    expected_variants: tuple[str, ...] = (),
    prior_alpha: float = 0.5,
    prior_beta: float = 0.5,
    z_value: float = 1.959963984540054,
) -> AttributionReport:
    """Attribute conversion events to exposures with strict temporal causality and zero-positive guards."""
    if attribution_window_sec <= 0:
        raise ValueError("attribution_window_sec must be strictly positive")

    layer_exposures = [exp for exp in exposures if exp.layer_id == layer_id]
    by_request: dict[str, ExposureRecord] = {}
    by_user: dict[str, list[ExposureRecord]] = defaultdict(list)
    exposure_counts: dict[str, int] = defaultdict(int)

    for variant_id in expected_variants:
        exposure_counts.setdefault(variant_id, 0)
    exposure_counts.setdefault(control_variant_id, 0)

    for exp in sorted(layer_exposures, key=lambda item: (item.exposure_ts, item.exposure_id)):
        by_request[exp.request_id] = exp
        by_user[exp.user_id].append(exp)
        exposure_counts[exp.variant_id] += 1

    attributed: list[AttributedConversion] = []
    rejected: list[RejectedConversion] = []
    seen_event_ids: set[str] = set()
    future_leak_count = 0
    expired_count = 0

    conversions_by_variant: dict[str, int] = defaultdict(int)
    gmv_by_variant: dict[str, float] = defaultdict(float)

    for conv in sorted(conversions, key=lambda item: (item.event_ts, item.event_id)):
        if conv.event_id in seen_event_ids:
            rejected.append(
                RejectedConversion(
                    event_id=conv.event_id,
                    user_id=conv.user_id,
                    event_ts=conv.event_ts,
                    reason="duplicate_event_id",
                )
            )
            continue
        seen_event_ids.add(conv.event_id)

        matched_exp: ExposureRecord | None = None
        if conv.request_id is not None and conv.request_id in by_request:
            candidate = by_request[conv.request_id]
            if candidate.user_id != conv.user_id:
                rejected.append(
                    RejectedConversion(
                        event_id=conv.event_id,
                        user_id=conv.user_id,
                        event_ts=conv.event_ts,
                        reason="user_request_mismatch",
                        reference_exposure_ts=candidate.exposure_ts,
                    )
                )
                continue
            # strictly reject future leakage where conversion precedes exposure
            if conv.event_ts < candidate.exposure_ts:
                future_leak_count += 1
                rejected.append(
                    RejectedConversion(
                        event_id=conv.event_id,
                        user_id=conv.user_id,
                        event_ts=conv.event_ts,
                        reason="future_conversion_leakage",
                        reference_exposure_ts=candidate.exposure_ts,
                    )
                )
                continue
            if conv.event_ts >= candidate.exposure_ts + attribution_window_sec:
                expired_count += 1
                rejected.append(
                    RejectedConversion(
                        event_id=conv.event_id,
                        user_id=conv.user_id,
                        event_ts=conv.event_ts,
                        reason="attribution_window_expired",
                        reference_exposure_ts=candidate.exposure_ts,
                    )
                )
                continue
            matched_exp = candidate
        else:
            user_exps = by_user.get(conv.user_id, [])
            if not user_exps:
                rejected.append(
                    RejectedConversion(
                        event_id=conv.event_id,
                        user_id=conv.user_id,
                        event_ts=conv.event_ts,
                        reason="no_prior_exposure",
                    )
                )
                continue
            # point-in-time last-touch lookup strictly excluding future exposures
            prior_exps = [e for e in user_exps if e.exposure_ts <= conv.event_ts]
            if not prior_exps:
                future_leak_count += 1
                earliest = user_exps[0]
                rejected.append(
                    RejectedConversion(
                        event_id=conv.event_id,
                        user_id=conv.user_id,
                        event_ts=conv.event_ts,
                        reason="future_conversion_leakage",
                        reference_exposure_ts=earliest.exposure_ts,
                    )
                )
                continue
            latest_prior = prior_exps[-1]
            if conv.event_ts >= latest_prior.exposure_ts + attribution_window_sec:
                expired_count += 1
                rejected.append(
                    RejectedConversion(
                        event_id=conv.event_id,
                        user_id=conv.user_id,
                        event_ts=conv.event_ts,
                        reason="attribution_window_expired",
                        reference_exposure_ts=latest_prior.exposure_ts,
                    )
                )
                continue
            matched_exp = latest_prior

        lag = conv.event_ts - matched_exp.exposure_ts
        attributed.append(
            AttributedConversion(
                event_id=conv.event_id,
                exposure_id=matched_exp.exposure_id,
                layer_id=layer_id,
                variant_id=matched_exp.variant_id,
                user_id=conv.user_id,
                event_type=conv.event_type,
                lag_sec=lag,
                gmv=conv.gmv,
            )
        )
        conversions_by_variant[matched_exp.variant_id] += 1
        gmv_by_variant[matched_exp.variant_id] += conv.gmv

    all_variants = sorted(set(exposure_counts.keys()) | set(conversions_by_variant.keys()))
    raw_summaries = [
        compute_bucket_summary(
            variant_id=variant_id,
            exposures=exposure_counts.get(variant_id, 0),
            conversions=conversions_by_variant.get(variant_id, 0),
            total_gmv=gmv_by_variant.get(variant_id, 0.0),
            prior_alpha=prior_alpha,
            prior_beta=prior_beta,
            z_value=z_value,
        )
        for variant_id in all_variants
    ]
    summaries = attach_relative_lifts(raw_summaries, control_variant_id=control_variant_id)

    return AttributionReport(
        layer_id=layer_id,
        control_variant_id=control_variant_id,
        attribution_window_sec=attribution_window_sec,
        total_exposures=len(layer_exposures),
        total_attributed=len(attributed),
        total_rejected=len(rejected),
        rejected_future_leakage=future_leak_count,
        rejected_window_expired=expired_count,
        exposure_counts=dict(sorted(exposure_counts.items())),
        bucket_metrics=summaries,
        attributed_events=tuple(attributed),
        rejected_events=tuple(rejected),
    )
