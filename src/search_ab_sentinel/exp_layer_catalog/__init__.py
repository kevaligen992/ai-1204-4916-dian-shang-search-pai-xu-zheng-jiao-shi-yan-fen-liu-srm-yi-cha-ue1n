"""Orthogonal experiment layer catalog module (M1)."""

from .contracts import (
    CatalogSnapshot,
    LayerConfig,
    LayerRevision,
    LayerValidationError,
    StaleVersionConflictError,
    VariantAllocation,
    WindowOverlapConflictError,
)
from .service import ExpLayerCatalogService

__all__ = [
    "CatalogSnapshot",
    "ExpLayerCatalogService",
    "LayerConfig",
    "LayerRevision",
    "LayerValidationError",
    "StaleVersionConflictError",
    "VariantAllocation",
    "WindowOverlapConflictError",
]
