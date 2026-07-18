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
from datetime import datetime, timedelta, timezone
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
    system_tz,
)


def _utc_iso(dt: datetime) -> str:
    """Canonical UTC ISO string for retry_at persistence and comparison.

    retry_at is compared LEXICOGRAPHICALLY in SQL (dequeue_next,
    get_due_retries), which is chronologically correct only when every
    stored value shares one fixed offset. Producers hand us aware datetimes
    in mixed zones (parsed provider reset times are UTC, the executor's
    fallback is system-tz) — normalize every one of them to UTC at this
    single choke point. A naive datetime (no producer today) is interpreted
    as system tz rather than guessed as UTC.
    """
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=system_tz())
    return dt.astimezone(timezone.utc).isoformat()
from api.conflict_model import (
    MAX_PENDING_GLOBAL,
    MAX_PENDING_PER_PAGE,
    MAX_PENDING_PER_REPO,
    OPEN_CONFLICT_STATUSES,
    ConflictCapExceeded,
    ConflictStatus,
    WikiConflict,
    conflict_fingerprint,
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
-- latest_jobs_by_repo (the listing's Generating badge, polled every 20-60s
-- per open tab): without this the window query full-scans `jobs`, so listing
-- latency grows with total job history (branch risk review B4).
CREATE INDEX IF NOT EXISTS idx_jobs_type_repo_created
    ON jobs (job_type, repo_key, created_at DESC);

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

-- Claude OAuth token health (token-expiry design, Claude addendum).
-- Single row; fingerprint change (rotated credential) resets first_seen_at.
CREATE TABLE IF NOT EXISTS claude_token_state (
    id             INTEGER PRIMARY KEY CHECK (id = 1),
    fingerprint    TEXT,
    first_seen_at  TEXT,
    last_state     TEXT,     -- valid | invalid | unknown
    last_detail    TEXT,
    last_probed_at TEXT
);

-- Encrypted-at-rest secrets per repo (Phase 2 / T1). `value_ct` is the
-- Fernet ciphertext (bytes); plaintext NEVER appears in this DB. `name`
-- is currently always 'token' but generic for future secrets.
CREATE TABLE IF NOT EXISTS repo_secrets (
    repo_key   TEXT NOT NULL,
    name       TEXT NOT NULL,
    value_ct   BLOB NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (repo_key, name)
);

-- Wiki<->source conflict feedback (see docs/CONFLICT_FEEDBACK_DESIGN.md).
-- Untrusted reports from skill consumers; a reconcile job re-verifies each
-- against the wiki's baseline source and self-heals. status terminal values
-- are the "processed" marker; processing_* are the reconcile lease.
CREATE TABLE IF NOT EXISTS wiki_conflicts (
    id                     INTEGER PRIMARY KEY,
    repo_key               TEXT NOT NULL,
    page_id                TEXT NOT NULL,
    fingerprint            TEXT NOT NULL,
    status                 TEXT NOT NULL DEFAULT 'pending',
    wiki_claim             TEXT NOT NULL,
    source_truth           TEXT,
    source_ref             TEXT,
    note                   TEXT,
    page_hash_at_report    TEXT,
    last_checked_page_hash TEXT,
    seen_count             INTEGER NOT NULL DEFAULT 1,
    created_at             TEXT NOT NULL,
    updated_at             TEXT NOT NULL,
    first_seen_at          TEXT NOT NULL,
    last_seen_at           TEXT NOT NULL,
    last_processed_at      TEXT,
    processing_job_id      TEXT,
    processing_started_at  TEXT,
    resolution             TEXT,
    UNIQUE (repo_key, page_id, fingerprint)
);
CREATE INDEX IF NOT EXISTS idx_wiki_conflicts_queue
    ON wiki_conflicts (repo_key, status, updated_at);
CREATE INDEX IF NOT EXISTS idx_wiki_conflicts_status
    ON wiki_conflicts (status, updated_at);

-- Intake/dedup/status history. Independent of jobs: a conflict's history
-- exists before any reconcile job runs.
CREATE TABLE IF NOT EXISTS wiki_conflict_events (
    id          INTEGER PRIMARY KEY,
    conflict_id INTEGER NOT NULL REFERENCES wiki_conflicts(id),
    ts          TEXT NOT NULL,
    kind        TEXT NOT NULL,
    payload     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_wiki_conflict_events_cid
    ON wiki_conflict_events (conflict_id, id);

-- Cross-cutting audit ledger (see docs/AUDIT_LOG_DESIGN.md). Coarse-grained:
-- significant operator/config/security actions + one summary row per background
-- job outcome. Fine-grained history stays in job_events / wiki_conflict_events.
-- NEVER stores secret values (secret actions log name + repo_key only).
CREATE TABLE IF NOT EXISTS audit_log (
    id          INTEGER PRIMARY KEY,
    ts          TEXT NOT NULL,
    actor_kind  TEXT NOT NULL,              -- 'api' | 'scheduler' | 'system'
    actor       TEXT,                       -- best-effort IP for 'api'; else NULL
    via_token   TEXT,                       -- 'conflict-token' | 'diag-token' | NULL
    action      TEXT NOT NULL,
    repo_key    TEXT,
    target      TEXT,
    outcome     TEXT NOT NULL DEFAULT 'ok', -- 'ok' | 'denied' | 'error'
    detail      TEXT NOT NULL DEFAULT '{}', -- JSON; never secrets
    job_id      TEXT                        -- no FK: ledger outlives ephemeral jobs
);
CREATE INDEX IF NOT EXISTS idx_audit_ts     ON audit_log (ts DESC);
CREATE INDEX IF NOT EXISTS idx_audit_repo   ON audit_log (repo_key, ts DESC);
CREATE INDEX IF NOT EXISTS idx_audit_action ON audit_log (action, ts DESC);

-- Tiny key/value scratch for store bookkeeping (e.g. last_pruned_at). A new
-- table (not a server_state column) so it materializes on existing DBs via the
-- CREATE TABLE IF NOT EXISTS path (column adds would need an ALTER).
CREATE TABLE IF NOT EXISTS kv_state (k TEXT PRIMARY KEY, v TEXT NOT NULL);

-- ts indexes so age-based pruning of the event tables doesn't full-scan.
CREATE INDEX IF NOT EXISTS idx_job_events_ts           ON job_events (ts);
CREATE INDEX IF NOT EXISTS idx_wiki_conflict_events_ts ON wiki_conflict_events (ts);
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

# Global singleton CONFLICT_RECONCILE schedule identity (see
# docs/CONFLICT_FEEDBACK_DESIGN.md). The sentinel repo_key cannot collide with a
# real 5-part key, so UNIQUE(job_type, repo_key) yields exactly one schedule and
# the (job_type, repo_key) idempotency check yields at most one job at a time.
SENTINEL_CONFLICT_REPO_KEY = "__global__"
DEFAULT_CONFLICT_CRON = os.environ.get("PRELUDE_CONFLICT_CRON", "30 3 * * *")
# FAQ maintenance shares the sentinel pattern; staggered from the conflict
# cron so one LLM job never starves the other for a whole night.
DEFAULT_FAQ_CRON = os.environ.get("PRELUDE_FAQ_CRON", "20 2 * * *")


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


_OPEN_VALUES: tuple[str, ...] = tuple(s.value for s in OPEN_CONFLICT_STATUSES)


def _row_to_conflict(row: sqlite3.Row) -> WikiConflict:
    return WikiConflict(
        id=row["id"],
        repo_key=row["repo_key"],
        page_id=row["page_id"],
        fingerprint=row["fingerprint"],
        status=ConflictStatus(row["status"]),
        wiki_claim=row["wiki_claim"],
        source_truth=row["source_truth"],
        source_ref=row["source_ref"],
        note=row["note"],
        page_hash_at_report=row["page_hash_at_report"],
        last_checked_page_hash=row["last_checked_page_hash"],
        seen_count=row["seen_count"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        first_seen_at=row["first_seen_at"],
        last_seen_at=row["last_seen_at"],
        last_processed_at=row["last_processed_at"],
        processing_job_id=row["processing_job_id"],
        processing_started_at=row["processing_started_at"],
        resolution=row["resolution"],
    )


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
            self._migrate(conn)
            self._normalize_legacy_retry_at(conn)

    @staticmethod
    def _normalize_legacy_retry_at(conn: sqlite3.Connection) -> None:
        """One-time, idempotent data normalization: rewrite every stored
        retry_at through _utc_iso.

        retry_at written before 2026-07-17 carries the system-tz offset
        (e.g. -07:00); new writes are canonical UTC. The two shapes are not
        lexicographically comparable, and dequeue/get_due_retries compare
        retry_at as TEXT — a legacy row could be promoted hours early.
        Already-UTC strings normalize to themselves, so re-running is free.
        Unparsable values are left untouched (fail-open).

        All rewrites land in ONE transaction (branch risk review M3): the
        connection is autocommit (isolation_level=None), so the naive loop
        would fsync per row — a large legacy DB would stretch first startup
        and churn the WAL. Batched, it is a single commit, and a crash
        mid-migration leaves all-or-nothing instead of a half-normalized
        table."""
        rows = conn.execute(
            "SELECT job_id, retry_at FROM jobs WHERE retry_at IS NOT NULL"
        ).fetchall()
        updates = []
        for r in rows:
            try:
                canon = _utc_iso(datetime.fromisoformat(r["retry_at"]))
            except (ValueError, TypeError):
                continue
            if canon != r["retry_at"]:
                updates.append((canon, r["job_id"]))
        if not updates:
            return
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.executemany(
                "UPDATE jobs SET retry_at=? WHERE job_id=?", updates)
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise

    @staticmethod
    def _migrate(conn: sqlite3.Connection) -> None:
        """Additive, idempotent column migrations. CREATE TABLE IF NOT EXISTS
        never upgrades an existing table, so pre-existing DBs get new columns
        here (token-expiry design section 2; pattern from faq_store). Never touches
        data — column adds only."""
        wanted = {
            "repo_secrets": (
                ("expires_at", "TEXT"),      # probed token expiry (plaintext, not secret)
                ("verified_at", "TEXT"),     # when the probe last confirmed/updated it
                ("probe_error", "TEXT"),     # why the last probe yielded nothing
                # Consecutive AUTH_OR_PERMISSION pull failures. Covers the
                # unprobeable providers (old GitLab, classic GitHub): expiry
                # may be unknowable, but repeated auth failures still light
                # the "token needs update" banner (design section 4 ruling).
                ("auth_fail_count", "INTEGER NOT NULL DEFAULT 0"),
            ),
        }
        for table, cols in wanted.items():
            have = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
            for col, decl in cols:
                if col not in have:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")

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
                        j = _row_to_job(existing)
                        # Transient flag (not persisted): tells callers this
                        # call ATTACHED to an already-active job rather than
                        # creating a new row.
                        j.attached_existing = True
                        return j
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
                elif effective == JobStatus.COMPLETED:
                    # A job that recovered from a RATE_LIMITED / retry episode
                    # and completed must not keep the stale episode's error
                    # string (e.g. "overloaded") — status is authoritative,
                    # but a lingering error misleads the UI and operators.
                    sets.append("error = ?")
                    values.append(None)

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
                    values.append(_utc_iso(retry_at) if retry_at else None)
                elif effective == JobStatus.PENDING:
                    # PENDING from RATE_LIMITED clears retry_at if scheduler
                    # promoted (no retry_at supplied); PENDING from RUNNING
                    # (RetryableError) sets a backoff retry_at.
                    sets.append("retry_at = ?")
                    values.append(_utc_iso(retry_at) if retry_at else None)
                    sets.append("requeue_count = ?")
                    values.append(requeue_count)
                    sets.append("retry_count = ?")
                    values.append(retry_count)
                elif effective == JobStatus.RUNNING:
                    # Clear retry_at when picked up.
                    sets.append("retry_at = ?")
                    values.append(None)
                elif effective == JobStatus.FAILED and rerouted_reason:
                    # Cap reroute (poison_pill / retry_max_exceeded): persist
                    # the bumped counters. The cap check above used the local
                    # values; without this write the FAILED row keeps its
                    # pre-reroute counts and an operator inspecting it cannot
                    # see how many strikes it actually accrued.
                    sets.append("requeue_count = ?")
                    values.append(requeue_count)
                    sets.append("retry_count = ?")
                    values.append(retry_count)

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

    async def latest_jobs_by_repo(self, job_type: JobType) -> dict:
        """Newest job of `job_type` per repo_key, in ONE query.

        Built for the processed-projects listing's Generating badge (codex
        generating-badge CR-002): a per-card list_jobs() call is a sequential
        N+1 — each dispatches to a worker thread and opens its own SQLite
        connection, so listing latency grows linearly with wiki count."""
        return await self._run(self._latest_jobs_by_repo_sync, job_type)

    def _latest_jobs_by_repo_sync(self, job_type) -> dict:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT * FROM (
                    SELECT *, ROW_NUMBER() OVER (
                        PARTITION BY repo_key ORDER BY created_at DESC
                    ) AS rn
                    FROM jobs WHERE job_type = ?
                ) WHERE rn = 1
                """,
                (job_type.value,),
            ).fetchall()
        return {r["repo_key"]: _row_to_job(r) for r in rows}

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

    async def active_repo_keys(self) -> set:
        """Distinct repo_keys with a non-terminal (active) job — unbounded,
        for the no-lost-pages hygiene sweep to skip wikis under active
        generation (avoids the repair-vs-generate write race). Single
        indexed SELECT DISTINCT; no LIMIT so no active wiki is ever missed."""
        return await self._run(self._active_repo_keys_sync)

    def _active_repo_keys_sync(self) -> set:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT DISTINCT repo_key FROM jobs "
                "WHERE status IN ('PENDING','RUNNING','RATE_LIMITED')"
            ).fetchall()
        return {r["repo_key"] for r in rows}

    async def list_events(self, job_id: str, *, limit: int = 100) -> list[JobEvent]:
        return await self._run(self._list_events_sync, job_id, limit)

    def _list_events_sync(self, job_id, limit):
        # Newest window, chronological order: a plain ASC LIMIT returns the
        # OLDEST rows, hiding exactly the recent events debugging needs once
        # a job exceeds `limit`.
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM ("
                "  SELECT * FROM job_events WHERE job_id = ? "
                "  ORDER BY id DESC LIMIT ?"
                ") ORDER BY id ASC",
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
        now = _utc_iso(now_aware())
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
        now = _utc_iso(now_aware())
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
    # Encrypted secrets (Phase 2 / T1) — see api/secret_store.py
    # ------------------------------------------------------------------

    async def put_secret_ct(
        self, repo_key: str, name: str, ciphertext: bytes,
    ) -> None:
        await self._run(self._put_secret_ct_sync, repo_key, name, ciphertext)

    # Writing a secret RESETS its probe metadata: expires_at/verified_at
    # describe the credential in the row, so a new value means "unknown
    # until re-verified". Without this, a replacement token inherits the
    # old token's expiry and can show a permanently false "expired" state
    # when the follow-up probe fails (dual-review finding, 2026-07-09).
    _PUT_SECRET_SQL = (
        "INSERT INTO repo_secrets (repo_key, name, value_ct, updated_at) "
        "VALUES (?, ?, ?, ?) "
        "ON CONFLICT(repo_key, name) DO UPDATE SET "
        "value_ct=excluded.value_ct, updated_at=excluded.updated_at, "
        "expires_at=NULL, verified_at=NULL, probe_error=NULL, "
        "auth_fail_count=0"
    )

    def _put_secret_ct_sync(
        self, repo_key: str, name: str, ciphertext: bytes,
    ) -> None:
        ts = now_aware().isoformat()
        with self._conn() as conn:
            conn.execute(self._PUT_SECRET_SQL, (repo_key, name, ciphertext, ts))

    async def put_secret_ct_many(
        self, repo_keys: list[str], name: str, ciphertext: bytes,
    ) -> None:
        """Write the SAME ciphertext under several repo_keys in ONE
        transaction (primary + apply-to-siblings set) — a mid-loop failure
        can never leave same-repo wikis split across old/new credentials."""
        await self._run(self._put_secret_ct_many_sync, repo_keys, name,
                        ciphertext)

    def _put_secret_ct_many_sync(
        self, repo_keys: list[str], name: str, ciphertext: bytes,
    ) -> None:
        ts = now_aware().isoformat()
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                for rk in repo_keys:
                    conn.execute(self._PUT_SECRET_SQL,
                                 (rk, name, ciphertext, ts))
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise

    async def get_secret_ct(
        self, repo_key: str, name: str,
    ) -> Optional[bytes]:
        return await self._run(self._get_secret_ct_sync, repo_key, name)

    def _get_secret_ct_sync(
        self, repo_key: str, name: str,
    ) -> Optional[bytes]:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT value_ct FROM repo_secrets WHERE repo_key=? AND name=?",
                (repo_key, name),
            ).fetchone()
        return bytes(row["value_ct"]) if row else None

    async def delete_secret(self, repo_key: str, name: str) -> bool:
        return await self._run(self._delete_secret_sync, repo_key, name)

    def _delete_secret_sync(self, repo_key: str, name: str) -> bool:
        with self._conn() as conn:
            cur = conn.execute(
                "DELETE FROM repo_secrets WHERE repo_key=? AND name=?",
                (repo_key, name),
            )
            return cur.rowcount > 0

    async def delete_conflicts_for_repo(self, repo_key: str) -> int:
        """Wiki delete cascade (P1): a deleted wiki's conflicts — open or
        terminal — reference pages that no longer exist. Children first
        (no FK cascade)."""
        return await self._run(self._delete_conflicts_for_repo_sync, repo_key)

    def _delete_conflicts_for_repo_sync(self, repo_key: str) -> int:
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    "DELETE FROM wiki_conflict_events WHERE conflict_id IN "
                    "(SELECT id FROM wiki_conflicts WHERE repo_key=?)",
                    (repo_key,))
                n = conn.execute(
                    "DELETE FROM wiki_conflicts WHERE repo_key=?",
                    (repo_key,)).rowcount
                conn.execute("COMMIT")
                return n
            except BaseException:
                conn.execute("ROLLBACK")
                raise

    async def set_secret_probe_meta(
        self, repo_key: str, name: str, *,
        expires_at: Optional[str], verified_at: Optional[str],
        probe_error: Optional[str],
        expected_updated_at: Optional[str] = None,
    ) -> bool:
        """Record the latest expiry-probe outcome on an EXISTING secret row.
        Never creates a row and never touches value_ct/updated_at (danger
        zone D2: metadata only). Returns False when no such secret exists.

        `expected_updated_at` is the credential VERSION guard (codex final
        gate #1): pass the row's updated_at as read when the token was
        loaded, and the write silently no-ops if the credential has been
        replaced since — a long-running job must never stamp the OLD
        token's probe outcome onto a freshly rotated one."""
        return await self._run(self._set_secret_probe_meta_sync, repo_key,
                               name, expires_at, verified_at, probe_error,
                               expected_updated_at)

    def _set_secret_probe_meta_sync(self, repo_key, name, expires_at,
                                    verified_at, probe_error,
                                    expected_updated_at=None) -> bool:
        sql = ("UPDATE repo_secrets SET expires_at=?, verified_at=?, "
               "probe_error=? WHERE repo_key=? AND name=?")
        args = [expires_at, verified_at, probe_error, repo_key, name]
        if expected_updated_at is not None:
            sql += " AND updated_at=?"
            args.append(expected_updated_at)
        with self._conn() as conn:
            cur = conn.execute(sql, args)
            return cur.rowcount > 0

    async def get_secret_meta(self, repo_key: str, name: str) -> Optional[dict]:
        """Probe metadata + updated_at for a stored secret — no ciphertext."""
        return await self._run(self._get_secret_meta_sync, repo_key, name)

    def _get_secret_meta_sync(self, repo_key: str, name: str) -> Optional[dict]:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT updated_at, expires_at, verified_at, probe_error, "
                "auth_fail_count FROM repo_secrets WHERE repo_key=? AND name=?",
                (repo_key, name),
            ).fetchone()
        return dict(row) if row else None

    async def record_secret_auth_result(
        self, repo_key: str, name: str, *, failed: bool,
        expected_updated_at: Optional[str] = None,
    ) -> int:
        """Track CONSECUTIVE auth failures on the stored credential:
        failed=True increments auth_fail_count, failed=False resets it to
        0. Metadata-only UPDATE on an existing row (like probe meta) —
        never creates rows, never touches value_ct. Returns the new count
        (0 when no row exists).

        `expected_updated_at` is the credential VERSION guard (codex final
        gate #1): when set, the update applies only if the row's
        updated_at still matches the credential the caller actually used —
        an AUTH failure earned by the OLD token must never mark a freshly
        rotated replacement as failing."""
        return await self._run(self._record_secret_auth_result_sync,
                               repo_key, name, failed, expected_updated_at)

    def _record_secret_auth_result_sync(self, repo_key, name, failed,
                                        expected_updated_at=None) -> int:
        guard = "" if expected_updated_at is None else " AND updated_at=?"
        extra = [] if expected_updated_at is None else [expected_updated_at]
        with self._conn() as conn:
            if failed:
                conn.execute(
                    "UPDATE repo_secrets SET auth_fail_count=auth_fail_count+1 "
                    "WHERE repo_key=? AND name=?" + guard,
                    [repo_key, name, *extra])
            else:
                conn.execute(
                    "UPDATE repo_secrets SET auth_fail_count=0 "
                    "WHERE repo_key=? AND name=? AND auth_fail_count != 0"
                    + guard,
                    [repo_key, name, *extra])
            row = conn.execute(
                "SELECT auth_fail_count FROM repo_secrets "
                "WHERE repo_key=? AND name=?", (repo_key, name)).fetchone()
        return int(row["auth_fail_count"]) if row else 0

    async def secret_sibling_repo_keys(self, repo_key: str, name: str) -> list[str]:
        """Other repo_keys of the SAME repo (type__owner__repo prefix) that
        hold a secret under `name` — the apply_to_siblings set. Excludes
        `repo_key` itself. Prefix match is on the exact 3-part head, so
        owner/repo values containing no '__' cannot collide (same guarantee
        make_repo_key relies on)."""
        return await self._run(self._secret_sibling_repo_keys_sync,
                               repo_key, name)

    def _secret_sibling_repo_keys_sync(self, repo_key: str, name: str) -> list[str]:
        # Derive the type__owner__repo head from the RIGHT (codex S1 review):
        # repo names may themselves contain '__', so splitting from the left
        # mis-derives the prefix (foo__bar would match foo__baz). The 5-part
        # key always ends __<scope-id>__<lang>, so rsplit(2) is exact.
        try:
            head, _scope, _lang = repo_key.rsplit("__", 2)
        except ValueError:
            return []
        if head.count("__") < 2:
            return []                    # not a 5-part key shape
        prefix = head + "__"
        # substr(), not LIKE: '_' is a single-char wildcard in LIKE, and our
        # keys are __-delimited — 'shop__%' would also match 'shop2_...'
        # (caught by the D2 danger-zone test).
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT repo_key FROM repo_secrets WHERE name=? AND "
                "substr(repo_key, 1, ?) = ? AND repo_key != ?",
                (name, len(prefix), prefix, repo_key),
            ).fetchall()

        # Head EQUALITY, not just prefix (dual-review finding): repo `foo`
        # produces prefix `t__o__foo__`, which also prefix-matches repo
        # `foo__bar` keys (`t__o__foo__bar__b-...`). Re-derive each
        # candidate's own head the same way and require an exact match.
        # (Keys with `__` inside the repo name are currently rejected at
        # the API perimeter by the 5-part parser, so this is defense in
        # depth for store-level callers.)
        def _same_repo(candidate: str) -> bool:
            try:
                cand_head, _s, _l = candidate.rsplit("__", 2)
            except ValueError:
                return False
            return cand_head == head

        return sorted(r["repo_key"] for r in rows
                      if _same_repo(r["repo_key"]))

    async def list_secret_meta(self, name: str) -> list[dict]:
        """Probe metadata for EVERY stored secret under `name`, keyed by
        repo_key — no ciphertext. Read-only; feeds the attention endpoint
        and the processed-projects token badges."""
        return await self._run(self._list_secret_meta_sync, name)

    def _list_secret_meta_sync(self, name: str) -> list[dict]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT repo_key, updated_at, expires_at, verified_at, "
                "probe_error, auth_fail_count FROM repo_secrets WHERE name=? "
                "ORDER BY repo_key",
                (name,),
            ).fetchall()
        return [dict(r) for r in rows]

    async def record_claude_token_probe(self, fingerprint: str,
                                         state: str, detail: Optional[str],
                                         probed_at: str) -> None:
        """Upsert the Claude-token health row. A fingerprint change means the
        operator rotated the credential — the age clock (first_seen_at)
        resets; otherwise first_seen_at is preserved."""
        await self._run(self._record_claude_token_probe_sync,
                        fingerprint, state, detail, probed_at)

    def _record_claude_token_probe_sync(self, fingerprint, state, detail,
                                        probed_at) -> None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT fingerprint FROM claude_token_state WHERE id=1"
            ).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO claude_token_state "
                    "(id, fingerprint, first_seen_at, last_state, last_detail,"
                    " last_probed_at) VALUES (1, ?, ?, ?, ?, ?)",
                    (fingerprint, probed_at, state, detail, probed_at))
            elif row["fingerprint"] != fingerprint:
                conn.execute(
                    "UPDATE claude_token_state SET fingerprint=?, "
                    "first_seen_at=?, last_state=?, last_detail=?, "
                    "last_probed_at=? WHERE id=1",
                    (fingerprint, probed_at, state, detail, probed_at))
            else:
                conn.execute(
                    "UPDATE claude_token_state SET last_state=?, "
                    "last_detail=?, last_probed_at=? WHERE id=1",
                    (state, detail, probed_at))

    async def get_claude_token_state(self) -> Optional[dict]:
        return await self._run(self._get_claude_token_state_sync)

    def _get_claude_token_state_sync(self) -> Optional[dict]:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT fingerprint, first_seen_at, last_state, last_detail,"
                " last_probed_at FROM claude_token_state WHERE id=1"
            ).fetchone()
        return dict(row) if row else None

    async def wake_pending_job(self, job_id: str) -> bool:
        """Danger zone D10 (token-expiry design): clear a PENDING job's
        backoff so the dispatcher picks it up now. Touches retry_at ONLY,
        and only when the job is still PENDING — retry_count, progress,
        error, and RUNNING/RATE_LIMITED jobs are never affected."""
        return await self._run(self._wake_pending_job_sync, job_id)

    def _wake_pending_job_sync(self, job_id: str) -> bool:
        with self._conn() as conn:
            cur = conn.execute(
                "UPDATE jobs SET retry_at=NULL "
                "WHERE job_id=? AND status='PENDING' AND retry_at IS NOT NULL",
                (job_id,),
            )
            return cur.rowcount > 0

    async def has_secret(self, repo_key: str, name: str) -> bool:
        return await self._run(self._has_secret_sync, repo_key, name)

    def _has_secret_sync(self, repo_key: str, name: str) -> bool:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT 1 FROM repo_secrets WHERE repo_key=? AND name=?",
                (repo_key, name),
            ).fetchone()
        return row is not None

    # ------------------------------------------------------------------
    # Wiki<->source conflicts (see docs/CONFLICT_FEEDBACK_DESIGN.md)
    # ------------------------------------------------------------------

    async def report_conflict(
        self, *, repo_key: str, page_id: str, wiki_claim: str,
        source_truth: Optional[str] = None, source_ref: Optional[str] = None,
        note: Optional[str] = None, page_hash: Optional[str] = None,
    ) -> tuple[WikiConflict, bool]:
        """Persist an (untrusted) conflict report. Atomic upsert + dedup + caps.

        Returns ``(conflict, was_new)``. A repeat of an existing
        ``(repo_key, page_id, fingerprint)`` folds into the existing row
        (``seen_count++``, ``last_seen`` refreshed) and never reopens a terminal
        row. Raises ``ConflictCapExceeded`` when a NEW row would exceed a
        pending cap (HTTP layer maps it to 429). The fingerprint is derived
        server-side from ``page_id`` + ``wiki_claim`` + ``source_ref``.
        """
        return await self._run(
            self._report_conflict_sync, repo_key, page_id, wiki_claim,
            source_truth, source_ref, note, page_hash,
        )

    def _report_conflict_sync(self, repo_key, page_id, wiki_claim,
                              source_truth, source_ref, note, page_hash):
        fp = conflict_fingerprint(page_id, wiki_claim, source_ref)
        now = now_aware().isoformat()
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT id, seen_count FROM wiki_conflicts "
                    "WHERE repo_key=? AND page_id=? AND fingerprint=?",
                    (repo_key, page_id, fp),
                ).fetchone()
                if row is not None:
                    # Dedup: bump counters on the single row only; never reopen
                    # a terminal status. Deliberately NO event row here — a
                    # repeated report must not grow wiki_conflict_events
                    # unboundedly (the row's seen_count/last_seen_at records it).
                    conn.execute(
                        "UPDATE wiki_conflicts SET seen_count=seen_count+1, "
                        "last_seen_at=?, updated_at=? WHERE id=?",
                        (now, now, row["id"]),
                    )
                    cid, was_new = row["id"], False
                else:
                    self._enforce_conflict_caps(conn, repo_key, page_id)
                    cur = conn.execute(
                        "INSERT INTO wiki_conflicts "
                        "(repo_key, page_id, fingerprint, status, wiki_claim, "
                        " source_truth, source_ref, note, page_hash_at_report, "
                        " seen_count, created_at, updated_at, first_seen_at, "
                        " last_seen_at) "
                        "VALUES (?,?,?,'pending',?,?,?,?,?,1,?,?,?,?)",
                        (repo_key, page_id, fp, wiki_claim, source_truth,
                         source_ref, note, page_hash, now, now, now, now),
                    )
                    cid, was_new = cur.lastrowid, True
                    conn.execute(
                        "INSERT INTO wiki_conflict_events "
                        "(conflict_id, ts, kind, payload) VALUES (?,?,?,?)",
                        (cid, now, "received", json.dumps({"page_id": page_id})),
                    )
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            new_row = conn.execute(
                "SELECT * FROM wiki_conflicts WHERE id=?", (cid,)).fetchone()
        return _row_to_conflict(new_row), was_new

    def _enforce_conflict_caps(self, conn, repo_key, page_id):
        """Reject a NEW conflict that would exceed a pending cap. Counts only
        OPEN statuses (pending/processing/deferred). Must run inside the
        report transaction."""
        ph = "(" + ",".join("?" * len(_OPEN_VALUES)) + ")"
        per_page = conn.execute(
            f"SELECT COUNT(*) c FROM wiki_conflicts "
            f"WHERE repo_key=? AND page_id=? AND status IN {ph}",
            (repo_key, page_id, *_OPEN_VALUES),
        ).fetchone()["c"]
        if per_page >= MAX_PENDING_PER_PAGE:
            raise ConflictCapExceeded("per_page", MAX_PENDING_PER_PAGE)
        per_repo = conn.execute(
            f"SELECT COUNT(*) c FROM wiki_conflicts "
            f"WHERE repo_key=? AND status IN {ph}",
            (repo_key, *_OPEN_VALUES),
        ).fetchone()["c"]
        if per_repo >= MAX_PENDING_PER_REPO:
            raise ConflictCapExceeded("per_repo", MAX_PENDING_PER_REPO)
        total = conn.execute(
            f"SELECT COUNT(*) c FROM wiki_conflicts WHERE status IN {ph}",
            _OPEN_VALUES,
        ).fetchone()["c"]
        if total >= MAX_PENDING_GLOBAL:
            raise ConflictCapExceeded("global", MAX_PENDING_GLOBAL)

    async def list_conflicts(
        self, repo_key: Optional[str] = None, status: Optional[str] = None,
        limit: int = 500,
    ) -> list[WikiConflict]:
        return await self._run(self._list_conflicts_sync, repo_key, status, limit)

    def _list_conflicts_sync(self, repo_key, status, limit):
        q = "SELECT * FROM wiki_conflicts"
        conds, args = [], []
        if repo_key:
            conds.append("repo_key=?"); args.append(repo_key)
        if status:
            conds.append("status=?"); args.append(status)
        if conds:
            q += " WHERE " + " AND ".join(conds)
        q += " ORDER BY updated_at DESC, id DESC LIMIT ?"
        args.append(int(limit))
        with self._conn() as conn:
            rows = conn.execute(q, args).fetchall()
        return [_row_to_conflict(r) for r in rows]

    async def conflict_summary(
        self, repo_key: Optional[str] = None,
    ) -> dict[str, int]:
        """Counts per status, optionally scoped to one repo_key."""
        return await self._run(self._conflict_summary_sync, repo_key)

    def _conflict_summary_sync(self, repo_key):
        q = "SELECT status, COUNT(*) c FROM wiki_conflicts"
        args = []
        if repo_key:
            q += " WHERE repo_key=?"; args.append(repo_key)
        q += " GROUP BY status"
        with self._conn() as conn:
            rows = conn.execute(q, args).fetchall()
        return {r["status"]: r["c"] for r in rows}

    async def get_conflict(self, conflict_id: int) -> Optional[WikiConflict]:
        return await self._run(self._get_conflict_sync, conflict_id)

    def _get_conflict_sync(self, conflict_id):
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM wiki_conflicts WHERE id=?", (conflict_id,),
            ).fetchone()
        return _row_to_conflict(row) if row else None

    async def resolve_conflict(
        self, conflict_id: int, *, status, resolution: Optional[dict] = None,
        last_checked_page_hash: Optional[str] = None,
        job_id: Optional[str] = None,
    ) -> Optional[WikiConflict]:
        """Transition a conflict to a (usually terminal) status with an audit
        event, clearing any reconcile lease. Returns the updated row, or None
        if the id no longer exists. Atomic (BEGIN IMMEDIATE)."""
        st = status.value if isinstance(status, ConflictStatus) else str(status)
        res_json = json.dumps(resolution) if resolution is not None else None
        return await self._run(
            self._resolve_conflict_sync, conflict_id, st, res_json,
            last_checked_page_hash, job_id,
        )

    def _resolve_conflict_sync(self, conflict_id, status, resolution_json,
                               last_checked, job_id):
        now = now_aware().isoformat()
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT status FROM wiki_conflicts WHERE id=?",
                    (conflict_id,),
                ).fetchone()
                if row is None:
                    conn.execute("ROLLBACK")
                    return None
                prev = row["status"]
                conn.execute(
                    "UPDATE wiki_conflicts SET status=?, resolution=?, "
                    "last_checked_page_hash=COALESCE(?, last_checked_page_hash), "
                    "last_processed_at=?, processing_job_id=NULL, "
                    "processing_started_at=NULL, updated_at=? WHERE id=?",
                    (status, resolution_json, last_checked, now, now, conflict_id),
                )
                conn.execute(
                    "INSERT INTO wiki_conflict_events "
                    "(conflict_id, ts, kind, payload) VALUES (?,?,?,?)",
                    (conflict_id, now, "status_change",
                     json.dumps({"from": prev, "to": status, "job_id": job_id})),
                )
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            new_row = conn.execute(
                "SELECT * FROM wiki_conflicts WHERE id=?", (conflict_id,),
            ).fetchone()
        return _row_to_conflict(new_row)

    async def claim_conflict(
        self, conflict_id: int, *, job_id: str, stale_after_s: int = 1800,
    ) -> bool:
        """Atomically lease a conflict for processing (pending -> processing),
        or re-claim one whose lease is stale. Returns True if claimed. Prevents
        a second worker (or a bug) from double-processing the same conflict."""
        return await self._run(
            self._claim_conflict_sync, conflict_id, job_id, stale_after_s)

    def _claim_conflict_sync(self, conflict_id, job_id, stale_after_s):
        now = now_aware()
        now_iso = now.isoformat()
        stale_cutoff = (now - timedelta(seconds=stale_after_s)).isoformat()
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                cur = conn.execute(
                    "UPDATE wiki_conflicts SET status='processing', "
                    "processing_job_id=?, processing_started_at=?, updated_at=? "
                    "WHERE id=? AND (status='pending' OR (status='processing' "
                    "AND (processing_started_at IS NULL OR "
                    "processing_started_at < ?)))",
                    (job_id, now_iso, now_iso, conflict_id, stale_cutoff),
                )
                claimed = (cur.rowcount or 0) > 0
                if claimed:
                    conn.execute(
                        "INSERT INTO wiki_conflict_events "
                        "(conflict_id, ts, kind, payload) VALUES (?,?,?,?)",
                        (conflict_id, now_iso, "leased",
                         json.dumps({"job_id": job_id})),
                    )
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        return claimed

    async def release_conflict_lease(
        self, conflict_id: int, *, to_status="pending",
    ) -> None:
        """Release a 'processing' lease back to pending (or deferred). No-op if
        the conflict is no longer in 'processing'."""
        st = to_status.value if isinstance(to_status, ConflictStatus) else to_status
        return await self._run(self._release_conflict_lease_sync, conflict_id, st)

    def _release_conflict_lease_sync(self, conflict_id, to_status):
        now = now_aware().isoformat()
        with self._conn() as conn:
            conn.execute(
                "UPDATE wiki_conflicts SET status=?, processing_job_id=NULL, "
                "processing_started_at=NULL, updated_at=? "
                "WHERE id=? AND status='processing'",
                (to_status, now, conflict_id),
            )

    async def recover_stale_leases(self, *, stale_after_s: int = 1800) -> int:
        """Reset 'processing' rows whose lease is older than stale_after_s back
        to pending (crash/restart recovery). Returns the count reset."""
        return await self._run(self._recover_stale_leases_sync, stale_after_s)

    def _recover_stale_leases_sync(self, stale_after_s):
        now = now_aware()
        cutoff = (now - timedelta(seconds=stale_after_s)).isoformat()
        with self._conn() as conn:
            cur = conn.execute(
                "UPDATE wiki_conflicts SET status='pending', "
                "processing_job_id=NULL, processing_started_at=NULL, updated_at=? "
                "WHERE status='processing' AND (processing_started_at IS NULL "
                "OR processing_started_at < ?)",
                (now.isoformat(), cutoff),
            )
        return cur.rowcount or 0

    async def scrub_legacy_tokens(self) -> dict:
        """One-shot cleanup of any pre-Phase-2 plaintext tokens lingering in
        `jobs.params` or `job_schedules.params`. Strips the `token` key from
        the JSON (preserves all other params). Dev-only project: legacy
        tokens are NOT migrated into the encrypted store — the user re-enters
        them via the masked field, which then writes to `repo_secrets`.
        Idempotent: safe to call on every startup. Returns counts."""
        return await self._run(self._scrub_legacy_tokens_sync)

    def _scrub_legacy_tokens_sync(self) -> dict:
        keys_to_strip = ("token", "access_token", "password", "secret")
        jobs_n = 0
        sched_n = 0
        with self._conn() as conn:
            for jid, raw in conn.execute(
                "SELECT job_id, params FROM jobs WHERE params LIKE '%token%'"
            ).fetchall():
                try:
                    p = json.loads(raw or "{}")
                except Exception:
                    continue
                if any(k in p for k in keys_to_strip):
                    for k in keys_to_strip:
                        p.pop(k, None)
                    conn.execute(
                        "UPDATE jobs SET params=? WHERE job_id=?",
                        (json.dumps(p), jid),
                    )
                    jobs_n += 1
            for sid, raw in conn.execute(
                "SELECT id, params FROM job_schedules WHERE params LIKE '%token%'"
            ).fetchall():
                try:
                    p = json.loads(raw or "{}")
                except Exception:
                    continue
                if any(k in p for k in keys_to_strip):
                    for k in keys_to_strip:
                        p.pop(k, None)
                    conn.execute(
                        "UPDATE job_schedules SET params=? WHERE id=?",
                        (json.dumps(p), sid),
                    )
                    sched_n += 1
        return {"jobs_scrubbed": jobs_n, "schedules_scrubbed": sched_n}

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

    async def ensure_schedule_exists(
        self, *, job_type: JobType, repo_key: str, cron: str,
        params: Optional[dict] = None, enabled: bool = True,
    ) -> JobSchedule:
        """Seed a schedule ONLY if (job_type, repo_key) does not already exist.

        Unlike `upsert_schedule`, this never overwrites an existing row's
        enabled/cron/params — so a startup seed cannot re-enable a toggle an
        operator turned off. Idempotent via the UNIQUE(job_type, repo_key).
        """
        return await self._run(
            self._ensure_schedule_exists_sync,
            job_type, repo_key, cron, params or {}, enabled,
        )

    def _ensure_schedule_exists_sync(self, job_type, repo_key, cron, params, enabled):
        with self._conn() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO job_schedules "
                "(job_type, repo_key, cron, enabled, params) VALUES (?,?,?,?,?)",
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

    # ------------------------------------------------------------------
    # Audit log (see docs/AUDIT_LOG_DESIGN.md)
    # ------------------------------------------------------------------

    async def record_audit(
        self, *, action: str, actor_kind: str = "system",
        actor: Optional[str] = None, via_token: Optional[str] = None,
        repo_key: Optional[str] = None, target: Optional[str] = None,
        outcome: str = "ok", detail: Optional[dict] = None,
        job_id: Optional[str] = None,
    ) -> None:
        await self._run(
            self._record_audit_sync, action, actor_kind, actor, via_token,
            repo_key, target, outcome, detail, job_id,
        )

    def _record_audit_sync(self, action, actor_kind, actor, via_token,
                           repo_key, target, outcome, detail, job_id):
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO audit_log (ts, actor_kind, actor, via_token, "
                "action, repo_key, target, outcome, detail, job_id) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (now_aware().isoformat(), actor_kind, actor, via_token, action,
                 repo_key, target, outcome,
                 json.dumps(detail or {}, sort_keys=True), job_id),
            )

    async def list_audit(
        self, *, repo_key: Optional[str] = None, action: Optional[str] = None,
        since: Optional[str] = None, before_id: Optional[int] = None,
        limit: int = 200,
    ) -> list[dict]:
        return await self._run(
            self._list_audit_sync, repo_key, action, since, before_id, limit,
        )

    def _list_audit_sync(self, repo_key, action, since, before_id, limit):
        where, params = [], []
        if repo_key:
            where.append("repo_key = ?"); params.append(repo_key)
        if action:
            where.append("action = ?"); params.append(action)
        if since:
            where.append("ts >= ?"); params.append(since)
        if before_id:
            where.append("id < ?"); params.append(before_id)
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        params.append(max(1, min(int(limit), 1000)))
        with self._conn() as conn:
            rows = conn.execute(
                f"SELECT * FROM audit_log{clause} ORDER BY id DESC LIMIT ?",
                params,
            ).fetchall()
        out = []
        for r in rows:
            try:
                detail = json.loads(r["detail"]) if r["detail"] else {}
            except (ValueError, TypeError):
                detail = {}
            out.append({
                "id": r["id"], "ts": r["ts"], "actor_kind": r["actor_kind"],
                "actor": r["actor"], "via_token": r["via_token"],
                "action": r["action"], "repo_key": r["repo_key"],
                "target": r["target"], "outcome": r["outcome"],
                "detail": detail, "job_id": r["job_id"],
            })
        return out

    # ------------------------------------------------------------------
    # kv_state bookkeeping
    # ------------------------------------------------------------------

    async def get_kv(self, key: str) -> Optional[str]:
        return await self._run(self._get_kv_sync, key)

    def _get_kv_sync(self, key):
        with self._conn() as conn:
            row = conn.execute(
                "SELECT v FROM kv_state WHERE k=?", (key,)).fetchone()
        return row["v"] if row else None

    async def set_kv(self, key: str, value: str) -> None:
        await self._run(self._set_kv_sync, key, value)

    def _set_kv_sync(self, key, value):
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO kv_state (k, v) VALUES (?, ?) "
                "ON CONFLICT(k) DO UPDATE SET v = excluded.v",
                (key, value),
            )

    # ------------------------------------------------------------------
    # Retention / prune (bounded growth — keeps jobs.db from overflowing)
    # ------------------------------------------------------------------

    async def prune_old_rows(self) -> dict:
        """Age + row-cap prune across audit_log + the event tables + old
        terminal jobs. FK-safe and never touches live jobs' history.
        Returns a per-table deleted-count dict. Reads env knobs (defaults in
        docs/AUDIT_LOG_DESIGN.md §3.4)."""
        return await self._run(self._prune_old_rows_sync)

    def _prune_old_rows_sync(self) -> dict:
        audit_days = _env_int("PRELUDE_AUDIT_RETENTION_DAYS", 180)
        audit_max = _env_int("PRELUDE_AUDIT_MAX_ROWS", 100_000)
        event_days = _env_int("PRELUDE_EVENT_RETENTION_DAYS", 180)
        event_max = _env_int("PRELUDE_EVENT_MAX_ROWS", 200_000)
        job_days = _env_int("PRELUDE_JOB_RETENTION_DAYS", 180)
        now = now_aware()
        audit_cut = (now - timedelta(days=audit_days)).isoformat()
        event_cut = (now - timedelta(days=event_days)).isoformat()
        job_cut = (now - timedelta(days=job_days)).isoformat()
        term = tuple(s.value for s in TERMINAL_STATUSES)
        term_ph = ",".join("?" * len(term))
        counts: dict[str, int] = {}
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                # audit_log: age, then hard row-cap.
                n = conn.execute("DELETE FROM audit_log WHERE ts < ?",
                                 (audit_cut,)).rowcount
                n += conn.execute(
                    "DELETE FROM audit_log WHERE id NOT IN "
                    "(SELECT id FROM audit_log ORDER BY id DESC LIMIT ?)",
                    (audit_max,)).rowcount
                counts["audit_log"] = n

                # wiki_conflict_events: age, then cap.
                n = conn.execute("DELETE FROM wiki_conflict_events WHERE ts < ?",
                                 (event_cut,)).rowcount
                n += conn.execute(
                    "DELETE FROM wiki_conflict_events WHERE id NOT IN "
                    "(SELECT id FROM wiki_conflict_events ORDER BY id DESC LIMIT ?)",
                    (event_max,)).rowcount
                counts["wiki_conflict_events"] = n

                # job_events: prune ONLY for terminal jobs (keep full history
                # for live jobs operators are debugging). Age + cap, both
                # filtered to terminal-job events.
                n = conn.execute(
                    f"DELETE FROM job_events WHERE ts < ? AND job_id IN "
                    f"(SELECT job_id FROM jobs WHERE status IN ({term_ph}))",
                    (event_cut, *term)).rowcount
                n += conn.execute(
                    f"DELETE FROM job_events WHERE job_id IN "
                    f"(SELECT job_id FROM jobs WHERE status IN ({term_ph})) "
                    f"AND id NOT IN (SELECT id FROM job_events ORDER BY id DESC LIMIT ?)",
                    (*term, event_max)).rowcount
                counts["job_events"] = n

                # jobs: only old TERMINAL jobs; delete their events first
                # (FK: job_events.job_id REFERENCES jobs(job_id), no cascade).
                old_jobs = [r["job_id"] for r in conn.execute(
                    f"SELECT job_id FROM jobs WHERE status IN ({term_ph}) "
                    f"AND completed_at IS NOT NULL AND completed_at < ?",
                    (*term, job_cut)).fetchall()]
                jn = 0
                for jid in old_jobs:
                    conn.execute("DELETE FROM job_events WHERE job_id = ?", (jid,))
                    jn += conn.execute("DELETE FROM jobs WHERE job_id = ?",
                                       (jid,)).rowcount
                counts["jobs"] = jn

                # wiki_conflicts PARENT rows (P1 growth audit: the one
                # unbounded table). Terminal conflicts only — pending/
                # processing/deferred are live state and are kept forever.
                # Children (wiki_conflict_events) go first: no FK cascade.
                conflict_days = _env_int(
                    "PRELUDE_CONFLICT_RETENTION_DAYS", 180)
                conflict_max = _env_int(
                    "PRELUDE_CONFLICT_MAX_ROWS", 20_000)
                conflict_cut = (
                    now - timedelta(days=conflict_days)).isoformat()
                from api.conflict_model import TERMINAL_CONFLICT_STATUSES
                cterm = tuple(s.value for s in TERMINAL_CONFLICT_STATUSES)
                cterm_ph = ",".join("?" * len(cterm))
                dead = [r["id"] for r in conn.execute(
                    f"SELECT id FROM wiki_conflicts WHERE status IN "
                    f"({cterm_ph}) AND updated_at < ?",
                    (*cterm, conflict_cut)).fetchall()]
                dead += [r["id"] for r in conn.execute(
                    f"SELECT id FROM wiki_conflicts WHERE status IN "
                    f"({cterm_ph}) AND id NOT IN "
                    f"(SELECT id FROM wiki_conflicts ORDER BY id DESC LIMIT ?)",
                    (*cterm, conflict_max)).fetchall()]
                cn = 0
                for cid in set(dead):
                    conn.execute(
                        "DELETE FROM wiki_conflict_events WHERE conflict_id = ?",
                        (cid,))
                    cn += conn.execute(
                        "DELETE FROM wiki_conflicts WHERE id = ?",
                        (cid,)).rowcount
                counts["wiki_conflicts"] = cn
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        return counts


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
