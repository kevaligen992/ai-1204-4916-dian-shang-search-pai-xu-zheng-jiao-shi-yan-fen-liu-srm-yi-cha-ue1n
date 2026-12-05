"""Service facade for causal search exposure attribution and bucket metric summaries (M4)."""

from __future__ import annotations

from typing import Any

from search_ab_sentinel.core import PolicyConfig
from search_ab_sentinel.exp_layer_catalog.contracts import LayerConfig

from .attribution_engine import (
    attach_relative_lifts,
    compute_bucket_summary,
    run_causal_attribution,
)
from .contracts import (
    AttributionReport,
    BucketMetricSummary,
    ConversionEvent,
    ExposureRecord,
)


class ExposureAttributionService:
    """Service coordinating exposure/conversion parsing and causal metric computation."""

    def __init__(self, policy: PolicyConfig | None = None) -> None:
        self._policy = policy or PolicyConfig()

    def parse_exposures(
        self,
        items: list[ExposureRecord | dict[str, Any]],
    ) -> list[ExposureRecord]:
        return [
            item if isinstance(item, ExposureRecord) else ExposureRecord.from_dict(item)
            for item in items
        ]

    def parse_conversions(
        self,
        items: list[ConversionEvent | dict[str, Any]],
    ) -> list[ConversionEvent]:
        return [
            item if isinstance(item, ConversionEvent) else ConversionEvent.from_dict(item)
            for item in items
        ]

    def attribute_layer(
        self,
        layer_id: str,
        control_variant_id: str,
        exposures: list[ExposureRecord | dict[str, Any]],
        conversions: list[ConversionEvent | dict[str, Any]],
        attribution_window_sec: int | None = None,
        expected_variants: tuple[str, ...] = (),
    ) -> AttributionReport:
        window = (
            attribution_window_sec
            if attribution_window_sec is not None
            else self._policy.attribution_window_sec
        )
        parsed_exp = self.parse_exposures(exposures)
        parsed_conv = self.parse_conversions(conversions)
        return run_causal_attribution(
            layer_id=layer_id,
            control_variant_id=control_variant_id,
            exposures=parsed_exp,
            conversions=parsed_conv,
            attribution_window_sec=window,
            expected_variants=expected_variants,
            prior_alpha=self._policy.smoothing_prior_alpha,
            prior_beta=self._policy.smoothing_prior_beta,
            z_value=self._policy.z_confidence,
        )

    def attribute_for_layer_config(
        self,
        layer: LayerConfig,
        exposures: list[ExposureRecord | dict[str, Any]],
        conversions: list[ConversionEvent | dict[str, Any]],
        attribution_window_sec: int | None = None,
    ) -> AttributionReport:
        return self.attribute_layer(
            layer_id=layer.layer_id,
            control_variant_id=layer.control_variant_id,
            exposures=exposures,
            conversions=conversions,
            attribution_window_sec=attribution_window_sec,
            expected_variants=layer.variant_ids(),
        )

    def summarize_counts_safely(
        self,
        control_variant_id: str,
        bucket_counts: list[dict[str, Any]],
    ) -> tuple[BucketMetricSummary, ...]:
        """Compute zero-positive safe metrics directly from aggregated exposure/conversion counts."""
        raw = [
            compute_bucket_summary(
                variant_id=str(item["variant_id"]),
                exposures=int(item["exposures"]),
                conversions=int(item["conversions"]),
                total_gmv=float(item.get("total_gmv", 0.0)),
                prior_alpha=self._policy.smoothing_prior_alpha,
                prior_beta=self._policy.smoothing_prior_beta,
                z_value=self._policy.z_confidence,
            )
            for item in bucket_counts
        ]
        return attach_relative_lifts(raw, control_variant_id=control_variant_id)
