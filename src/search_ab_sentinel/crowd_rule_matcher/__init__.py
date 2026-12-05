"""Search crowd targeting rule and half-open release window matcher (M3)."""

from .contracts import (
    CrowdMatchResult,
    CrowdRuleConfig,
    CrowdRuleValidationError,
    ReleaseWindow,
    SearchRequestContext,
)
from .service import CrowdRuleMatcherService

__all__ = [
    "CrowdMatchResult",
    "CrowdRuleConfig",
    "CrowdRuleMatcherService",
    "CrowdRuleValidationError",
    "ReleaseWindow",
    "SearchRequestContext",
]
