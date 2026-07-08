"""Job handler registry.

Each job type's handler lives in its own module under api/jobs/.  The
executor imports JOB_HANDLERS from here. Adding a new job type =
one new file + one row in this dict.
"""
from __future__ import annotations

from typing import Awaitable, Callable, TYPE_CHECKING

from api.job_model import JobType

if TYPE_CHECKING:  # avoid runtime import cycle
    from api.job_model import PreludeJob
    from api.job_store import JobStore


HandlerFn = Callable[["PreludeJob", "JobStore"], Awaitable[None]]


# Populated by individual handler modules at import time.
JOB_HANDLERS: dict[JobType, HandlerFn] = {}


def register(job_type: JobType, handler: HandlerFn) -> None:
    """Register a handler for a job type. Last write wins; tests patch this."""
    JOB_HANDLERS[job_type] = handler


# Job types that consume LLM provider quota and must serialize on the
# per-provider lock.
LLM_JOB_TYPES: set[JobType] = {
    JobType.GENERATE_WIKI, JobType.STALE_UPDATE, JobType.CONFLICT_RECONCILE,
    JobType.FAQ_MAINTENANCE,
}
