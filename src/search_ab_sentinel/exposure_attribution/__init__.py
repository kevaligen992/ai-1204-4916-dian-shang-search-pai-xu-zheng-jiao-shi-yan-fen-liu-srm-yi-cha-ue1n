"""Search exposure and conversion attribution module with anti-leakage and zero-positive guards (M4)."""

from .contracts import (
    AttributedConversion,
    AttributionReport,
    BucketMetricSummary,
    ConversionEvent,
    ExposureRecord,
    RejectedConversion,
)
from .service import ExposureAttributionService

__all__ = [
    "AttributedConversion",
    "AttributionReport",
    "BucketMetricSummary",
    "ConversionEvent",
    "ExposureAttributionService",
    "ExposureRecord",
    "RejectedConversion",
]
