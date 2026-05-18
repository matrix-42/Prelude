"""SQLite-backed job store. Sole owner of jobs.db.

All public methods are async. The underlying SQL is sync sqlite3, wrapped in
asyncio.to_thread() so the event loop never blocks. See docs/SCHEDULER.md.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterator, Optional

from api.job_model import (
    ACTIVE_STATUSES,
    IdempotencyConflict,
    InvalidTransitionError,
    JobEvent,
    JobProgress,
    JobSchedule,
    JobStatus,
    JobType,
    PoisonPillError,
    PreludeJob,
    Priority,
    QuotaState,
    TERMINAL_STATUSES,
    TriggerType,
    VALID_TRANSITIONS,
    now_aware,
    params_hash,
)


logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Schema + pragmas
# ---------------------------------------------------------------------------

PRAGMAS = (
    "PRAGMA journal_mode = WAL",
    "PRAGMA synchronous  = NORMAL",
    "PRAGMA busy_timeout = 5000",
    "PRAGMA foreign_keys = ON",
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    job_id          TEXT PRIMARY KEY,
    job_type        TEXT NOT NULL,
    repo_key        TEXT NOT NULL,
    params_hash     TEXT NOT NULL,
    trigger         TEXT NOT NULL,
    priority        INTEGER NOT NULL DEFAULT 2,
    status          TEXT NOT NULL DEFAULT 'PENDING',
    provider        TEXT NOT NULL,
    params          TEXT NOT NULL DEFAULT '{}',
    resume_context  TEXT,
    progress        TEXT NOT NULL DEFAULT '{}',
    retry_count     INTEGER NOT NULL DEFAULT 0,
    requeue_count   INTEGER NOT NULL DEFAULT 0,
    error           TEXT,
    created_at      TEXT NOT NULL,
    started_at      TEXT,
    completed_at    TEXT,
    retry_at        TEXT
);

CREATE INDEX IF NOT EXISTS idx_jobs_dequeue ON jobs (status, priority, created_at);
CREATE INDEX IF NOT EXISTS idx_jobs_repo    ON jobs (repo_key, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_jobs_retry   ON jobs (retry_at)
    WHERE status IN ('RATE_LIMITED','PENDING') AND retry_at IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_jobs_active  ON jobs (job_type, repo_key, params_hash)
    WHERE status IN ('PENDING','RUNNING','RATE_LIMITED');

CREATE TABLE IF NOT EXISTS job_events (
    id      INTEGER PRIMARY KEY,
    job_id  TEXT NOT NULL REFERENCES jobs(job_id),
    ts      TEXT NOT NULL,
    kind    TEXT NOT NULL,
    payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_job_events_job ON job_events (job_id, id);

CREATE TABLE IF NOT EXISTS job_schedules (
    id          INTEGER PRIMARY KEY,
    job_type    TEXT NOT NULL,
    repo_key    TEXT NOT NULL,
    cron        TEXT NOT NULL,
    enabled     BOOLEAN NOT NULL DEFAULT 1,
    params      TEXT NOT NULL DEFAULT '{}',
    last_fired  TEXT,
    UNIQUE (job_type, repo_key)
);

CREATE TABLE IF NOT EXISTS quota_state (
    provider  TEXT PRIMARY KEY,
    available BOOLEAN NOT NULL DEFAULT 1,
    reset_at  TEXT
);

CREATE TABLE IF NOT EXISTS server_state (
    id              INTEGER PRIMARY KEY CHECK (id = 1),
    shutdown_clean  BOOLEAN NOT NULL DEFAULT 0,
    last_started_at TEXT,
    last_stopped_at TEXT
);
INSERT OR IGNORE INTO server_state (id, shutdown_clean) VALUES (1, 0);
"""


def _connect(db_path: str) -> sqlite3.Connection:
    """Open a connection with the canonical pragmas applied."""
    conn = sqlite3.connect(db_path, timeout=10, isolation_level=None)
    conn.row_factory = sqlite3.Row
    for pragma in PRAGMAS:
        conn.execute(pragma)
    return conn


# ---------------------------------------------------------------------------
# Config (env-driven, with sane defaults)
# ---------------------------------------------------------------------------

def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


POISON_PILL_CAP = _env_int("PRELUDE_POISON_PILL_CAP", 10)
RETRY_MAX       = _env_int("PRELUDE_RETRY_MAX", 3)


# ---------------------------------------------------------------------------
# Row → PreludeJob
# ---------------------------------------------------------------------------

