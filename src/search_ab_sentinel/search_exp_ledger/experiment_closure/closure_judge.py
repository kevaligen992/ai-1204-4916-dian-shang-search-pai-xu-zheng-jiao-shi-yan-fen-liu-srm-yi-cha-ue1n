"""Maturity-aware closeout judge: recomputes late conversions over matured windows only.

Key safety property: an exposure whose attribution window has not elapsed by the verdict
cutoff is *excluded* from the denominator. It is never silently counted as a zero-conversion
bucket, which would bias the go-live verdict downward. Conversions arriving late are re-run
through the causal M4 attribution against the matured exposure set, so the verdict always
reflects the freshest matured evidence available at cutoff time.
"""

from __future__ import annotations

from search_ab_sentinel.core import PolicyConfig, compute_canonical_digest
from search_ab_sentinel.exposure_attribution.attribution_engine import (
    run_causal_attribution,
)
from search_ab_sentinel.exposure_attribution.contracts import (
    ConversionEvent,
    ExposureRecord,
)

from .contracts import (
    ClosureDecision,
    ClosureMaturitySummary,
    MaturedBucketMetric,
)


def partition_maturity(
    exposures: list[ExposureRecord],
    cutoff_ts: int,
    attribution_window_sec: int,
) -> tuple[list[ExposureRecord], list[ExposureRecord]]:
    """Split exposures into matured vs. immature relative to the verdict cutoff.

    An exposure is mature once ``exposure_ts + attribution_window_sec <= cutoff_ts``: by the
    cutoff the whole causal window has elapsed, so any in-window conversion could have arrived.
    Immature exposures are returned separately and must never enter the conversion denominator.
    """
    mature: list[ExposureRecord] = []
    immature: list[ExposureRecord] = []
    for exp in exposures:
        if exp.exposure_ts + attribution_window_sec <= cutoff_ts:
            mature.append(exp)
        else:
            immature.append(exp)
    return mature, immature


def _to_mature_metrics(
    report: AttributionReport,
    immature_counts: dict[str, int],
    control_variant_id: str,
    policy: PolicyConfig,
) -> tuple[MaturedBucketMetric, ...]:
    """Project an M4 attribution report (mature exposures only) onto closeout metric contracts."""
    by_variant = {metric.variant_id: metric for metric in report.bucket_metrics}
    variant_ids = sorted(set(by_variant.keys()) | set(immature_counts.keys()))
    raw: list[MaturedBucketMetric] = []
    for variant_id in variant_ids:
        metric = by_variant.get(variant_id)
        exposures = metric.exposures if metric is not None else 0
        conversions = metric.conversions if metric is not None else 0
        gmv = metric.total_gmv if metric is not None else 0.0
        raw_cvr = metric.raw_cvr if metric is not None else 0.0
        smoothed = metric.smoothed_cvr if metric is not None else 0.0
        wilson_low = metric.wilson_ci_low if metric is not None else 0.0
        wilson_high = metric.wilson_ci_high if metric is not None else 0.0
        degraded = metric.degraded_zero_positive if metric is not None else True
        raw.append(
            MaturedBucketMetric(
                variant_id=variant_id,
                mature_exposures=exposures,
                immature_exposures=immature_counts.get(variant_id, 0),
                mature_conversions=conversions,
                total_gmv=gmv,
                mature_cvr=raw_cvr,
                smoothed_cvr=smoothed,
                wilson_ci_low=wilson_low,
                wilson_ci_high=wilson_high,
                degraded_zero_positive=degraded,
            )
        )

    # Reuse the same zero-baseline-safe relative lift semantics as M4.
    ctrl_cvr = 0.0
    ctrl_metric = by_variant.get(control_variant_id)
    if ctrl_metric is not None and ctrl_metric.exposures > 0:
        ctrl_cvr = ctrl_metric.raw_cvr

    enriched: list[MaturedBucketMetric] = []
    for item in raw:
        if item.variant_id == control_variant_id:
            enriched.append(
                MaturedBucketMetric(**{**item.__dict__, "relative_lift_vs_control": 0.0})
            )
        elif ctrl_metric is None or ctrl_metric.exposures == 0 or ctrl_cvr <= 0.0:
            enriched.append(
                MaturedBucketMetric(**{**item.__dict__, "relative_lift_vs_control": None})
            )
        else:
            lift = (item.mature_cvr - ctrl_cvr) / ctrl_cvr
            enriched.append(
                MaturedBucketMetric(**{**item.__dict__, "relative_lift_vs_control": lift})
            )
    return tuple(enriched)


