"""AnalyticsStore — sole owner of `analytics.db` (usage/operational telemetry).

Deliberately SEPARATE from jobs.db (job_store.py): analytics is high-volume,
append-only, and has its own retention; its write volume and pruning must never
affect scheduler correctness. Mirrors JobStore's concurrency pattern: sync
sqlite wrapped in asyncio.to_thread, WAL, one connection per operation.

Design (docs/STATISTICS_SPEC.md):
- `analytics_events` is the append-only system of record. Client-generated
  `event_id` (uuid) makes intake idempotent: a retry of the same event is
  accepted-as-duplicate, a REUSE of an event_id with different payload is
  rejected (payload_hash comparison).
- `analytics_interactions` is a REBUILDABLE projection of the interaction
  lifecycle (start → events → finish), never a second source of truth.
  `rebuild_interactions()` reconstructs it from events for repair/tests.
- Events for an unknown interaction create an `active` placeholder projection
  (offline/out-of-order tolerated); a late `start` fills the missing fields.
- `expires_at` is assigned at intake (received_at + retention); answer-bearing
  finish events get the shorter answer retention for the WHOLE event, because
  append-only storage cannot do field-level erasure.
- client_type is an INERT placeholder (DEFAULT 'human'): no query in this
  module filters or branches on it (user decision: assume all usage is human).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Optional

import logging

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Connection / schema
# ---------------------------------------------------------------------------

PRAGMAS = (
    "PRAGMA journal_mode = WAL",
    "PRAGMA synchronous  = NORMAL",
    "PRAGMA busy_timeout = 5000",
    "PRAGMA foreign_keys = ON",
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS analytics_events (
    id                 INTEGER PRIMARY KEY,
    event_id           TEXT NOT NULL UNIQUE,
    payload_hash       TEXT NOT NULL,
    event_type         TEXT NOT NULL,
    event_version      INTEGER NOT NULL DEFAULT 1,
    domain             TEXT NOT NULL,             -- skill | prelude
    occurred_at        TEXT NOT NULL,
    received_at        TEXT NOT NULL,
    observed_by        TEXT NOT NULL,             -- client_reported | server_observed
    client_type        TEXT NOT NULL DEFAULT 'human',  -- inert placeholder
    source             TEXT NOT NULL,             -- skill | api | scheduler | worker | system

    repo_key           TEXT,
    repo_type          TEXT,
    repo_owner         TEXT,
    repo_name          TEXT,
    branch             TEXT,
    subfolder          TEXT NOT NULL DEFAULT '',
    language           TEXT,

    installation_id    TEXT,
    machine_id         TEXT,
    actor_id           TEXT,
    git_name           TEXT,
    git_email          TEXT,
    hostname           TEXT,
    os_user            TEXT,

    session_id         TEXT,
    session_provenance TEXT,                      -- platform | client | best_effort_local
    interaction_id     TEXT,

    job_id             TEXT,
    conflict_id        INTEGER,
    page_id            TEXT,
    commit_sha         TEXT,

    outcome            TEXT,
    duration_ms        INTEGER,
    count_value        INTEGER,
    bytes_value        INTEGER,

    skill_version      TEXT,
    client_name        TEXT,
    client_version     TEXT,
    model_name         TEXT,

    detail             TEXT NOT NULL DEFAULT '{}',
    expires_at         TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ae_time
    ON analytics_events(occurred_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_ae_type_time
    ON analytics_events(event_type, occurred_at DESC);
CREATE INDEX IF NOT EXISTS idx_ae_repo_time
    ON analytics_events(repo_key, occurred_at DESC);
CREATE INDEX IF NOT EXISTS idx_ae_interaction
    ON analytics_events(interaction_id, occurred_at, id);
CREATE INDEX IF NOT EXISTS idx_ae_session
    ON analytics_events(session_id, occurred_at DESC);
CREATE INDEX IF NOT EXISTS idx_ae_installation
    ON analytics_events(installation_id, occurred_at DESC);
CREATE INDEX IF NOT EXISTS idx_ae_actor
    ON analytics_events(actor_id, occurred_at DESC);
CREATE INDEX IF NOT EXISTS idx_ae_expires
    ON analytics_events(expires_at);
CREATE INDEX IF NOT EXISTS idx_ae_job
    ON analytics_events(job_id, occurred_at, id) WHERE job_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_ae_conflict
    ON analytics_events(conflict_id, occurred_at, id) WHERE conflict_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS analytics_interactions (
    interaction_id      TEXT PRIMARY KEY,
    start_event_id      TEXT UNIQUE,
    finish_event_id     TEXT UNIQUE,
    started_at          TEXT NOT NULL,
    finished_at         TEXT,
    last_event_at       TEXT NOT NULL,
    status              TEXT NOT NULL,
    -- active | completed | partial | failed | no_relevant_context
    -- | conflict_found | incomplete
    repo_key            TEXT,
    installation_id     TEXT,
    actor_id            TEXT,
    machine_id          TEXT,
    session_id          TEXT,
    session_provenance  TEXT,
    client_type         TEXT NOT NULL DEFAULT 'human',
    question            TEXT,
    question_kind       TEXT,
    parent_interaction_id TEXT,
    final_answer        TEXT,
    sync_outcome        TEXT,
    pages_used_count    INTEGER NOT NULL DEFAULT 0,
    source_checks_count INTEGER NOT NULL DEFAULT 0,
    searches_count      INTEGER NOT NULL DEFAULT 0,
    conflicts_count     INTEGER NOT NULL DEFAULT 0,
    context_assisted    INTEGER NOT NULL DEFAULT 0,
    updated_at          TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ai_started
    ON analytics_interactions(started_at DESC);
CREATE INDEX IF NOT EXISTS idx_ai_status_last
    ON analytics_interactions(status, last_event_at);
CREATE INDEX IF NOT EXISTS idx_ai_repo_started
    ON analytics_interactions(repo_key, started_at DESC);
CREATE INDEX IF NOT EXISTS idx_ai_session
    ON analytics_interactions(session_id, started_at);

CREATE TABLE IF NOT EXISTS analytics_maintenance (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


def _connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    for pragma in PRAGMAS:
        conn.execute(pragma)
    return conn


# ---------------------------------------------------------------------------
# Enums / caps / validation
# ---------------------------------------------------------------------------

DOMAINS = {"skill", "prelude"}
OBSERVED_BY = {"client_reported", "server_observed"}
SOURCES = {"skill", "api", "scheduler", "worker", "system"}
SESSION_PROVENANCES = {"platform", "client", "best_effort_local"}

# v1 event taxonomy (docs/STATISTICS_SPEC.md §2/§4). Unknown types are rejected
# so typos can't silently fork the taxonomy.
SKILL_EVENT_TYPES = {
    "interaction.started", "interaction.finished",
    "sync.started", "sync.finished",
    "context.used", "source.checked", "search.performed",
    "coverage.gap", "conflict.reported", "tool.failed", "permission.denied",
}
SERVER_EVENT_TYPES = {
    "wiki.resolve", "wiki.catalog_listed", "wiki.manifest_delivered",
    "wiki.page_delivered", "wiki.search_served", "skill.package_downloaded",
    "generation.started", "generation.scope_discovered",
    "generation.pages_planned", "generation.completed", "generation.failed",
    "stale_update.started", "stale_update.pages_selected",
    "stale_update.page_updated", "stale_update.page_unchanged",
    "stale_update.page_failed", "stale_update.page_rejected",
    "stale_update.completed", "stale_update.failed",
    "commits.observed", "commits.incorporated", "source_changes.observed",
    "conflict.reported", "conflict.resolved", "conflict.deferred",
    "conflict_reconcile.started", "conflict_reconcile.queue_observed",
    "conflict_reconcile.completed", "conflict_reconcile.failed",
}
EVENT_TYPES = SKILL_EVENT_TYPES | SERVER_EVENT_TYPES

FINISH_OUTCOMES = {
    "completed", "partial", "failed", "no_relevant_context", "conflict_found",
}
SYNC_OUTCOMES = {"refreshed", "no_change", "stale_cache", "partial", "failed_no_cache"}

MAX_ID_LEN = 128
MAX_IDENTITY_LEN = 512
MAX_TEXT_LEN = 4000        # question / conflict text
MAX_PATH_LEN = 1024        # paths, page ids, queries
MAX_ARRAY_LEN = 200
MAX_JSON_DEPTH = 8
MAX_DETAIL_BYTES = 32768

_ANSWER_CHARS_CEILING = 8000


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


def now_utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_ts(value: Any) -> Optional[datetime]:
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _json_depth_ok(obj: Any, depth: int = 0) -> bool:
    if depth > MAX_JSON_DEPTH:
        return False
    if isinstance(obj, dict):
        return all(_json_depth_ok(v, depth + 1) for v in obj.values())
    if isinstance(obj, list):
        if len(obj) > MAX_ARRAY_LEN:
            return False
        return all(_json_depth_ok(v, depth + 1) for v in obj)
    return True


class EventValidationError(ValueError):
    """Raised when an event envelope violates the intake contract."""


def _req_str(env: dict, key: str, *, max_len: int, allowed: Optional[set] = None,
             required: bool = True) -> Optional[str]:
    v = env.get(key)
    if v is None or v == "":
        if required:
            raise EventValidationError(f"missing field: {key}")
        return None
    if not isinstance(v, str):
        raise EventValidationError(f"field {key} must be a string")
    if len(v) > max_len:
        raise EventValidationError(f"field {key} exceeds {max_len} chars")
    if allowed is not None and v not in allowed:
        raise EventValidationError(f"field {key} has unknown value: {v!r}")
    return v


def _opt_int(env: dict, key: str) -> Optional[int]:
    v = env.get(key)
    if v is None:
        return None
    if not isinstance(v, int) or isinstance(v, bool) or v < 0:
        raise EventValidationError(f"field {key} must be a non-negative integer")
    return v


def validate_event(env: dict) -> dict:
    """Validate one event envelope → normalized column dict (no DB access).

    Enforces the intake contract caps (docs/STATISTICS_SPEC.md §1/§2). The
    returned dict maps 1:1 onto analytics_events columns except expires_at
    (assigned at insert) and payload_hash (computed over this normalization,
    so semantically-identical retries hash identically).
    """
    if not isinstance(env, dict):
        raise EventValidationError("event must be an object")

    event_type = _req_str(env, "event_type", max_len=MAX_ID_LEN, allowed=EVENT_TYPES)
    domain = _req_str(env, "domain", max_len=32, allowed=DOMAINS)
    observed_by = _req_str(env, "observed_by", max_len=32, allowed=OBSERVED_BY)
    source = _req_str(env, "source", max_len=32, allowed=SOURCES)

    event_id = _req_str(env, "event_id", max_len=MAX_ID_LEN)

    # Clock discipline: unparseable or wildly-skewed client timestamps are
    # clamped to the server clock rather than rejected (telemetry must not
    # fail an agent because its clock is wrong).
    received = datetime.now(timezone.utc)
    occurred = _parse_ts(env.get("occurred_at"))
    skew_days = _env_int("PRELUDE_ANALYTICS_MAX_CLOCK_SKEW_DAYS", 7)
    if occurred is None or abs((occurred - received).days) > skew_days:
        occurred = received

    identity = env.get("identity") or {}
    if not isinstance(identity, dict):
        raise EventValidationError("identity must be an object")

    def ident(key, max_len=MAX_IDENTITY_LEN, allowed=None):
        return _req_str(identity, key, max_len=max_len, allowed=allowed,
                        required=False)

    detail = env.get("detail")
    if detail is None:
        detail = {}
    if not isinstance(detail, dict) or not _json_depth_ok(detail):
        raise EventValidationError("detail must be a JSON object within depth/array caps")
    detail_json = json.dumps(detail, sort_keys=True, ensure_ascii=False)
    if len(detail_json.encode("utf-8")) > MAX_DETAIL_BYTES:
        raise EventValidationError(f"detail exceeds {MAX_DETAIL_BYTES} bytes")

    row = {
        "event_id": event_id,
        "event_type": event_type,
        "event_version": _opt_int(env, "schema_version") or 1,
        "domain": domain,
        "occurred_at": occurred.isoformat(),
        "observed_by": observed_by,
        "client_type": ident("client_type", max_len=32) or "human",
        "source": source,
        "repo_key": ident("repo_key"),
        "repo_type": ident("repo_type", max_len=64),
        "repo_owner": ident("repo_owner"),
        "repo_name": ident("repo_name"),
        "branch": ident("branch"),
        "subfolder": ident("subfolder") or "",
        "language": ident("language", max_len=32),
        "installation_id": ident("installation_id", max_len=MAX_ID_LEN),
        "machine_id": ident("machine_id", max_len=MAX_ID_LEN),
        "actor_id": ident("actor_id", max_len=MAX_ID_LEN),
        "git_name": ident("git_name"),
        "git_email": ident("git_email"),
        "hostname": ident("hostname"),
        "os_user": ident("os_user"),
        "session_id": ident("session_id", max_len=MAX_ID_LEN),
        "session_provenance": ident("session_provenance", max_len=32,
                                    allowed=SESSION_PROVENANCES),
        "interaction_id": _req_str(env, "interaction_id", max_len=MAX_ID_LEN,
                                   required=False),
        "job_id": _req_str(env, "job_id", max_len=MAX_ID_LEN, required=False),
        "conflict_id": _opt_int(env, "conflict_id"),
        "page_id": _req_str(env, "page_id", max_len=MAX_PATH_LEN, required=False),
        "commit_sha": _req_str(env, "commit_sha", max_len=MAX_ID_LEN, required=False),
        "outcome": _req_str(env, "outcome", max_len=64, required=False),
        "duration_ms": _opt_int(env, "duration_ms"),
        "count_value": _opt_int(env, "count_value"),
        "bytes_value": _opt_int(env, "bytes_value"),
        "skill_version": ident("skill_version", max_len=64),
        "client_name": ident("client_name", max_len=MAX_IDENTITY_LEN),
        "client_version": ident("client_version", max_len=64),
        "model_name": ident("model_name", max_len=MAX_IDENTITY_LEN),
        "detail": detail_json,
    }
    # payload_hash over the normalized row EXCLUDING volatile server fields —
    # a byte-identical retry (same event_id) must hash identically even if it
    # arrives later, so occurred_at (clamped) participates but received_at and
    # expires_at do not.
    hash_src = json.dumps(
        {k: v for k, v in row.items() if k != "occurred_at"},
        sort_keys=True, ensure_ascii=False,
    )
    row["payload_hash"] = hashlib.sha256(hash_src.encode("utf-8")).hexdigest()
    return row


def _sha(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Store
# ---------------------------------------------------------------------------

class DuplicateEventConflict(Exception):
    """An event_id was reused with a DIFFERENT payload."""


class InteractionConflict(Exception):
    """Start/finish contradicts the interaction's recorded lifecycle."""


