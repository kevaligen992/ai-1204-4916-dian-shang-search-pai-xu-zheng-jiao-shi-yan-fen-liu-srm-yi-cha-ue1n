"""SRM chi-square watchdog and numerically stable effect-size evaluator (M5)."""

from .contracts import (
    LogOddsPosteriorResult,
    MetricEffectResult,
    SrmCheckReport,
    SrmVariantDrift,
    WelfordStats,
)
from .service import SrmChi2WatchdogService

__all__ = [
    "LogOddsPosteriorResult",
    "MetricEffectResult",
    "SrmCheckReport",
    "SrmChi2WatchdogService",
    "SrmVariantDrift",
    "WelfordStats",
]
