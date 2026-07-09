"""JobScheduler — periodic tasks: re-queue rate-limited jobs, fire cron schedules.

A simple asyncio loop. No external scheduler library (croniter is a parser,
not a runner — we drive it).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import datetime, timedelta
from typing import Optional

from croniter import croniter

from api.job_model import (
    JobSchedule,
    JobStatus,
    PoisonPillError,
    Priority,
    TriggerType,
    now_aware,
    system_tz,
)
from api.job_store import JobStore


logger = logging.getLogger(__name__)


def _enrich_scheduled_params(repo_key: str, params: dict) -> dict:
    """Fill in fields that the schedule row doesn't store but the job handler needs.

    Recovers `local_path` (handler param; = init.repo_path), `branch`, AND
    `subfolder` from the wiki's generation.yaml, for both local repos and
    cloned github/gitlab repos.

    Branch+scope-aware: the storage dir is resolved from the FULL repo_key via
    get_storage_dir_by_key — including the 5-part `b-<hex>` segment (which folds
    in the subfolder for a scoped wiki) — so a scheduled STALE_UPDATE for branch
    a release branch / subfolder-scoped wiki reads THAT wiki's generation.yaml. The previous
    version re-derived a 4-part key (dropping the branch_id) and read the
    wrong/absent legacy dir, so `local_path`/`branch` came back None and the
    handler failed its "requires local_path" precondition before the pull.

    P6: `init.subfolder` must be recovered the same way as branch/local_path,
    but VALIDATED against the key (mirroring the P4/conflict cross-check) so
    corrupt metadata can't mis-scope the run. A scheduled (cron-fired) scoped
    STALE_UPDATE carries NO params (the schedule row stores only
    job_type/repo_key/cron), so without recovery the handler would run with
    subfolder="" and read/write the WHOLE-REPO wiki — corrupting it (same class
    as the old branchless-scheduler-enrich bug). We only set `subfolder` when
    `scope_id(recovered_branch, recovered_subfolder) == the key's b-<hex>
    segment`. If the key is provably scoped (segment != branch_id(branch)) but
    the recovered subfolder doesn't validate, we DELIBERATELY leave subfolder
    unset — the handler's scope_root/existence guard then fails loudly rather
    than silently corrupting the whole-repo wiki. Whole-repo: `init.subfolder`
    absent/'' → params stays subfolder-less → byte-identical.
    """
    from api.job_model import (
        _try_split_5part, branch_id as _bid, scope_id as _sid,
    )
    have_path = bool(params.get("local_path"))
    have_branch = bool(params.get("branch"))
    # subfolder recovery is needed when the key is missing it OR carries an
    # empty value while the key itself is scoped (an empty existing value must
    # not suppress recovery for a scoped key). A whole-repo key with the field
    # already present (even '') is left untouched (no re-read).
    _split = _try_split_5part(repo_key)
    _key_seg = _split[3] if _split else None
    _params_sub = params.get("subfolder")
    have_subfolder = ("subfolder" in params) and bool(_params_sub)
    if have_path and have_branch and have_subfolder:
        return params
    try:
        import yaml as _yaml
        import api.wiki_storage as _ws
        _gp = os.path.join(_ws.get_storage_dir_by_key(repo_key), "generation.yaml")
        if not os.path.isfile(_gp):
            return params
        with open(_gp, encoding="utf-8") as _f:
            _gen = _yaml.safe_load(_f) or {}
    except Exception:
        return params
    _init = _gen.get("init") or {}
    _git = _gen.get("git") or {}
    out = dict(params)
    if not have_path:
        _repo_path = _init.get("repo_path")
        if _repo_path:
            out["local_path"] = _repo_path
    if not have_branch:
        _branch = _init.get("branch") or _git.get("branch")
        if _branch:
            out["branch"] = _branch
    if not have_subfolder:
        _branch_for_check = out.get("branch")
        _subfolder = _init.get("subfolder")
        # Decide whether the key is provably scoped (its segment differs from
        # the bare branch_id). Only validate/set when we have a branch + a 5-part
        # segment to cross-check against.
        if _branch_for_check and _key_seg is not None:
            try:
                _scoped_key = _key_seg != _bid(_branch_for_check)
            except Exception:
                _scoped_key = True  # branch_id failed → be conservative
            if _scoped_key:
                # Provably scoped key: set subfolder ONLY if it reproduces the
                # exact identity segment; otherwise leave it UNSET so the
                # handler's scope guard fails loudly (never fall to whole-repo).
                if _subfolder:
                    try:
                        if _sid(_branch_for_check, _subfolder) == _key_seg:
                            out["subfolder"] = _subfolder
                    except Exception:
                        pass
            # Whole-repo key (segment == branch_id): leave subfolder-less even if
            # generation.yaml carries a stray value — keeps the no-op contract.
    return out


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


CRON_MAX_CATCHUP_MINUTES = _env_int("PRELUDE_CRON_MAX_CATCHUP_MINUTES", 60)
SCHEDULER_TICK_SECONDS   = _env_int("PRELUDE_SCHEDULER_TICK_SECONDS", 30)


class JobScheduler:
    def __init__(
        self,
        store: JobStore,
        *,
        tz=None,
        max_catchup: Optional[timedelta] = None,
        tick_seconds: Optional[int] = None,
    ):
        self._store = store
        self._tz = tz or system_tz()
        self._max_catchup = max_catchup or timedelta(
            minutes=CRON_MAX_CATCHUP_MINUTES
        )
        self._tick = tick_seconds or SCHEDULER_TICK_SECONDS
        self._stop = asyncio.Event()

    async def run(self) -> None:
        while not self._stop.is_set():
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self._tick)
                # If wait() returned, _stop was set → exit.
                return
            except asyncio.TimeoutError:
                pass

            # Independent try/except per pass: a transient bug in one
            # responsibility must not pause the other across the tick.
            # See QA_HANDOFF.md "Should _promote_rate_limited and
            # _fire_cron_schedules be independent passes within a tick?".
            try:
                await self._promote_rate_limited()
            except Exception:
                logger.exception("_promote_rate_limited error")
            try:
                await self._fire_cron_schedules()
            except Exception:
                logger.exception("_fire_cron_schedules error")
            try:
                await self._prune_old_rows()
            except Exception:
                logger.exception("_prune_old_rows error")

    def stop(self) -> None:
        self._stop.set()

    # ------------------------------------------------------------------
    # Retention (keep jobs.db bounded — see docs/AUDIT_LOG_DESIGN.md §3.4)
    # ------------------------------------------------------------------

    async def _prune_old_rows(self) -> None:
        """Daily-gated prune across audit_log + the event tables + old terminal
        jobs. Gated by kv_state.last_pruned_at so it runs ~once/day, not every
        tick."""
        last = await self._store.get_kv("last_pruned_at")
        now = now_aware()
        if last:
            try:
                if (now - datetime.fromisoformat(last)) < timedelta(hours=23):
                    return
            except ValueError:
                pass  # malformed bookkeeping value → prune now, then rewrite it
        counts = await self._store.prune_old_rows()
        await self._store.set_kv("last_pruned_at", now.isoformat())
        if any(counts.values()):
            logger.info(json.dumps({"event": "prune_old_rows", **counts}))

    # ------------------------------------------------------------------
    # Rate-limit promotion
    # ------------------------------------------------------------------

    async def _promote_rate_limited(self) -> None:
        """Move RATE_LIMITED jobs whose retry_at has passed into PENDING(URGENT).

        Note: PENDING jobs with future retry_at (RetryableError backoff) do
        NOT need promotion — they self-unlock when dequeue_next sees retry_at
        is no longer in the future.
        """
        for job in await self._store.get_due_retries():
            if job.status != JobStatus.RATE_LIMITED:
                # PENDING-with-retry_at is dequeue's problem, not ours.
                continue
            try:
                await self._store.transition(
                    job.job_id, JobStatus.PENDING,
                    priority=Priority.URGENT,
                )
            except PoisonPillError:
                # transition() already routed to FAILED.
                logger.warning(json.dumps({
                    "event": "job_poison_pill",
                    "job_id": job.job_id,
                }))
                continue
            else:
                # Provider may now be available again. We mark it available
                # here so the executor can dequeue. If the resumed run
                # rate-limits again, the executor will re-mark unavailable.
                await self._store.set_provider_available(job.provider)
                logger.info(json.dumps({
                    "event": "job_resumed_from_rate_limit",
                    "job_id": job.job_id,
                    "provider": job.provider,
                }))

    # ------------------------------------------------------------------
    # Cron schedules
    # ------------------------------------------------------------------

    async def _fire_cron_schedules(self) -> None:
        # Branch-as-identity safety net: refuse to fire any 4-part legacy
        # STALE_UPDATE schedule at fire-time. (The old startup repo-key
        # migration that disabled these was removed; this fire-time guard
        # is now the sole guard.) Firing a branchless STALE_UPDATE would
        # bypass the drift invariant. New writes go through the 5-part path
        # (PUT /api/schedules rejects 4-part at the perimeter).
        from api.job_model import _try_split_5part
        now = now_aware().astimezone(self._tz)
        for sched in await self._store.get_enabled_schedules():
            if (
                sched.job_type.value == "STALE_UPDATE"
                and _try_split_5part(sched.repo_key) is None
            ):
                logger.error(json.dumps({
                    "event": "schedule_refused_branchless",
                    "schedule_id": sched.id,
                    "repo_key": sched.repo_key,
                    "job_type": sched.job_type.value,
                }))
                continue
            await self._maybe_fire(sched, now=now)

    async def _maybe_fire(self, sched: JobSchedule, *, now: datetime) -> None:
        last = (
            datetime.fromisoformat(sched.last_fired)
            if sched.last_fired
            else (now - timedelta(days=365))
        )
        # Localize last to scheduler tz if it's naive (defensive — we always
        # write aware ISOs, but be safe with old DB rows).
        if last.tzinfo is None:
            last = last.replace(tzinfo=self._tz)

        try:
            it = croniter(sched.cron, last)
            next_fire: datetime = it.get_next(datetime)
        except Exception as exc:
            logger.error(json.dumps({
                "event": "schedule_invalid_cron",
                "schedule_id": sched.id,
                "cron": sched.cron,
                "error": str(exc),
            }))
            return

        if next_fire.tzinfo is None:
            next_fire = next_fire.replace(tzinfo=self._tz)

        if next_fire > now:
            return

        # Stale missed fire: skip and advance last_fired to now.
        if (now - next_fire) > self._max_catchup:
            await self._store.mark_schedule_fired(sched.id, fired_at=now)
            logger.info(json.dumps({
                "event": "schedule_skipped_stale",
                "schedule_id": sched.id,
                "next_fire": next_fire.isoformat(),
                "skew_s": (now - next_fire).total_seconds(),
            }))
            return

        # Idempotency: if there's already an active job for this (type, repo),
        # skip and advance last_fired so we don't keep retrying.
        active = await self._store.get_active_jobs(sched.job_type, sched.repo_key)
        if active:
            await self._store.mark_schedule_fired(sched.id, fired_at=now)
            logger.info(json.dumps({
                "event": "schedule_skipped_active_exists",
                "schedule_id": sched.id,
                "active_job_id": active[0].job_id,
            }))
            return

        # Resolve a provider for the SCHEDULED trigger. Convention: if the
        # schedule's params carry "provider" use it, otherwise fall back to
        # the env-default. Tests can override via params.
        params = json.loads(sched.params or "{}")
        provider = params.get("provider", os.environ.get(
            "PRELUDE_DEFAULT_PROVIDER", "claude-code-subscription"
        ))

        # Enrich params with fields derivable from repo_key + wiki storage
        # (e.g. local_path for local repos) that the schedule row doesn't carry.
        # The global CONFLICT_RECONCILE job is repo-less (sentinel repo_key), so
        # skip enrichment — it derives each wiki's context per-conflict.
        if sched.job_type.value not in ("CONFLICT_RECONCILE",
                                        "FAQ_MAINTENANCE"):
            params = _enrich_scheduled_params(sched.repo_key, params)

        try:
            job = await self._store.create_job(
                job_type=sched.job_type,
                repo_key=sched.repo_key,
                trigger=TriggerType.SCHEDULED,
                priority=Priority.NORMAL,
                provider=provider,
                params=params,
            )
        except Exception:
            logger.exception(f"schedule {sched.id} create_job failed")
            return

        await self._store.mark_schedule_fired(sched.id, fired_at=now)
        logger.info(json.dumps({
            "event": "schedule_fired",
            "schedule_id": sched.id,
            "job_id": job.job_id,
            "job_type": sched.job_type.value,
            "repo_key": sched.repo_key,
        }))
