"""Experiment closeout (结案) entry: mature-window verdict, reviewable receipt, breaker rollback (M7).

The closeout engine renders a go-live verdict *before* every attribution window has fully
elapsed, while never counting an immature exposure as a zero-conversion bucket. Late-arriving
conversion records are recomputed against the already-matured window, and a circuit-breaker
trip after closeout re-judges the original receipt to ROLLBACK without mutating the original
evidence. Retrying the same closure number is idempotent and never creates a second receipt.
"""

from .contracts import (
    ClosureDecision,
    ClosureMaturitySummary,
    ClosureReceipt,
    ClosureRevision,
    MaturedBucketMetric,
)
from .service import ExperimentClosureService

__all__ = [
    "ClosureDecision",
    "ClosureMaturitySummary",
    "ClosureReceipt",
    "ClosureRevision",
    "ExperimentClosureService",
    "MaturedBucketMetric",
]
