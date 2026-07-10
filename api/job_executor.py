"""JobExecutor — the asyncio loop that dispatches jobs from the store.

Responsible for:
- dequeue → dispatch (one job at a time per provider for LLM jobs)
- catching RateLimitError / RetryableError / CancelledError / Exception
  and routing them through transition()
- per-provider LLM lock so two LLM jobs never burn the same provider's
  quota concurrently
- two-phase shutdown with a grace window — `shutdown_clean=true` ONLY if
  every in-flight task drained inside the grace window
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import random
from datetime import timedelta
from typing import Optional

from api.job_model import (
    JobStatus,
    PreludeJob,
    Priority,
    RateLimitError,
    RetryableError,
    TriggerType,
    now_aware,
)
from api.job_store import IdempotencyConflict, JobStore
from api.jobs import JOB_HANDLERS, LLM_JOB_TYPES


logger = logging.getLogger(__name__)


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


# Rate-limit fallback delay (used when the error doesn't carry retry_at).
DEFAULT_RATE_LIMIT_DELAY_SECONDS = _env_int(
    "PRELUDE_RATE_LIMIT_DEFAULT_DELAY_SECONDS", 3600
)

# Transient-retry exponential backoff knobs.
RETRY_BASE_SECONDS    = _env_int("PRELUDE_RETRY_BASE_SECONDS",   5)
RETRY_BACKOFF_FACTOR  = _env_int("PRELUDE_RETRY_BACKOFF_FACTOR", 4)
RETRY_MAX_SECONDS     = _env_int("PRELUDE_RETRY_MAX_SECONDS",    300)

DEQUEUE_IDLE_SLEEP_SECONDS = 5


def backoff_delay(retry_count: int) -> timedelta:
    """Exponential backoff with ≤10% jitter, capped at RETRY_MAX_SECONDS.

    retry_count is the number of *prior* retries: 0 for the first retry.
    """
    capped = min(
        RETRY_BASE_SECONDS * (RETRY_BACKOFF_FACTOR ** max(retry_count, 0)),
        RETRY_MAX_SECONDS,
    )
    jitter = random.uniform(0, capped * 0.1)
    return timedelta(seconds=capped + jitter)


# ---------------------------------------------------------------------------
# JobExecutor
# ---------------------------------------------------------------------------

class JobExecutor:
    def __init__(self, store: JobStore,
                 candidate_providers: Optional[set[str]] = None):
        self._store = store
        # The set of providers this server can run jobs for. Tests may pass
        # a small set; production wires it up from configured providers.
        self._candidate_providers = (
            candidate_providers or {"claude-code-subscription"}
        )
        self._running: dict[str, asyncio.Task] = {}
        self._llm_locks: dict[str, asyncio.Lock] = {}
        self._draining = asyncio.Event()
        self._shutdown_done = asyncio.Event()
        # Tracks job IDs whose CancelledError originated from a user-issued
        # cancel(), not a shutdown drain. Anything CancelledError NOT in this
        # set is treated as system-induced — the job is rescued back to
        # PENDING (URGENT) instead of being marked CANCELLED. This keeps
        # explicit user-cancellations terminal while making every other
        # cancel/kill/api-fault path resumable.
        self._user_cancelled: set[str] = set()

    # ------------------------------------------------------------------
    # Main loop
    # ------------------------------------------------------------------

    async def run(self) -> None:
        """Loop: dequeue and dispatch until shutdown is requested."""
        while not self._draining.is_set():
            try:
                available = await self._store.filter_providers(
                    self._candidate_providers
                )
                job = await self._store.dequeue_next(available)
            except Exception:
                logger.exception("dequeue error")
                await asyncio.sleep(DEQUEUE_IDLE_SLEEP_SECONDS)
                continue

            if job is None:
                await asyncio.sleep(DEQUEUE_IDLE_SLEEP_SECONDS)
                continue

            # Drain race: shutdown was requested between dequeue_next
            # returning the row and us spawning the task. Roll back the
            # dequeue so the job stays PENDING (next startup picks it up).
            if self._draining.is_set():
                try:
                    await self._store.rollback_dequeue(job.job_id)
                except Exception:
                    logger.exception(
                        f"[{job.job_id}] rollback_dequeue failed"
                    )
                continue

            self._spawn(job)

    def _spawn(self, job: PreludeJob) -> None:
        task = asyncio.create_task(self._run_with_provider_lock(job),
                                   name=f"job:{job.job_id}")
        self._running[job.job_id] = task
        task.add_done_callback(
            lambda _t, jid=job.job_id: self._running.pop(jid, None)
        )

    async def _run_with_provider_lock(self, job: PreludeJob) -> None:
        if job.job_type in LLM_JOB_TYPES:
            lock = self._llm_locks.setdefault(job.provider, asyncio.Lock())
            try:
                async with lock:
                    await self._run(job)
            except asyncio.CancelledError:
                # LIVE-FOUND ZOMBIE (2026-07-10): a cancel that lands while
                # the task is STILL WAITING for the provider lock dies on
                # this await — _run() has not started, so its
                # CancelledError handler (the only place the CANCELLED
                # transition was written) never exists for this task. The
                # job then stays RUNNING forever with no live task, and
                # later cancels 409 ("non-cancellable"). Route the cancel
                # here exactly like _run does. When the cancel lands
                # INSIDE _run, its handler swallows it (no re-raise), so
                # this outer handler cannot double-fire.
                await self._route_cancelled(job)
        else:
            await self._run(job)

    @staticmethod
    async def _shielded(coro) -> None:
        """Run a bookkeeping write to completion even if ANOTHER cancel
        lands while it is in flight (codex hardening note: a repeated
        task.cancel() re-injects CancelledError at the next await — the
        outcome record must still land). The write keeps running in the
        background if this await is interrupted."""
        fut = asyncio.ensure_future(coro)
        try:
            await asyncio.shield(fut)
        except asyncio.CancelledError:
            pass                      # write continues to completion

    async def _route_cancelled(self, job: PreludeJob) -> None:
        """Shared CancelledError routing: user-initiated cancel becomes
        terminal CANCELLED; anything else (shutdown drain) is rescued to
        PENDING (URGENT) for resume. Never raises."""
        if job.job_id in self._user_cancelled:
            self._user_cancelled.discard(job.job_id)
            try:
                await self._shielded(self._store.transition(
                    job.job_id, JobStatus.CANCELLED, completed_at=now_aware(),
                ))
            except Exception:
                logger.exception(
                    f"[{job.job_id}] CANCELLED transition failed")
        else:
            try:
                await self._shielded(self._store.rescue_to_pending_urgent(
                    job.job_id, reason="cancelled_during_run",
                ))
            except Exception:
                logger.exception(
                    f"[{job.job_id}] rescue failed; marking CANCELLED")
                try:
                    await self._shielded(self._store.transition(
                        job.job_id, JobStatus.CANCELLED,
                        completed_at=now_aware(),
                    ))
                except Exception:
                    logger.exception(
                        f"[{job.job_id}] fallback CANCELLED transition failed")

    async def _run(self, job: PreludeJob) -> None:
        try:
            handler = JOB_HANDLERS.get(job.job_type)
            if handler is None:
                raise RuntimeError(
                    f"no handler registered for job_type={job.job_type.value}"
                )
            result = await handler(job, self._store)
            await self._store.transition(
                job.job_id, JobStatus.COMPLETED, completed_at=now_aware(),
            )
            # Handler-requested successor (e.g. the generate-wiki completion
            # audit's backfill). Enqueued only AFTER the COMPLETED transition
            # — created any earlier it would idempotency-attach to the job
            # that is still RUNNING — and BEFORE any other post-completion
            # side effect so those can't starve it. On IdempotencyConflict
            # the successor is skipped: if the conflicting active job
            # completes it runs its own audit (holes covered); if it fails,
            # that FAILED job is itself the louder alarm and the next
            # successful generate re-audits.
            if isinstance(result, dict) and result.get("successor"):
                spec = result["successor"]
                try:
                    s = await self._store.create_job(
                        job_type=spec["job_type"],
                        repo_key=spec["repo_key"],
                        trigger=TriggerType.RETRY,
                        priority=spec["priority"],
                        provider=spec["provider"],
                        params=spec["params"],
                    )
                    logger.info(json.dumps({
                        "event": ("successor_attached_active_job"
                                  if getattr(s, "attached_existing", False)
                                  else "successor_enqueued"),
                        "parent_job_id": job.job_id,
                        "successor_job_id": s.job_id,
                    }))
                except IdempotencyConflict as e:
                    logger.info(json.dumps({
                        "event": "successor_skipped_active_job",
                        "parent_job_id": job.job_id,
                        "existing_job_id": e.existing_job_id,
                    }))
                except Exception:
                    logger.exception(
                        f"[{job.job_id}] successor enqueue failed")
            # On a successful run, the provider is healthy.
            await self._store.set_provider_available(job.provider)
        except RateLimitError as e:
            # Handler must have written resume_context first; transition()
            # will raise ValueError if it didn't, surfacing the bug.
            retry_at = e.retry_at or (
                now_aware() + timedelta(seconds=DEFAULT_RATE_LIMIT_DELAY_SECONDS)
            )
            try:
                # Pass resume_context=None on purpose: transition() will
                # preserve whatever the handler last wrote via
                # update_resume_context(). Reading job.resume_dict() here
                # would return the dequeue-time snapshot (the in-memory
                # PreludeJob is not refreshed when the handler writes via
                # the store), which would clobber the DB row with stale
                # data. transition() validates that the row is non-empty
                # and raises ValueError if the handler forgot to call
                # update_resume_context() — that's the right failure mode.
                await self._store.transition(
                    job.job_id, JobStatus.RATE_LIMITED,
                    resume_context=None,
                    retry_at=retry_at, error=str(e),
                )
            except Exception:
                logger.exception(
                    f"[{job.job_id}] failed to transition to RATE_LIMITED"
                )
                # Best-effort rescue: mark FAILED so the job doesn't stay RUNNING.
                try:
                    await self._store.transition(
                        job.job_id, JobStatus.FAILED,
                        completed_at=now_aware(),
                        error=f"rate-limit transition failed: {e}",
                    )
                except Exception:
                    logger.exception(f"[{job.job_id}] rescue transition failed")
                return
            if e.scope in ("global", "provider"):
                await self._store.set_provider_unavailable(
                    e.provider, reset_at=retry_at,
                )
            logger.info(json.dumps({
                "event": "job_rate_limited",
                "job_id": job.job_id,
                "provider": e.provider,
                "retry_at": retry_at.isoformat(),
            }))
        except RetryableError as e:
            retry_at = now_aware() + backoff_delay(job.retry_count)
            try:
                await self._store.transition(
                    job.job_id, JobStatus.PENDING,
                    retry_at=retry_at, error=str(e),
                )
            except Exception:
                logger.exception(
                    f"[{job.job_id}] failed to transition for retry; "
                    f"forcing FAILED"
                )
                try:
                    await self._store.transition(
                        job.job_id, JobStatus.FAILED,
                        completed_at=now_aware(),
                        error=f"retry transition failed: {e}",
                    )
                except Exception:
                    logger.exception(f"[{job.job_id}] rescue transition failed")
        except asyncio.CancelledError:
            # User-initiated cancel: terminal CANCELLED.
            # System-induced cancel (shutdown drain, unknown): RESCUE to
            # PENDING (URGENT) so the next dequeue (or restart) resumes it.
            # Routing shared with the lock-wait window via _route_cancelled
            # (live zombie fix, 2026-07-10).
            await self._route_cancelled(job)
            # Do not re-raise: the task is being cancelled by the caller.
        except Exception as e:
            logger.exception(f"[{job.job_id}] handler raised")
            await self._store.transition(
                job.job_id, JobStatus.FAILED,
                completed_at=now_aware(), error=str(e),
            )

    # ------------------------------------------------------------------
    # Cancel + shutdown
    # ------------------------------------------------------------------

    async def cancel(self, job_id: str) -> bool:
        """Cancel a job in any cancellable state.

        Returns True if a cancellation was issued or the job was put into
        CANCELLED in the DB. False if no such job exists or it is already
        terminal.
        """
        task = self._running.get(job_id)
        if task is not None:
            # Mark this cancellation as user-originated BEFORE cancelling so
            # _run's CancelledError handler routes it to terminal CANCELLED
            # rather than the rescue path.
            self._user_cancelled.add(job_id)
            task.cancel()
            return True

        job = await self._store.get_job(job_id)
        if job is None:
            return False
        if job.status in (JobStatus.PENDING, JobStatus.RATE_LIMITED):
            try:
                await self._store.transition(
                    job_id, JobStatus.CANCELLED, completed_at=now_aware(),
                )
                return True
            except Exception:
                logger.exception(f"[{job_id}] cancel transition failed")
                return False
        return False

    async def shutdown(self, grace_seconds: int = 300) -> bool:
        """Two-phase shutdown.

        Phase 1: stop dequeuing (set _draining).
        Phase 2: wait up to grace_seconds for in-flight tasks to finish.
                 Anything still pending after the grace window is cancelled;
                 the run-loop's CancelledError handler routes the job to
                 PENDING (URGENT) for resume.

        Returns True iff every in-flight task drained inside the grace
        window. The return value is informational only — `shutdown_clean`
        is now set unconditionally because the rescue path makes resume
        safe regardless of drain timing.
        """
        self._draining.set()
        drained = True
        if self._running:
            done, pending = await asyncio.wait(
                list(self._running.values()), timeout=grace_seconds,
            )
            drained = not pending
            for task in pending:
                # Trigger CancelledError so _run's rescue path moves the job
                # to PENDING (URGENT). Subprocess `finally` blocks fire too.
                task.cancel()
            # Brief wait to let the cancellations complete; do not block forever.
            if pending:
                await asyncio.wait(list(pending), timeout=5)

        self._shutdown_done.set()
        # Always mark clean: in-flight tasks were rescued via the run-loop
        # CancelledError → PENDING (URGENT) path. Reconcile_on_startup's
        # "always rescue" rule covers any leftover RUNNING rows from a hard
        # crash (no shutdown() at all).
        await self._store.mark_clean_shutdown()
        return drained