def evaluate_closeout(
    layer_id: str,
    experiment_id: str,
    control_variant_id: str,
    exposures: list[ExposureRecord],
    conversions: list[ConversionEvent],
    cutoff_ts: int,
    attribution_window_sec: int,
    policy: PolicyConfig,
    expected_variants: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Recompute matured-window evidence and render a RELEASE / PENDING verdict.

    Returns a dict carrying the maturity partition, matured bucket metrics, reason codes and
    decision. Late-arriving conversions are naturally handled because M4 is re-executed over the
    full conversion stream against the matured exposure subset at every closeout attempt.
    """
    mature_exps, immature_exps = partition_maturity(exposures, cutoff_ts, attribution_window_sec)
    immature_counts: dict[str, int] = {}
    for exp in immature_exps:
        immature_counts[exp.variant_id] = immature_counts.get(exp.variant_id, 0) + 1

    maturity = ClosureMaturitySummary(
        cutoff_ts=cutoff_ts,
        attribution_window_sec=attribution_window_sec,
        total_exposures=len(exposures),
        mature_exposures=len(mature_exps),
        immature_exposures=len(immature_exps),
        all_windows_mature=len(immature_exps) == 0,
        mature_variants=tuple(sorted({exp.variant_id for exp in mature_exps})),
        excluded_immature_variants=tuple(sorted(immature_counts.keys())),
    )

    # Re-run causal attribution on the MATURED exposure subset; immature exposures are absent
    # from the denominator rather than counted as zero-conversion rows.
    report = run_causal_attribution(
        layer_id=layer_id,
        control_variant_id=control_variant_id,
        exposures=mature_exps,
        conversions=conversions,
        attribution_window_sec=attribution_window_sec,
        expected_variants=expected_variants,
        prior_alpha=policy.smoothing_prior_alpha,
        prior_beta=policy.smoothing_prior_beta,
        z_value=policy.z_confidence,
    )
    bucket_metrics = _to_mature_metrics(report, immature_counts, control_variant_id, policy)

    reason_codes: list[str] = []
    decision = ClosureDecision.PENDING

    min_per_variant = policy.closure_min_mature_exposures_per_variant
    required_variants = set(expected_variants) | {control_variant_id}
    mature_by_variant = {metric.variant_id: metric.mature_exposures for metric in bucket_metrics}
    underpowered = [
        variant_id
        for variant_id in sorted(required_variants)
        if mature_by_variant.get(variant_id, 0) < min_per_variant
    ]

    if not mature_exps:
        reason_codes.append("no_mature_exposure_window")
    if underpowered:
        reason_codes.append(
            "insufficient_mature_sample:" + ",".join(
                f"{vid}={mature_by_variant.get(vid, 0)}<{min_per_variant}" for vid in underpowered
            )
        )

    ctrl = next((m for m in bucket_metrics if m.variant_id == control_variant_id), None)
    treatments = [m for m in bucket_metrics if m.variant_id != control_variant_id]
    if ctrl is not None and ctrl.mature_conversions == 0 and ctrl.mature_exposures > 0:
        reason_codes.append("zero_control_positive_guard")
    if any(m.mature_conversions == 0 and m.mature_exposures > 0 for m in treatments):
        reason_codes.append("zero_treatment_positive_guard")

    min_lift = policy.closure_release_min_relative_lift
    min_wilson_low = policy.closure_release_min_wilson_lower_bound
    lift_failures: list[str] = []
    wilson_failures: list[str] = []
    for metric in treatments:
        lift = metric.relative_lift_vs_control
        if lift is None or lift < min_lift:
            lift_failures.append(
                f"{metric.variant_id}:lift={'n/a' if lift is None else round(lift, 4)}"
            )
        if metric.wilson_ci_low < min_wilson_low:
            wilson_failures.append(
                f"{metric.variant_id}:wilson_low={round(metric.wilson_ci_low, 4)}"
            )

    sample_ready = bool(mature_exps) and not underpowered
    evidence_ready = sample_ready and not lift_failures and not wilson_failures
    if sample_ready and lift_failures:
        reason_codes.append("lift_below_release_threshold:" + "|".join(lift_failures))
    if sample_ready and wilson_failures:
        reason_codes.append("wilson_lower_bound_below_threshold:" + "|".join(wilson_failures))

    if evidence_ready:
        decision = ClosureDecision.RELEASE
        reason_codes.append("mature_evidence_meets_release_bar")
    elif not reason_codes:
        reason_codes.append("inconclusive_pending")

    evidence_digest = compute_canonical_digest(
        {
            "layer_id": layer_id,
            "cutoff_ts": cutoff_ts,
            "attribution_window_sec": attribution_window_sec,
            "mature_exposure_ids": sorted(exp.exposure_id for exp in mature_exps),
            "conversion_ids": sorted(conv.event_id for conv in conversions),
            "bucket_metrics": [item.to_dict() for item in bucket_metrics],
        }
    )

    return {
        "decision": decision,
        "reason_codes": tuple(reason_codes),
        "maturity": maturity,
        "bucket_metrics": bucket_metrics,
        "attribution_report": report,
        "evidence_digest": evidence_digest,
        "immature_counts": immature_counts,
    }