def _row_to_job(row: sqlite3.Row) -> PreludeJob:
    return PreludeJob(
        job_id=row["job_id"],
        job_type=JobType(row["job_type"]),
        repo_key=row["repo_key"],
        params_hash=row["params_hash"],
        trigger=TriggerType(row["trigger"]),
        priority=Priority(row["priority"]),
        status=JobStatus(row["status"]),
        provider=row["provider"],
        params=row["params"] or "{}",
        resume_context=row["resume_context"],
        progress=row["progress"] or "{}",
        retry_count=row["retry_count"] or 0,
        requeue_count=row["requeue_count"] or 0,
        error=row["error"],
        created_at=row["created_at"],
        started_at=row["started_at"],
        completed_at=row["completed_at"],
        retry_at=row["retry_at"],
    )


def _row_to_schedule(row: sqlite3.Row) -> JobSchedule:
    return JobSchedule(
        id=row["id"],
        job_type=JobType(row["job_type"]),
        repo_key=row["repo_key"],
        cron=row["cron"],
        enabled=bool(row["enabled"]),
        params=row["params"] or "{}",
        last_fired=row["last_fired"],
    )


def _row_to_event(row: sqlite3.Row) -> JobEvent:
    return JobEvent(id=row["id"], job_id=row["job_id"],
                    ts=row["ts"], kind=row["kind"], payload=row["payload"])


# ---------------------------------------------------------------------------
# JobStore
# ---------------------------------------------------------------------------

