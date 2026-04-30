"""Test-only handler stubs.

This module is loaded ONLY when `PRELUDE_TEST_HANDLER` is non-empty in the
environment, by `api.api.lifespan`. Production startups never import it,
so production behaviour is unaffected.

The env var's value is the name of a stub to install for `JobType.GENERATE_WIKI`.
Adding a new stub:

    @register_stub("my_scenario")
    async def _stub_my_scenario(job, store):
        # ... canned behaviour ...

Then run the dev server with:

    PRELUDE_TEST_HANDLER=my_scenario ./start.sh

Playwright fixtures pick the stub by name. See
`docs/SCHEDULER_UI_TEST_PLAN.md` §1.2 for the contract.
"""
from __future__ import annotations

import asyncio
import logging
import os
from datetime import timedelta
from typing import Awaitable, Callable

from api.job_model import (
    JobProgress,
    JobType,
    PreludeJob,
    RateLimitError,
    RetryableError,
    now_aware,
)
from api.jobs import register


logger = logging.getLogger(__name__)


HandlerFn = Callable[[PreludeJob, "JobStore"], Awaitable[None]]  # type: ignore
_STUBS: dict[str, HandlerFn] = {}


def register_stub(name: str):
    def decorate(fn: HandlerFn) -> HandlerFn:
        _STUBS[name] = fn
        return fn
    return decorate


# ---------------------------------------------------------------------------
# Stubs
# ---------------------------------------------------------------------------

@register_stub("instant_complete")
async def _stub_instant_complete(job: PreludeJob, store) -> None:
    """Completes immediately. Useful for `jobs_page.spec.ts` happy-path."""
    progress = JobProgress(steps_total=1, steps_done=1,
                           current_step="done",
                           pages_total=3, pages_completed=3,
                           pages_done=["a", "b", "c"])
    await store.update_progress(job.job_id, progress)


@register_stub("slow_running")
async def _stub_slow_running(job: PreludeJob, store) -> None:
    """Sleeps 30s with periodic progress writes. Used by drawer + cancel tests."""
    for i in range(60):
        await asyncio.sleep(0.5)
        progress = JobProgress(
            steps_total=8, steps_done=min(i // 8, 8),
            current_step=f"step {i // 8}",
            pages_total=12, pages_completed=min(i, 12),
            pages_done=[f"p{n}" for n in range(min(i, 12))],
        )
        await store.update_progress(job.job_id, progress)


@register_stub("rate_limit_then_complete")
async def _stub_rate_limit_then_complete(job: PreludeJob, store) -> None:
    """First call → RATE_LIMITED. After resume → completes.

    Tracks attempts via the job's resume_context (counter survives the
    transition, unlike a module-level dict).
    """
    import json
    ctx = json.loads(job.resume_context or "{}") or {}
    attempts = ctx.get("attempts", 0) + 1
    ctx["attempts"] = attempts
    await store.update_resume_context(job.job_id, ctx)

    if attempts == 1:
        raise RateLimitError(
            retry_at=now_aware() - timedelta(seconds=1),  # immediately due
            scope="provider", provider=job.provider,
            message="overloaded (stub)",
        )
    # second attempt completes
    progress = JobProgress(steps_total=1, steps_done=1, current_step="done",
                           pages_total=2, pages_completed=2,
                           pages_done=["x", "y"])
    await store.update_progress(job.job_id, progress)


@register_stub("always_fail")
async def _stub_always_fail(job: PreludeJob, store) -> None:
    raise RuntimeError("stubbed failure")


@register_stub("rate_limit_persistent")
async def _stub_rate_limit_persistent(job: PreludeJob, store) -> None:
    """Rate-limit with retry_at one hour out — keeps the provider
    unavailable for the duration of the E2E test so the QuotaBanner
    component is reliably visible.

    Distinct from `rate_limit_then_complete` (which has retry_at in
    the past so the scheduler immediately re-queues it, exercising
    the resume cycle but flapping the QuotaBanner visibility window
    closed within ~30s — useless for asserting banner presence).

    Use this stub when the test cares about the provider-unavailable
    UI surface, not the resume cycle. Persistence in the same
    backend session is achieved naturally because `retry_at` is far
    in the future and the scheduler tick won't promote the job.
    """
    await store.update_resume_context(
        job.job_id, {"phase": "rate_limited_persistent"},
    )
    raise RateLimitError(
        retry_at=now_aware() + timedelta(hours=1),
        scope="provider", provider=job.provider,
        message="overloaded (stub: persistent)",
    )


@register_stub("retryable_then_complete")
async def _stub_retryable_then_complete(job: PreludeJob, store) -> None:
    if job.retry_count == 0:
        raise RetryableError("stubbed transient failure")
    progress = JobProgress(steps_total=1, steps_done=1, current_step="done")
    await store.update_progress(job.job_id, progress)


# ---------------------------------------------------------------------------
# Lifespan hook
# ---------------------------------------------------------------------------

def install_from_env() -> None:
    """If PRELUDE_TEST_HANDLER is set, install the named stub for EVERY
    registered JobType.

    Called from api.api.lifespan when the env var is non-empty. No-op
    otherwise. Logs a warning that test stubs are active so it's
    obvious in production logs if someone misconfigures the deploy.

    Registering for every JobType means a single stub can drive an
    onboarding E2E that exercises GENERATE_WIKI → STALE_UPDATE →
    FULL_REGEN in sequence with one PRELUDE_TEST_HANDLER value.
    Stubs that need different behaviour per type should branch
    internally on `job.job_type`.
    """
    name = (os.environ.get("PRELUDE_TEST_HANDLER") or "").strip()
    if not name:
        return
    stub = _STUBS.get(name)
    if stub is None:
        raise RuntimeError(
            f"PRELUDE_TEST_HANDLER={name!r} but no stub by that name. "
            f"Available: {sorted(_STUBS)}"
        )
    types = [t for t in JobType]
    logger.warning(
        f"PRELUDE_TEST_HANDLER active: {[t.value for t in types]} are all "
        f"stubbed with {name!r}. This must NOT be set in production."
    )
    for job_type in types:
        register(job_type, stub)