class AnalyticsStore:
    """Async wrapper over analytics.db — the ONLY module that touches it."""

    def __init__(self, db_path: Optional[str] = None):
        self._db_path = db_path or os.environ.get(
            "PRELUDE_ANALYTICS_DB_PATH",
            os.path.expanduser("~/.prelude/analytics.db"),
        )
        Path(self._db_path).parent.mkdir(parents=True, exist_ok=True)
        with _connect(self._db_path) as conn:
            conn.executescript(SCHEMA)

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        conn = _connect(self._db_path)
        try:
            yield conn
        finally:
            conn.close()

    async def _run(self, fn, *args, **kwargs):
        return await asyncio.to_thread(fn, *args, **kwargs)

    # -- internals ----------------------------------------------------------

    def _expires_at(self, row: dict, received: datetime) -> str:
        days = _env_int("PRELUDE_ANALYTICS_RETENTION_DAYS", 180)
        # Whole-event shorter retention for answer-bearing finish events:
        # append-only storage cannot erase a single field later.
        if row["event_type"] == "interaction.finished":
            try:
                if json.loads(row["detail"]).get("final_answer"):
                    days = _env_int("PRELUDE_ANALYTICS_ANSWER_RETENTION_DAYS", 30)
            except Exception:
                pass
        return (received + timedelta(days=days)).isoformat()

    def _insert_event(self, conn: sqlite3.Connection, row: dict) -> bool:
        """Insert one validated event. True = new, False = idempotent dup.

        Raises DuplicateEventConflict on event_id reuse with different payload.
        Caller owns the transaction.
        """
        existing = conn.execute(
            "SELECT payload_hash FROM analytics_events WHERE event_id = ?",
            (row["event_id"],),
        ).fetchone()
        if existing is not None:
            if existing["payload_hash"] != row["payload_hash"]:
                raise DuplicateEventConflict(
                    f"event_id {row['event_id']} reused with different payload")
            return False
        received = datetime.now(timezone.utc)
        cols = dict(row)
        cols["received_at"] = received.isoformat()
        cols["expires_at"] = self._expires_at(row, received)
        names = ", ".join(cols.keys())
        marks = ", ".join("?" for _ in cols)
        conn.execute(
            f"INSERT INTO analytics_events ({names}) VALUES ({marks})",
            tuple(cols.values()),
        )
        return True

    def _ensure_placeholder(self, conn, row: dict) -> None:
        """Create an `active` placeholder projection for an unknown
        interaction (out-of-order / offline delivery)."""
        conn.execute(
            """INSERT OR IGNORE INTO analytics_interactions
               (interaction_id, started_at, last_event_at, status, repo_key,
                installation_id, actor_id, machine_id, session_id,
                session_provenance, client_type, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (row["interaction_id"], row["occurred_at"], row["occurred_at"],
             "active", row["repo_key"], row["installation_id"], row["actor_id"],
             row["machine_id"], row["session_id"], row["session_provenance"],
             row["client_type"], now_utc()),
        )

    def _apply_projection(self, conn, row: dict) -> None:
        """Fold one NEW event into the interaction projection (dups never
        reach here — _insert_event returned False for them)."""
        iid = row["interaction_id"]
        if not iid:
            return
        detail = json.loads(row["detail"] or "{}")
        et = row["event_type"]
        self._ensure_placeholder(conn, row)
        sets = ["last_event_at = MAX(last_event_at, ?)", "updated_at = ?"]
        vals: list = [row["occurred_at"], now_utc()]
        if et == "context.used":
            n = len(detail.get("page_ids") or [])
            sets.append("pages_used_count = pages_used_count + ?")
            vals.append(n)
            if n:
                sets.append("context_assisted = 1")
        elif et == "source.checked":
            n = len(detail.get("files") or []) + len(detail.get("symbols") or [])
            sets.append("source_checks_count = source_checks_count + ?")
            vals.append(n)
        elif et == "search.performed":
            sets.append("searches_count = searches_count + 1")
        elif et == "conflict.reported":
            sets.append("conflicts_count = conflicts_count + 1")
        elif et == "sync.finished":
            so = detail.get("sync_outcome")
            if so in SYNC_OUTCOMES:
                sets.append("sync_outcome = ?")
                vals.append(so)
        vals.append(iid)
        conn.execute(
            f"UPDATE analytics_interactions SET {', '.join(sets)} "
            f"WHERE interaction_id = ?", vals)

    # -- intake: start ------------------------------------------------------

    async def record_start(self, env: dict) -> dict:
        return await self._run(self._record_start_sync, env)

    def _record_start_sync(self, env: dict) -> dict:
        question = _req_str(env, "question", max_len=MAX_TEXT_LEN, required=False)
        question_kind = _req_str(env, "question_kind", max_len=32,
                                 allowed={"initial", "follow_up"}, required=False)
        parent = _req_str(env, "parent_interaction_id", max_len=MAX_ID_LEN,
                          required=False)
        env = {**env, "event_type": "interaction.started", "domain": "skill",
               "observed_by": "client_reported", "source": "skill",
               "detail": {**(env.get("detail") or {}),
                          "question": question or "",
                          "question_kind": question_kind or "initial",
                          **({"parent_interaction_id": parent} if parent else {})}}
        row = validate_event(env)
        if not row["interaction_id"]:
            raise EventValidationError("start requires interaction_id")
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                is_new = self._insert_event(conn, row)
                if is_new:
                    existing = conn.execute(
                        "SELECT start_event_id FROM analytics_interactions "
                        "WHERE interaction_id = ?",
                        (row["interaction_id"],),
                    ).fetchone()
                    if existing is not None and existing["start_event_id"]:
                        raise InteractionConflict(
                            f"interaction {row['interaction_id']} already started")
                    self._ensure_placeholder(conn, row)
                    conn.execute(
                        """UPDATE analytics_interactions SET
                             start_event_id = ?, started_at = ?,
                             last_event_at = MAX(last_event_at, ?),
                             repo_key = COALESCE(?, repo_key),
                             installation_id = COALESCE(?, installation_id),
                             actor_id = COALESCE(?, actor_id),
                             machine_id = COALESCE(?, machine_id),
                             session_id = COALESCE(?, session_id),
                             session_provenance = COALESCE(?, session_provenance),
                             question = ?, question_kind = ?,
                             parent_interaction_id = ?, updated_at = ?
                           WHERE interaction_id = ?""",
                        (row["event_id"], row["occurred_at"], row["occurred_at"],
                         row["repo_key"], row["installation_id"], row["actor_id"],
                         row["machine_id"], row["session_id"],
                         row["session_provenance"], question, question_kind or
                         "initial", parent, now_utc(), row["interaction_id"]),
                    )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        return {"accepted": True, "duplicate": not is_new,
                "interaction_id": row["interaction_id"],
                "session_id": row["session_id"]}

    # -- intake: events (transactional batch) --------------------------------

    async def record_events(self, interaction_id: str, envs: list) -> dict:
        return await self._run(self._record_events_sync, interaction_id, envs)

    def _record_events_sync(self, interaction_id: str, envs: list) -> dict:
        if not isinstance(envs, list) or not (1 <= len(envs) <= 50):
            raise EventValidationError("events batch must contain 1-50 events")
        rows = []
        for env in envs:
            env = {**env, "interaction_id": interaction_id,
                   "domain": "skill", "observed_by": "client_reported",
                   "source": "skill"}
            row = validate_event(env)
            if row["event_type"] not in SKILL_EVENT_TYPES or \
               row["event_type"] in ("interaction.started", "interaction.finished"):
                raise EventValidationError(
                    f"event_type not allowed on the events endpoint: "
                    f"{row['event_type']}")
            rows.append(row)
        results = []
        # Transactional: any conflict/validation error → nothing ingested.
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                for row in rows:
                    is_new = self._insert_event(conn, row)
                    if is_new:
                        self._apply_projection(conn, row)
                    results.append({"event_id": row["event_id"],
                                    "accepted": True, "duplicate": not is_new})
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        return {"results": results}

    # -- intake: finish -------------------------------------------------------

    async def record_finish(self, env: dict) -> dict:
        return await self._run(self._record_finish_sync, env)

    def _record_finish_sync(self, env: dict) -> dict:
        outcome = _req_str(env, "outcome", max_len=64, allowed=FINISH_OUTCOMES)
        answer = env.get("final_answer")
        if answer is not None:
            if not isinstance(answer, str):
                raise EventValidationError("final_answer must be a string")
            cap = min(_env_int("PRELUDE_ANALYTICS_MAX_ANSWER_CHARS", 2000),
                      _ANSWER_CHARS_CEILING)
            if len(answer) > cap:
                # REJECT, don't silently truncate — the client caps first.
                raise EventValidationError(
                    f"final_answer exceeds {cap} chars")
        env = {**env, "event_type": "interaction.finished", "domain": "skill",
               "observed_by": "client_reported", "source": "skill",
               "detail": {**(env.get("detail") or {}),
                          **({"final_answer": answer} if answer else {}),
                          "summary": env.get("summary") or {}}}
        row = validate_event(env)
        if not row["interaction_id"]:
            raise EventValidationError("finish requires interaction_id")
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                existing = conn.execute(
                    "SELECT status, final_answer FROM analytics_interactions "
                    "WHERE interaction_id = ?", (row["interaction_id"],),
                ).fetchone()
                already_closed = (existing is not None and
                                  existing["status"] not in ("active", "incomplete"))
                if already_closed:
                    # Semantic duplicate: same outcome + same answer hash.
                    if existing["status"] == outcome and \
                       _sha(existing["final_answer"] or "") == _sha(answer or ""):
                        conn.rollback()
                        return {"accepted": True, "duplicate": True}
                    raise InteractionConflict(
                        f"interaction {row['interaction_id']} already finished "
                        f"with outcome {existing['status']}")
                is_new = self._insert_event(conn, row)
                if is_new:
                    self._ensure_placeholder(conn, row)
                    conn.execute(
                        """UPDATE analytics_interactions SET
                             finish_event_id = ?, finished_at = ?, status = ?,
                             final_answer = ?,
                             last_event_at = MAX(last_event_at, ?),
                             updated_at = ?
                           WHERE interaction_id = ?""",
                        (row["event_id"], row["occurred_at"], outcome, answer,
                         row["occurred_at"], now_utc(), row["interaction_id"]),
                    )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        return {"accepted": True, "duplicate": not is_new}

    # -- server-observed events ----------------------------------------------

    async def append_server_event(self, env: dict) -> dict:
        return await self._run(self._append_server_event_sync, env)

    def _append_server_event_sync(self, env: dict) -> dict:
        env = {**env}
        env.setdefault("event_id", str(uuid.uuid4()))
        env.setdefault("observed_by", "server_observed")
        env.setdefault("domain", "prelude")
        env.setdefault("source", "api")
        row = validate_event(env)
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                is_new = self._insert_event(conn, row)
                # Server-observed events never mutate the skill-reported
                # interaction projection (different evidence class) — except
                # nothing for now; correlation happens at query time.
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        return {"accepted": True, "duplicate": not is_new,
                "event_id": row["event_id"]}

    # -- maintenance ----------------------------------------------------------

    async def mark_incomplete_interactions(self, timeout_hours: Optional[int] = None) -> int:
        return await self._run(self._mark_incomplete_sync, timeout_hours)

    def _mark_incomplete_sync(self, timeout_hours: Optional[int]) -> int:
        hours = timeout_hours or _env_int("PRELUDE_INTERACTION_TIMEOUT_HOURS", 24)
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
        with self._conn() as conn:
            cur = conn.execute(
                "UPDATE analytics_interactions SET status='incomplete', updated_at=? "
                "WHERE status='active' AND last_event_at < ?",
                (now_utc(), cutoff))
            conn.commit()
            return cur.rowcount

    async def prune_expired(self, batch: int = 5000) -> int:
        return await self._run(self._prune_expired_sync, batch)

    def _prune_expired_sync(self, batch: int) -> int:
        now = now_utc()
        deleted = 0
        with self._conn() as conn:
            while True:
                cur = conn.execute(
                    "DELETE FROM analytics_events WHERE id IN ("
                    "  SELECT id FROM analytics_events WHERE expires_at < ? LIMIT ?)",
                    (now, batch))
                conn.commit()
                deleted += cur.rowcount
                if cur.rowcount < batch:
                    break
            # Drop projections whose events are all gone.
            conn.execute(
                "DELETE FROM analytics_interactions WHERE interaction_id NOT IN ("
                "  SELECT DISTINCT interaction_id FROM analytics_events"
                "  WHERE interaction_id IS NOT NULL)")
            conn.execute(
                "INSERT OR REPLACE INTO analytics_maintenance (key,value,updated_at)"
                " VALUES ('last_prune', ?, ?)", (str(deleted), now))
            conn.commit()
            conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
        return deleted

    async def rebuild_interactions(self) -> int:
        return await self._run(self._rebuild_interactions_sync)

    def _rebuild_interactions_sync(self) -> int:
        """Reconstruct the projection purely from analytics_events (repair)."""
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute("DELETE FROM analytics_interactions")
                rows = conn.execute(
                    "SELECT * FROM analytics_events WHERE interaction_id IS NOT NULL "
                    "ORDER BY occurred_at, id").fetchall()
                for r in rows:
                    row = dict(r)
                    et = row["event_type"]
                    if et == "interaction.started":
                        d = json.loads(row["detail"] or "{}")
                        self._ensure_placeholder(conn, row)
                        conn.execute(
                            """UPDATE analytics_interactions SET
                                 start_event_id=?, started_at=?,
                                 last_event_at=MAX(last_event_at,?),
                                 question=?, question_kind=?,
                                 parent_interaction_id=?, updated_at=?
                               WHERE interaction_id=?""",
                            (row["event_id"], row["occurred_at"], row["occurred_at"],
                             d.get("question"), d.get("question_kind"),
                             d.get("parent_interaction_id"), now_utc(),
                             row["interaction_id"]))
                    elif et == "interaction.finished":
                        d = json.loads(row["detail"] or "{}")
                        self._ensure_placeholder(conn, row)
                        conn.execute(
                            """UPDATE analytics_interactions SET
                                 finish_event_id=?, finished_at=?, status=?,
                                 final_answer=?, last_event_at=MAX(last_event_at,?),
                                 updated_at=?
                               WHERE interaction_id=?""",
                            (row["event_id"], row["occurred_at"],
                             row["outcome"] or "completed",
                             d.get("final_answer"), row["occurred_at"], now_utc(),
                             row["interaction_id"]))
                    else:
                        self._apply_projection(conn, row)
                n = conn.execute(
                    "SELECT COUNT(*) FROM analytics_interactions").fetchone()[0]
                conn.commit()
                return n
            except Exception:
                conn.rollback()
                raise

    # -- reads (test/diagnostic helpers; stats queries come in build step 3) --

    async def get_interaction(self, interaction_id: str) -> Optional[dict]:
        return await self._run(self._get_interaction_sync, interaction_id)

    def _get_interaction_sync(self, interaction_id: str) -> Optional[dict]:
        with self._conn() as conn:
            r = conn.execute(
                "SELECT * FROM analytics_interactions WHERE interaction_id=?",
                (interaction_id,)).fetchone()
            return dict(r) if r else None

    async def get_events(self, interaction_id: str) -> list:
        return await self._run(self._get_events_sync, interaction_id)

    def _get_events_sync(self, interaction_id: str) -> list:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM analytics_events WHERE interaction_id=? "
                "ORDER BY occurred_at, id", (interaction_id,)).fetchall()
            return [dict(r) for r in rows]

    async def count_events(self) -> int:
        return await self._run(self._count_events_sync)

    def _count_events_sync(self) -> int:
        with self._conn() as conn:
            return conn.execute("SELECT COUNT(*) FROM analytics_events").fetchone()[0]

    async def count_active_interactions(self, installation_id: str) -> int:
        return await self._run(self._count_active_sync, installation_id)

    def _count_active_sync(self, installation_id: str) -> int:
        with self._conn() as conn:
            return conn.execute(
                "SELECT COUNT(*) FROM analytics_interactions "
                "WHERE installation_id = ? AND status = 'active'",
                (installation_id,)).fetchone()[0]