class JobStore:
    """Thin async wrapper over the sqlite3 control-plane.

    All methods schedule the underlying sync work on a thread so the asyncio
    event loop is never blocked on I/O.
    """

    def __init__(self, db_path: Optional[str] = None):
        self._db_path = db_path or os.environ.get(
            "PRELUDE_DB_PATH", os.path.expanduser("~/.prelude/jobs.db")
        )
        Path(self._db_path).parent.mkdir(parents=True, exist_ok=True)
        # Initialize schema synchronously on construction.
        with _connect(self._db_path) as conn:
            conn.executescript(SCHEMA)

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        conn = _connect(self._db_path)
        try:
            yield conn
        finally:
            conn.close()

    async def _run(self, fn, *args, **kwargs):
        return await asyncio.to_thread(fn, *args, **kwargs)

    # ------------------------------------------------------------------
    # Job lifecycle
    # ------------------------------------------------------------------

    async def create_job(
        self,
        *,
        job_type: JobType,
        repo_key: str,
        trigger: TriggerType,
        priority: Priority,
        provider: str,
        params: dict,
    ) -> PreludeJob:
        return await self._run(
            self._create_job_sync,
            job_type, repo_key, trigger, priority, provider, params,
        )

    def _create_job_sync(
        self,
        job_type: JobType,
        repo_key: str,
        trigger: TriggerType,
        priority: Priority,
        provider: str,
        params: dict,
    ) -> PreludeJob:
        phash = params_hash(job_type, params)
        params_json = json.dumps(params, sort_keys=True)
        now = now_aware().isoformat()

        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                # Idempotency check.
                existing = conn.execute(
                    """
                    SELECT * FROM jobs
                    WHERE job_type=? AND repo_key=?
                      AND status IN ('PENDING','RUNNING','RATE_LIMITED')
                    LIMIT 1
                    """,
                    (job_type.value, repo_key),
                ).fetchone()
                if existing is not None:
                    if existing["params_hash"] == phash:
                        conn.execute("COMMIT")
                        return _row_to_job(existing)
                    conn.execute("ROLLBACK")
                    raise IdempotencyConflict(
                        existing_job_id=existing["job_id"],
                        existing_params=json.loads(existing["params"] or "{}"),
                    )

                job_id = str(uuid.uuid4())
                conn.execute(
                    """
                    INSERT INTO jobs (
                        job_id, job_type, repo_key, params_hash,
                        trigger, priority, status, provider,
                        params, progress, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 'PENDING', ?, ?, '{}', ?)
                    """,
                    (
                        job_id, job_type.value, repo_key, phash,
                        trigger.value, int(priority), provider,
                        params_json, now,
                    ),
                )
                conn.execute("COMMIT")
            except IdempotencyConflict:
                raise
            except Exception:
                conn.execute("ROLLBACK")
                raise

            return self._get_job_sync(conn, job_id)  # type: ignore[arg-type]

    async def transition(
        self,
        job_id: str,
        new_status: JobStatus,
        *,
        resume_context: Optional[dict] = None,
        retry_at: Optional[datetime] = None,
        error: Optional[str] = None,
        started_at: Optional[datetime] = None,
        completed_at: Optional[datetime] = None,
        priority: Optional[Priority] = None,
    ) -> PreludeJob:
        return await self._run(
            self._transition_sync,
            job_id, new_status, resume_context, retry_at, error,
            started_at, completed_at, priority,
        )

    def _transition_sync(
        self,
        job_id: str,
        new_status: JobStatus,
        resume_context: Optional[dict],
        retry_at: Optional[datetime],
        error: Optional[str],
        started_at: Optional[datetime],
        completed_at: Optional[datetime],
        priority: Optional[Priority],
    ) -> PreludeJob:
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT * FROM jobs WHERE job_id=?", (job_id,)
                ).fetchone()
                if row is None:
                    raise InvalidTransitionError(f"unknown job_id {job_id}")

                src = JobStatus(row["status"])
                effective = new_status

                # State-machine check.
                if (src, effective) not in VALID_TRANSITIONS:
                    raise InvalidTransitionError(
                        f"illegal transition {src.value} -> {effective.value}"
                    )

                # Resume-context contract for RATE_LIMITED:
                # the kwarg may be passed at transition time, OR the row
                # may already carry a non-null resume_context (handlers
                # routinely write progressive checkpoints via
                # update_resume_context throughout a run). Either is
                # acceptable; only an entirely missing resume_context is
                # an error.
                if effective == JobStatus.RATE_LIMITED:
                    if resume_context is None and not row["resume_context"]:
                        raise ValueError(
                            "transition to RATE_LIMITED requires resume_context "
                            "(handlers must checkpoint before raising RateLimitError)"
                        )

                # Caps: reroute to FAILED on poison-pill / retry-max.
                requeue_count = row["requeue_count"] or 0
                retry_count   = row["retry_count"] or 0
                rerouted_reason: Optional[str] = None

                if src == JobStatus.RATE_LIMITED and effective == JobStatus.PENDING:
                    requeue_count += 1
                    if requeue_count > POISON_PILL_CAP:
                        effective = JobStatus.FAILED
                        rerouted_reason = "poison_pill"

                if src == JobStatus.RUNNING and effective == JobStatus.PENDING:
                    # RetryableError path.
                    retry_count += 1
                    if retry_count > RETRY_MAX:
                        effective = JobStatus.FAILED
                        rerouted_reason = "retry_max_exceeded"
                    elif retry_at is None:
                        # Caller must supply retry_at on transient retry,
                        # otherwise the dequeue would hot-loop immediately.
                        raise ValueError(
                            "RUNNING -> PENDING (transient retry) requires retry_at"
                        )

                # Build dynamic SET clause.
                sets: list[str] = ["status = ?"]
                values: list[Any] = [effective.value]

                if priority is not None:
                    sets.append("priority = ?")
                    values.append(int(priority))

                if effective == JobStatus.FAILED and rerouted_reason:
                    sets.append("error = ?")
                    values.append(error or rerouted_reason)
                elif error is not None:
                    sets.append("error = ?")
                    values.append(error)

                if started_at is not None:
                    sets.append("started_at = ?")
                    values.append(started_at.isoformat())

                if completed_at is not None or effective in TERMINAL_STATUSES:
                    sets.append("completed_at = ?")
                    values.append((completed_at or now_aware()).isoformat())

                if effective == JobStatus.RATE_LIMITED:
                    # Only overwrite resume_context if the caller passed one;
                    # otherwise preserve whatever update_resume_context wrote.
                    if resume_context is not None:
                        sets.append("resume_context = ?")
                        values.append(json.dumps(resume_context))
                    sets.append("retry_at = ?")
                    values.append(retry_at.isoformat() if retry_at else None)
                elif effective == JobStatus.PENDING:
                    # PENDING from RATE_LIMITED clears retry_at if scheduler
                    # promoted (no retry_at supplied); PENDING from RUNNING
                    # (RetryableError) sets a backoff retry_at.
                    sets.append("retry_at = ?")
                    values.append(retry_at.isoformat() if retry_at else None)
                    sets.append("requeue_count = ?")
                    values.append(requeue_count)
                    sets.append("retry_count = ?")
                    values.append(retry_count)
                elif effective == JobStatus.RUNNING:
                    # Clear retry_at when picked up.
                    sets.append("retry_at = ?")
                    values.append(None)

                values.append(job_id)
                conn.execute(
                    f"UPDATE jobs SET {', '.join(sets)} WHERE job_id = ?",
                    values,
                )

                # Event log.
                payload = {
                    "from": src.value,
                    "to": effective.value,
                    "reason": rerouted_reason or error,
                }
                conn.execute(
                    "INSERT INTO job_events (job_id, ts, kind, payload) "
                    "VALUES (?, ?, 'transition', ?)",
                    (job_id, now_aware().isoformat(), json.dumps(payload)),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise

            # Structured log for operators.
            logger.info(
                json.dumps({
                    "event": "job_transition",
                    "job_id": job_id,
                    "from": src.value,
                    "to": effective.value,
                    "reason": rerouted_reason or error,
                })
            )

            # If the caller asked for RATE_LIMITED → PENDING but it got
            # rerouted to FAILED, surface PoisonPillError so the scheduler
            # knows to skip the "re-queued" log line.
            if (src == JobStatus.RATE_LIMITED
                    and new_status == JobStatus.PENDING
                    and effective == JobStatus.FAILED):
                raise PoisonPillError(f"job {job_id} exceeded poison-pill cap")

            return self._get_job_sync(conn, job_id)

    async def update_progress(self, job_id: str, progress: JobProgress) -> None:
        await self._run(self._update_progress_sync, job_id, progress)

    def _update_progress_sync(self, job_id: str, progress: JobProgress) -> None:
        raw = progress.to_json()
        ts = now_aware().isoformat()
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                # Poison-pill reset: a job that demonstrably moves forward
                # (a new page completed, or a new pipeline phase reached) is
                # healthy, not a crash-loop — clear its accumulated requeue
                # strikes so external interruptions (nightly rate-limit reset,
                # operator restarts) over a long job never falsely FAIL it.
                # Compared against the *stored* snapshot, so a post-restart
                # transient 0 (< stored) is a no-op, and a job stuck on the
                # same page (== stored, not >) never resets and is still
                # caught at POISON_PILL_CAP.
                row = conn.execute(
                    "SELECT progress, requeue_count FROM jobs WHERE job_id = ?",
                    (job_id,),
                ).fetchone()
                clear_requeue = False
                if row is not None and (row["requeue_count"] or 0) > 0:
                    prev_pages, prev_steps = 0, 0
                    if row["progress"]:
                        try:
                            prev = JobProgress.from_json(row["progress"])
                            prev_pages = prev.pages_completed or 0
                            prev_steps = prev.steps_done or 0
                        except Exception:
                            pass
                    if ((progress.pages_completed or 0) > prev_pages
                            or (progress.steps_done or 0) > prev_steps):
                        clear_requeue = True

                if clear_requeue:
                    conn.execute(
                        "UPDATE jobs SET progress = ?, requeue_count = 0 "
                        "WHERE job_id = ?",
                        (raw, job_id),
                    )
                else:
                    conn.execute(
                        "UPDATE jobs SET progress = ? WHERE job_id = ?",
                        (raw, job_id),
                    )
                conn.execute(
                    "INSERT INTO job_events (job_id, ts, kind, payload) "
                    "VALUES (?, ?, 'progress', ?)",
                    (job_id, ts, raw),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise

    async def update_resume_context(self, job_id: str,
                                    resume_context: dict) -> None:
        await self._run(self._update_resume_context_sync, job_id, resume_context)

    def _update_resume_context_sync(self, job_id: str,
                                    resume_context: dict) -> None:
        with self._conn() as conn:
            conn.execute("UPDATE jobs SET resume_context = ? WHERE job_id = ?",
                         (json.dumps(resume_context), job_id))

    # ------------------------------------------------------------------
    # Queries
    # ------------------------------------------------------------------

    async def get_job(self, job_id: str) -> Optional[PreludeJob]:
        return await self._run(self._get_job_top, job_id)

    def _get_job_top(self, job_id: str) -> Optional[PreludeJob]:
        with self._conn() as conn:
            return self._get_job_sync(conn, job_id)

    def _get_job_sync(self, conn: sqlite3.Connection,
                      job_id: str) -> Optional[PreludeJob]:
        row = conn.execute(
            "SELECT * FROM jobs WHERE job_id = ?", (job_id,)
        ).fetchone()
        return _row_to_job(row) if row else None

    async def list_jobs(
        self,
        *,
        repo_key: Optional[str] = None,
        job_type: Optional[JobType] = None,
        status: Optional[JobStatus] = None,
        limit: int = 100,
    ) -> list[PreludeJob]:
        return await self._run(self._list_jobs_sync,
                               repo_key, job_type, status, limit)

    def _list_jobs_sync(self, repo_key, job_type, status, limit):
        clauses, values = [], []
        if repo_key:
            clauses.append("repo_key = ?"); values.append(repo_key)
        if job_type:
            clauses.append("job_type = ?"); values.append(job_type.value)
        if status:
            clauses.append("status = ?"); values.append(status.value)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._conn() as conn:
            rows = conn.execute(
                f"SELECT * FROM jobs {where} ORDER BY created_at DESC LIMIT ?",
                (*values, limit),
            ).fetchall()
        return [_row_to_job(r) for r in rows]

    async def list_events(self, job_id: str, *, limit: int = 100) -> list[JobEvent]:
        return await self._run(self._list_events_sync, job_id, limit)

    def _list_events_sync(self, job_id, limit):
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM job_events WHERE job_id = ? "
                "ORDER BY id ASC LIMIT ?",
                (job_id, limit),
            ).fetchall()
        return [_row_to_event(r) for r in rows]

    async def dequeue_next(
        self, available_providers: set[str]
    ) -> Optional[PreludeJob]:
        return await self._run(self._dequeue_next_sync, available_providers)

    def _dequeue_next_sync(self, available_providers: set[str]
                           ) -> Optional[PreludeJob]:
        if not available_providers:
            return None
        now = now_aware().isoformat()
        placeholders = ",".join("?" * len(available_providers))
        provs = list(available_providers)
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    f"""
                    SELECT * FROM jobs
                    WHERE status = 'PENDING'
                      AND provider IN ({placeholders})
                      AND (retry_at IS NULL OR retry_at <= ?)
                    ORDER BY priority ASC, created_at ASC
                    LIMIT 1
                    """,
                    (*provs, now),
                ).fetchone()
                if row is None:
                    conn.execute("COMMIT")
                    return None
                conn.execute(
                    """
                    UPDATE jobs SET status='RUNNING',
                                    started_at=?,
                                    retry_at=NULL
                    WHERE job_id=?
                    """,
                    (now, row["job_id"]),
                )
                conn.execute(
                    "INSERT INTO job_events (job_id, ts, kind, payload) "
                    "VALUES (?, ?, 'transition', ?)",
                    (row["job_id"], now,
                     json.dumps({"from": "PENDING", "to": "RUNNING"})),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            return self._get_job_top(row["job_id"])

    async def rollback_dequeue(self, job_id: str) -> bool:
        """Reverse a dequeue without going through the state machine.

        Used by JobExecutor when shutdown is requested between
        `dequeue_next` returning a job and the task being spawned. Resets
        RUNNING → PENDING, clears started_at and retry_at, and writes a
        'rollback' event. Does NOT increment retry_count or requeue_count
        — the job didn't fail, it just lost its slot to a shutdown race.
        """
        return await self._run(self._rollback_dequeue_sync, job_id)

    def _rollback_dequeue_sync(self, job_id: str) -> bool:
        ts = now_aware().isoformat()
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT status FROM jobs WHERE job_id=?", (job_id,)
                ).fetchone()
                if row is None or row["status"] != JobStatus.RUNNING.value:
                    conn.execute("COMMIT")
                    return False
                conn.execute(
                    "UPDATE jobs SET status='PENDING', started_at=NULL, "
                    "retry_at=NULL WHERE job_id=?",
                    (job_id,),
                )
                conn.execute(
                    "INSERT INTO job_events (job_id, ts, kind, payload) "
                    "VALUES (?, ?, 'rollback', ?)",
                    (job_id, ts, json.dumps({
                        "from": "RUNNING", "to": "PENDING",
                        "reason": "drain_race",
                    })),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            return True

    async def rescue_to_pending_urgent(self, job_id: str,
                                       reason: str = "rescue") -> bool:
        """Move a RUNNING job back to PENDING (URGENT) for resume, without
        going through the state-machine retry-count / retry_at gates.

        Used by the executor when a CancelledError fires that wasn't
        initiated by an explicit user cancel (shutdown drain, API fault,
        unknown). Bumps requeue_count for poison-pill safety; if the job
        has been rescued too many times, transitions to FAILED instead.

        Distinct from `transition(RUNNING -> PENDING)` which is the
        RetryableError path: that one bumps retry_count, requires
        retry_at, and is meant for transient-error backoff.
        """
        return await self._run(
            self._rescue_to_pending_urgent_sync, job_id, reason,
        )

    def _rescue_to_pending_urgent_sync(self, job_id: str, reason: str) -> bool:
        ts = now_aware().isoformat()
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT status, requeue_count FROM jobs WHERE job_id=?",
                    (job_id,),
                ).fetchone()
                if row is None or row["status"] != JobStatus.RUNNING.value:
                    conn.execute("COMMIT")
                    return False

                new_requeue = (row["requeue_count"] or 0) + 1
                if new_requeue > POISON_PILL_CAP:
                    conn.execute(
                        """
                        UPDATE jobs
                           SET status='FAILED',
                               error='poison_pill_after_resume',
                               requeue_count=?,
                               completed_at=?
                         WHERE job_id=?
                        """,
                        (new_requeue, ts, job_id),
                    )
                    payload = json.dumps({
                        "from": "RUNNING", "to": "FAILED",
                        "reason": "poison_pill",
                        "requeue_count": new_requeue,
                    })
                else:
                    conn.execute(
                        """
                        UPDATE jobs
                           SET status='PENDING',
                               priority=?,
                               trigger='RETRY',
                               requeue_count=?,
                               retry_at=NULL,
                               error=NULL
                         WHERE job_id=?
                        """,
                        (int(Priority.URGENT), new_requeue, job_id),
                    )
                    payload = json.dumps({
                        "from": "RUNNING", "to": "PENDING",
                        "reason": reason,
                        "requeue_count": new_requeue,
                    })

                conn.execute(
                    "INSERT INTO job_events (job_id, ts, kind, payload) "
                    "VALUES (?, ?, 'transition', ?)",
                    (job_id, ts, payload),
                )
                conn.execute("COMMIT")
                return True
            except Exception:
                conn.execute("ROLLBACK")
                raise

    async def get_active_jobs(self, job_type: JobType,
                              repo_key: str) -> list[PreludeJob]:
        return await self._run(self._get_active_jobs_sync, job_type, repo_key)

    def _get_active_jobs_sync(self, job_type, repo_key):
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT * FROM jobs
                WHERE job_type=? AND repo_key=?
                  AND status IN ('PENDING','RUNNING','RATE_LIMITED')
                ORDER BY created_at DESC
                """,
                (job_type.value, repo_key),
            ).fetchall()
        return [_row_to_job(r) for r in rows]

    async def get_due_retries(self) -> list[PreludeJob]:
        return await self._run(self._get_due_retries_sync)

    def _get_due_retries_sync(self):
        now = now_aware().isoformat()
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT * FROM jobs
                WHERE retry_at IS NOT NULL AND retry_at <= ?
                  AND status IN ('RATE_LIMITED','PENDING')
                ORDER BY priority ASC, created_at ASC
                """,
                (now,),
            ).fetchall()
        return [_row_to_job(r) for r in rows]

    # ------------------------------------------------------------------
    # Reconciliation
    # ------------------------------------------------------------------

    async def reconcile_on_startup(self) -> None:
        await self._run(self._reconcile_on_startup_sync)

    def _reconcile_on_startup_sync(self) -> None:
        """Rescue every RUNNING row from the previous server lifetime.

        Any RUNNING row at startup means the previous server died
        before that job reached a terminal state — graceful shutdown
        path missed it, or the process was killed (-9, OOM, panic),
        or the API faulted between dequeue and transition. We don't
        try to distinguish: every RUNNING row is rescued back to
        PENDING (URGENT) so the executor will pick it up. The
        handler's disk-authoritative resume skips already-completed
        work, so re-running is cheap and safe.

        The shutdown_clean flag is recorded for observability (the
        transition event's `reason` field tells you which path
        produced the rescue) but does NOT gate behavior anymore.

        Poison-pill: requeue_count is incremented on each rescue.
        Once it exceeds POISON_PILL_CAP, we stop and mark FAILED to
        avoid an infinite resume loop on a job that crashes the
        backend on every dequeue.
        """
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                state = conn.execute(
                    "SELECT shutdown_clean FROM server_state WHERE id=1"
                ).fetchone()
                clean = bool(state["shutdown_clean"]) if state else False
                ts = now_aware().isoformat()
                running = conn.execute(
                    "SELECT job_id, requeue_count FROM jobs WHERE status='RUNNING'"
                ).fetchall()

                rescued = 0
                poisoned = 0
                for r in running:
                    new_requeue = (r["requeue_count"] or 0) + 1
                    reason = "graceful_resume" if clean else "crash_recovery_resume"

                    if new_requeue > POISON_PILL_CAP:
                        conn.execute(
                            """
                            UPDATE jobs
                               SET status='FAILED',
                                   error='poison_pill_after_resume',
                                   requeue_count=?,
                                   completed_at=?
                             WHERE job_id=?
                            """,
                            (new_requeue, ts, r["job_id"]),
                        )
                        payload = json.dumps({
                            "from": "RUNNING", "to": "FAILED",
                            "reason": "poison_pill",
                            "requeue_count": new_requeue,
                        })
                        poisoned += 1
                    else:
                        conn.execute(
                            """
                            UPDATE jobs
                               SET status='PENDING',
                                   priority=?,
                                   trigger='RETRY',
                                   requeue_count=?,
                                   retry_at=NULL,
                                   error=NULL
                             WHERE job_id=?
                            """,
                            (int(Priority.URGENT), new_requeue, r["job_id"]),
                        )
                        payload = json.dumps({
                            "from": "RUNNING", "to": "PENDING",
                            "reason": reason,
                            "requeue_count": new_requeue,
                        })
                        rescued += 1
                    conn.execute(
                        "INSERT INTO job_events (job_id, ts, kind, payload) "
                        "VALUES (?, ?, 'transition', ?)",
                        (r["job_id"], ts, payload),
                    )

                # Reset for the now-running session.
                conn.execute(
                    "UPDATE server_state SET shutdown_clean=0, last_started_at=? "
                    "WHERE id=1",
                    (ts,),
                )
                # Clear stale provider quota blocks. Rate-limit state from a
                # previous server lifetime (possibly a different token/account)
                # must not carry over and silently starve the new session's jobs.
                quota_cleared = conn.execute(
                    "DELETE FROM quota_state"
                ).rowcount

                # Promote every RATE_LIMITED job to PENDING(URGENT) now that
                # quota_state is wiped. The old retry_at timer belongs to the
                # previous session's rate-limit; a fresh start (possibly with a
                # new token) has no reason to keep honoring it.
                rate_limited_rows = conn.execute(
                    "SELECT job_id FROM jobs WHERE status='RATE_LIMITED'"
                ).fetchall()
                rate_limited_resumed = 0
                for row in rate_limited_rows:
                    conn.execute(
                        """
                        UPDATE jobs
                           SET status='PENDING',
                               priority=?,
                               trigger='RETRY',
                               retry_at=NULL,
                               error=NULL
                         WHERE job_id=?
                        """,
                        (int(Priority.URGENT), row["job_id"]),
                    )
                    conn.execute(
                        "INSERT INTO job_events (job_id, ts, kind, payload) "
                        "VALUES (?, ?, 'transition', ?)",
                        (row["job_id"], ts, json.dumps({
                            "from": "RATE_LIMITED", "to": "PENDING",
                            "reason": "startup_quota_cleared",
                        })),
                    )
                    rate_limited_resumed += 1

                conn.execute("COMMIT")
                logger.info(json.dumps({
                    "event": "reconcile_on_startup",
                    "graceful_prior_shutdown": clean,
                    "running_jobs_rescued": rescued,
                    "poison_pill_failed": poisoned,
                    "quota_state_cleared": quota_cleared,
                    "rate_limited_resumed": rate_limited_resumed,
                }))
            except Exception:
                conn.execute("ROLLBACK")
                raise

    async def mark_clean_shutdown(self) -> None:
        await self._run(self._mark_clean_shutdown_sync)

    def _mark_clean_shutdown_sync(self) -> None:
        ts = now_aware().isoformat()
        with self._conn() as conn:
            conn.execute(
                "UPDATE server_state SET shutdown_clean=1, last_stopped_at=? "
                "WHERE id=1",
                (ts,),
            )

    # ------------------------------------------------------------------
    # Schedules
    # ------------------------------------------------------------------

    async def upsert_schedule(self, *, job_type: JobType, repo_key: str,
                              cron: str, params: Optional[dict] = None,
                              enabled: bool = True) -> JobSchedule:
        return await self._run(
            self._upsert_schedule_sync,
            job_type, repo_key, cron, params or {}, enabled,
        )

    def _upsert_schedule_sync(self, job_type, repo_key, cron, params, enabled):
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO job_schedules (job_type, repo_key, cron, enabled, params)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(job_type, repo_key) DO UPDATE SET
                  cron    = excluded.cron,
                  enabled = excluded.enabled,
                  params  = excluded.params
                """,
                (job_type.value, repo_key, cron, 1 if enabled else 0,
                 json.dumps(params)),
            )
            row = conn.execute(
                "SELECT * FROM job_schedules WHERE job_type=? AND repo_key=?",
                (job_type.value, repo_key),
            ).fetchone()
            return _row_to_schedule(row)

    async def list_schedules(self) -> list[JobSchedule]:
        return await self._run(self._list_schedules_sync)

    def _list_schedules_sync(self):
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM job_schedules ORDER BY id"
            ).fetchall()
        return [_row_to_schedule(r) for r in rows]

    async def get_enabled_schedules(self) -> list[JobSchedule]:
        return await self._run(self._get_enabled_schedules_sync)

    def _get_enabled_schedules_sync(self):
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM job_schedules WHERE enabled=1 ORDER BY id"
            ).fetchall()
        return [_row_to_schedule(r) for r in rows]

    async def update_schedule(
        self, schedule_id: int, *,
        cron: Optional[str] = None,
        enabled: Optional[bool] = None,
    ) -> None:
        await self._run(self._update_schedule_sync, schedule_id, cron, enabled)

    def _update_schedule_sync(self, schedule_id, cron, enabled):
        sets, values = [], []
        if cron is not None:
            sets.append("cron = ?"); values.append(cron)
        if enabled is not None:
            sets.append("enabled = ?"); values.append(1 if enabled else 0)
        if not sets:
            return
        values.append(schedule_id)
        with self._conn() as conn:
            conn.execute(
                f"UPDATE job_schedules SET {', '.join(sets)} WHERE id = ?",
                values,
            )

    async def delete_schedule(self, schedule_id: int) -> bool:
        """Remove a schedule by id. Returns True if a row was deleted,
        False if no schedule with that id existed.

        Does NOT cancel any in-flight or queued jobs already created by
        the schedule — those run to completion. The caller is responsible
        for cancelling separately if desired.
        """
        return await self._run(self._delete_schedule_sync, schedule_id)

    def _delete_schedule_sync(self, schedule_id: int) -> bool:
        with self._conn() as conn:
            cur = conn.execute(
                "DELETE FROM job_schedules WHERE id = ?", (schedule_id,),
            )
            return (cur.rowcount or 0) > 0

    async def mark_schedule_fired(self, schedule_id: int,
                                  fired_at: datetime) -> None:
        await self._run(self._mark_schedule_fired_sync, schedule_id, fired_at)

    def _mark_schedule_fired_sync(self, schedule_id, fired_at):
        with self._conn() as conn:
            conn.execute(
                "UPDATE job_schedules SET last_fired = ? WHERE id = ?",
                (fired_at.isoformat(), schedule_id),
            )

    # ------------------------------------------------------------------
    # Quota (per-provider)
    # ------------------------------------------------------------------

    async def get_available_providers(self) -> set[str]:
        return await self._run(self._get_available_providers_sync)

    def _get_available_providers_sync(self) -> set[str]:
        # By design every provider is *available* unless explicitly marked
        # unavailable. Callers pass the candidate provider for a job; we
        # subtract the unavailable set.
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT provider FROM quota_state WHERE available=0"
            ).fetchall()
        return {r["provider"] for r in rows}  # set of *unavailable* providers

    async def filter_providers(self, candidate_providers: set[str]) -> set[str]:
        """Return only the providers that are currently available."""
        unavailable = await self.get_available_providers()
        return candidate_providers - unavailable

    async def set_provider_unavailable(
        self, provider: str, reset_at: datetime
    ) -> None:
        await self._run(self._set_provider_unavailable_sync, provider, reset_at)

    def _set_provider_unavailable_sync(self, provider, reset_at):
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO quota_state (provider, available, reset_at)
                VALUES (?, 0, ?)
                ON CONFLICT(provider) DO UPDATE SET
                  available = 0,
                  reset_at  = excluded.reset_at
                """,
                (provider, reset_at.isoformat()),
            )

    async def set_provider_available(self, provider: str) -> None:
        await self._run(self._set_provider_available_sync, provider)

    def _set_provider_available_sync(self, provider):
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO quota_state (provider, available, reset_at)
                VALUES (?, 1, NULL)
                ON CONFLICT(provider) DO UPDATE SET
                  available = 1,
                  reset_at  = NULL
                """,
                (provider,),
            )

    async def get_quota(self, provider: str) -> QuotaState:
        return await self._run(self._get_quota_sync, provider)

    def _get_quota_sync(self, provider):
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM quota_state WHERE provider=?", (provider,)
            ).fetchone()
        if row is None:
            return QuotaState(provider=provider, available=True, reset_at=None)
        return QuotaState(provider=row["provider"],
                          available=bool(row["available"]),
                          reset_at=row["reset_at"])

    async def list_unavailable_quotas(self) -> list[QuotaState]:
        """Return only providers currently marked unavailable.

        The UI quota banner shows when *any* provider is unhealthy, so
        listing healthy ones is wasted bytes. The wire format is
        deliberately minimal: `[{provider, reset_at}]`.
        """
        return await self._run(self._list_unavailable_quotas_sync)

    def _list_unavailable_quotas_sync(self) -> list[QuotaState]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM quota_state WHERE available = 0 "
                "ORDER BY provider"
            ).fetchall()
        return [
            QuotaState(provider=r["provider"],
                       available=False,
                       reset_at=r["reset_at"])
            for r in rows
        ]


def staggered_cron_for_key(
    repo_key: str,
    *,
    window_start_hour: int = 1,
    window_minutes: int = 240,
) -> str:
    """Return a stable daily cron for `repo_key` spread across a time window.

    Hashes the key to a deterministic minute offset within a window of
    `window_minutes` starting at `window_start_hour` (default 1am–5am).
    Produces consistent, spread-out times with no coordination logic.

    Examples for 10 repos: 1:07, 1:31, 1:58, 2:24, 2:49, 3:15, 3:42, 4:08, 4:34, 4:58
    """
    import hashlib
    h = int(hashlib.md5(repo_key.encode()).hexdigest(), 16)
    offset = h % window_minutes
    total_minute = window_start_hour * 60 + offset
    hour = total_minute // 60
    minute = total_minute % 60
    return f"{minute} {hour} * * *"
