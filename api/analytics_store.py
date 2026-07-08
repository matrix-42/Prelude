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
-- FAQ intake discovery scans by (event_type, received_at) — S2R #5. IF NOT
-- EXISTS in the executescript'd schema retrofits existing databases on boot.
CREATE INDEX IF NOT EXISTS idx_ae_type_received
    ON analytics_events(event_type, received_at, id);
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

# Evidence-class rules (codex review #10): a skill-only event type must be
# client-reported in the skill domain; a server-only type must be
# server-observed. conflict.reported legitimately exists in BOTH classes
# (the client's hint vs the server's authoritative record).
_DUAL_CLASS_TYPES = {"conflict.reported"}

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


def _str_list(detail: dict, key: str, *, required: bool = False) -> list:
    """Validate detail[key] as a list of strings, each ≤ MAX_PATH_LEN."""
    v = detail.get(key)
    if v is None:
        if required:
            raise EventValidationError(f"detail.{key} is required")
        return []
    if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
        raise EventValidationError(f"detail.{key} must be a list of strings")
    for x in v:
        if len(x) > MAX_PATH_LEN:
            raise EventValidationError(
                f"detail.{key} element exceeds {MAX_PATH_LEN} chars")
    return v


def _validate_detail(event_type: str, detail: dict) -> None:
    """Per-type detail contracts (codex review #4) — reject malformed events
    at intake so the projection and metric SQL never see garbage."""
    if event_type == "sync.finished":
        so = detail.get("sync_outcome")
        if so not in SYNC_OUTCOMES:
            raise EventValidationError(
                f"sync.finished requires detail.sync_outcome in {sorted(SYNC_OUTCOMES)}")
    elif event_type == "context.used":
        if not _str_list(detail, "page_ids", required=True):
            raise EventValidationError("context.used requires non-empty page_ids")
    elif event_type == "source.checked":
        files = _str_list(detail, "files")
        symbols = _str_list(detail, "symbols")
        if not files and not symbols:
            raise EventValidationError(
                "source.checked requires detail.files and/or detail.symbols")
    elif event_type == "search.performed":
        q = detail.get("query")
        if not isinstance(q, str) or not q or len(q) > MAX_PATH_LEN:
            raise EventValidationError(
                f"search.performed requires detail.query (1-{MAX_PATH_LEN} chars)")
        rc = detail.get("result_count")
        if not isinstance(rc, int) or isinstance(rc, bool) or rc < 0:
            raise EventValidationError(
                "search.performed requires non-negative detail.result_count")
        _str_list(detail, "selected_page_ids")
    elif event_type == "conflict.reported":
        pid = detail.get("page_id")
        if pid is not None and (not isinstance(pid, str) or len(pid) > MAX_PATH_LEN):
            raise EventValidationError("conflict.reported detail.page_id invalid")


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

    # Evidence-class rules (codex review #10): a type must arrive in its
    # legitimate class — a server-observed "sync.finished" must never be
    # countable as a client sync (and vice versa).
    if event_type not in _DUAL_CLASS_TYPES:
        if event_type in SKILL_EVENT_TYPES and (
                observed_by != "client_reported" or domain != "skill"):
            raise EventValidationError(
                f"{event_type} must be client_reported in the skill domain")
        if event_type in SERVER_EVENT_TYPES and observed_by != "server_observed":
            raise EventValidationError(
                f"{event_type} must be server_observed")

    # Clock discipline: unparseable or wildly-skewed client timestamps are
    # clamped to the server clock rather than rejected (telemetry must not
    # fail an agent because its clock is wrong; a naive timestamp is read as
    # UTC — deliberate leniency). The RAW client string still participates in
    # the payload hash below, so an event_id retried with a DIFFERENT
    # timestamp is a conflict, not a silent duplicate (codex review #1).
    raw_occurred = env.get("occurred_at")
    received = datetime.now(timezone.utc)
    occurred = _parse_ts(raw_occurred)
    skew_days = _env_int("PRELUDE_ANALYTICS_MAX_CLOCK_SKEW_DAYS", 7)
    if occurred is None or \
            abs((occurred - received).total_seconds()) > skew_days * 86400:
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
    _validate_detail(event_type, detail)
    try:
        # allow_nan=False: NaN/Infinity serialize unquoted and SQLite's
        # json_extract treats that as malformed JSON — reject at intake
        # instead of poisoning stats reads (codex review #5).
        detail_json = json.dumps(detail, sort_keys=True, ensure_ascii=False,
                                 allow_nan=False)
    except ValueError:
        raise EventValidationError("detail contains non-finite numbers")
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
    # payload_hash covers the normalized row + the RAW client timestamp (not
    # the clamped one, which varies with server time on late retries). A
    # byte-identical retry hashes identically; an event_id reused with any
    # changed field — including occurred_at — is a conflict.
    hash_src = json.dumps(
        {**{k: v for k, v in row.items() if k != "occurred_at"},
         "client_occurred_at": raw_occurred if isinstance(raw_occurred, str)
         else None},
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


class ActiveCapExceeded(Exception):
    """An installation has too many concurrently-active interactions."""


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
        # Repo backfill: a generic-skill `start` can arrive unbound (no --key
        # flags), leaving the interaction row with repo_key NULL while a later
        # event in the SAME interaction (e.g. a properly-flagged sync) carries
        # the resolved key. NULL→value only — a bound row is never rewritten,
        # so a conflicting key on a later event cannot re-home the question.
        if row.get("repo_key"):
            sets.append("repo_key = COALESCE(repo_key, ?)")
            vals.append(row["repo_key"])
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

    async def record_start(self, env: dict,
                           max_active: Optional[int] = None) -> dict:
        return await self._run(self._record_start_sync, env, max_active)

    def _record_start_sync(self, env: dict,
                           max_active: Optional[int] = None) -> dict:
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
                # Active-cap check INSIDE the write transaction so two
                # concurrent starts can't both observe cap-1 and both commit
                # (codex review #8). BEGIN IMMEDIATE serializes writers.
                if max_active is not None and row["installation_id"]:
                    active = conn.execute(
                        "SELECT COUNT(*) FROM analytics_interactions "
                        "WHERE installation_id = ? AND status = 'active'",
                        (row["installation_id"],)).fetchone()[0]
                    if active >= max_active:
                        raise ActiveCapExceeded(
                            f"installation {row['installation_id']} has "
                            f"{active} active interactions (cap {max_active})")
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
                # Global event_id consistency FIRST (codex review #3): a
                # reused event_id with a different payload is a conflict even
                # when the target interaction is already closed; an identical
                # retry is a duplicate regardless of projection state.
                prior = conn.execute(
                    "SELECT payload_hash FROM analytics_events WHERE event_id = ?",
                    (row["event_id"],)).fetchone()
                if prior is not None:
                    if prior["payload_hash"] != row["payload_hash"]:
                        raise DuplicateEventConflict(
                            f"event_id {row['event_id']} reused with different "
                            f"payload")
                    conn.rollback()
                    return {"accepted": True, "duplicate": True}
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
                             updated_at = ?,
                             repo_key = COALESCE(repo_key, ?)
                           WHERE interaction_id = ?""",
                        (row["event_id"], row["occurred_at"], outcome, answer,
                         row["occurred_at"], now_utc(), row["repo_key"],
                         row["interaction_id"]),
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

    async def purge_repo(self, repo_key: str) -> Dict[str, int]:
        """Wiki delete cascade (P1): remove this identity's telemetry.
        repo_key is branch/scope-specific, so this cannot touch sibling
        wikis' data."""
        return await self._run(self._purge_repo_sync, repo_key)

    def _purge_repo_sync(self, repo_key: str) -> Dict[str, int]:
        with self._conn() as conn:
            ev = conn.execute(
                "DELETE FROM analytics_events WHERE repo_key = ?",
                (repo_key,)).rowcount
            it = conn.execute(
                "DELETE FROM analytics_interactions WHERE repo_key = ?",
                (repo_key,)).rowcount
            conn.commit()
        return {"events": ev, "interactions": it}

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
            # Hard cap on total retained events (codex review #11): delete
            # oldest rows beyond PRELUDE_ANALYTICS_MAX_EVENTS.
            max_events = _env_int("PRELUDE_ANALYTICS_MAX_EVENTS", 1000000)
            total = conn.execute(
                "SELECT COUNT(*) FROM analytics_events").fetchone()[0]
            if total > max_events:
                cur = conn.execute(
                    "DELETE FROM analytics_events WHERE id IN ("
                    "  SELECT id FROM analytics_events ORDER BY id ASC LIMIT ?)",
                    (total - max_events,))
                deleted += cur.rowcount
                conn.commit()
            # The answer's retention is enforced through its finish EVENT —
            # once that event expires the projection copy must go too (codex
            # review #2), else the answer outlives its retention window.
            conn.execute(
                "UPDATE analytics_interactions SET final_answer = NULL "
                "WHERE final_answer IS NOT NULL AND finish_event_id NOT IN ("
                "  SELECT event_id FROM analytics_events)")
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
                        # Identity COALESCE mirrors _record_start_sync exactly
                        # (codex review #6): a late start must fill identity a
                        # sparse placeholder lacked, in rebuild too.
                        conn.execute(
                            """UPDATE analytics_interactions SET
                                 start_event_id=?, started_at=?,
                                 last_event_at=MAX(last_event_at,?),
                                 repo_key=COALESCE(?, repo_key),
                                 installation_id=COALESCE(?, installation_id),
                                 actor_id=COALESCE(?, actor_id),
                                 machine_id=COALESCE(?, machine_id),
                                 session_id=COALESCE(?, session_id),
                                 session_provenance=COALESCE(?, session_provenance),
                                 question=?, question_kind=?,
                                 parent_interaction_id=?, updated_at=?
                               WHERE interaction_id=?""",
                            (row["event_id"], row["occurred_at"], row["occurred_at"],
                             row["repo_key"], row["installation_id"],
                             row["actor_id"], row["machine_id"],
                             row["session_id"], row["session_provenance"],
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

    # ------------------------------------------------------------------
    # Stats queries (docs/STATISTICS_SPEC.md §5/§6) — on-demand SQL, v1.
    # NOTE: NO query filters on client_type (inert placeholder — user
    # decision: assume all usage is human). All ranges are [frm, to).
    # ------------------------------------------------------------------

    async def stats_headline(self, frm: str, to: str) -> dict:
        return await self._run(self._stats_headline_sync, frm, to)

    def _stats_headline_sync(self, frm: str, to: str) -> dict:
        R = "occurred_at >= ? AND occurred_at < ?"
        with self._conn() as conn:
            def one(sql, *params):
                return conn.execute(sql, params).fetchone()[0] or 0
            # Sync outcome lives in the typed `outcome` column when the client
            # set it, else in detail JSON — COALESCE covers both producers.
            # Evidence class pinned (codex review #10): only CLIENT-reported
            # skill events count — a server-observed event of the same type
            # (impossible post-validation, but defense-in-depth) never does.
            sync_ok = one(
                f"SELECT COUNT(*) FROM analytics_events WHERE "
                f"event_type='sync.finished' AND {R} AND "
                f"observed_by='client_reported' AND domain='skill' AND "
                f"COALESCE(outcome, json_extract(detail,'$.sync_outcome')) "
                f"IN ('refreshed','no_change')", frm, to)
            # commits deduped by observation_key (repo:from:to) so a retried
            # stale-update run counts its commit range ONCE.
            commits_observed = one(
                f"SELECT COALESCE(SUM(cv),0) FROM ("
                f"  SELECT MAX(count_value) cv FROM analytics_events"
                f"  WHERE event_type='commits.observed' AND {R}"
                f"  GROUP BY COALESCE(json_extract(detail,'$.observation_key'),"
                f"                    event_id))", frm, to)
            commits_incorporated = one(
                f"SELECT COALESCE(SUM(cv),0) FROM ("
                f"  SELECT MAX(count_value) cv FROM analytics_events"
                f"  WHERE event_type='commits.incorporated' AND {R}"
                f"  GROUP BY COALESCE(json_extract(detail,'$.observation_key'),"
                f"                    event_id))", frm, to)
            return {
                "active_installations": one(
                    f"SELECT COUNT(DISTINCT installation_id) FROM analytics_events"
                    f" WHERE domain='skill' AND installation_id IS NOT NULL AND {R}",
                    frm, to),
                "active_actors": one(
                    f"SELECT COUNT(DISTINCT actor_id) FROM analytics_events"
                    f" WHERE domain='skill' AND actor_id IS NOT NULL AND {R}",
                    frm, to),
                "skill_interactions": one(
                    f"SELECT COUNT(DISTINCT interaction_id) FROM analytics_events"
                    f" WHERE event_type='interaction.started' AND {R} AND"
                    f" observed_by='client_reported' AND domain='skill'",
                    frm, to),
                "successful_syncs": sync_ok,
                # context-assisted requires an actual context.used event (the
                # projection flag is only ever set by one) AND a real start.
                "context_assisted_interactions": one(
                    "SELECT COUNT(*) FROM analytics_interactions WHERE "
                    "context_assisted=1 AND start_event_id IS NOT NULL AND "
                    "started_at >= ? AND started_at < ?", frm, to),
                "questions_captured": one(
                    "SELECT COUNT(*) FROM analytics_interactions WHERE "
                    "start_event_id IS NOT NULL AND question IS NOT NULL AND "
                    "question != '' AND started_at >= ? AND started_at < ?",
                    frm, to),
                "commits_observed": commits_observed,
                "commits_incorporated": commits_incorporated,
                "stale_updates_completed": one(
                    f"SELECT COUNT(*) FROM analytics_events WHERE "
                    f"event_type='stale_update.completed' AND {R} AND "
                    f"outcome IN ('updated','no_change')", frm, to),
                "conflicts_reported": one(
                    f"SELECT COUNT(*) FROM analytics_events WHERE "
                    f"event_type='conflict.reported' AND "
                    f"observed_by='server_observed' AND {R} AND "
                    f"json_extract(detail,'$.was_new')", frm, to),
                "conflicts_resolved": one(
                    f"SELECT COUNT(*) FROM analytics_events WHERE "
                    f"event_type='conflict.resolved' AND {R}", frm, to),
            }

    _TIMESERIES_METRICS = {
        # metric name -> (SQL WHERE fragment over analytics_events).
        # Client metrics pin observed_by/domain (evidence class).
        "interactions": ("event_type='interaction.started'"
                         " AND observed_by='client_reported' AND domain='skill'"),
        "successful_syncs": ("event_type='sync.finished'"
                             " AND observed_by='client_reported'"
                             " AND domain='skill' AND COALESCE(outcome,"
                             " json_extract(detail,'$.sync_outcome'))"
                             " IN ('refreshed','no_change')"),
        "searches": "event_type IN ('search.performed','wiki.search_served')",
        "conflicts": ("event_type='conflict.reported'"
                      " AND observed_by='server_observed'"),
        "events": "1=1",
    }

    async def stats_timeseries(self, metrics: list, frm: str, to: str,
                               bucket: str) -> dict:
        return await self._run(self._stats_timeseries_sync, metrics, frm, to,
                               bucket)

    def _stats_timeseries_sync(self, metrics, frm, to, bucket) -> dict:
        buckets = {
            "hour": "strftime('%Y-%m-%dT%H:00:00Z', occurred_at)",
            "day": "strftime('%Y-%m-%d', occurred_at)",
            # Monday-start weeks, labeled by the Monday date.
            "week": ("date(occurred_at, '-' || ((strftime('%w', occurred_at)"
                     " + 6) % 7) || ' days')"),
        }
        expr = buckets.get(bucket)
        if expr is None:
            raise EventValidationError(f"unknown bucket: {bucket}")
        out = {}
        with self._conn() as conn:
            for m in metrics:
                cond = self._TIMESERIES_METRICS.get(m)
                if cond is None:
                    raise EventValidationError(f"unknown metric: {m}")
                rows = conn.execute(
                    f"SELECT {expr} b, COUNT(*) n FROM analytics_events "
                    f"WHERE {cond} AND occurred_at >= ? AND occurred_at < ? "
                    f"GROUP BY b ORDER BY b", (frm, to)).fetchall()
                out[m] = [{"bucket": r["b"], "count": r["n"]} for r in rows]
        return out

    async def stats_adoption(self, frm: str, to: str) -> dict:
        return await self._run(self._stats_adoption_sync, frm, to)

    def _stats_adoption_sync(self, frm: str, to: str) -> dict:
        R = "occurred_at >= ? AND occurred_at < ?"
        with self._conn() as conn:
            actors = conn.execute(
                f"SELECT actor_id, MAX(git_name) git_name,"
                f" MAX(git_email) git_email,"
                f" MIN(occurred_at) first_seen, MAX(occurred_at) last_seen,"
                f" COUNT(DISTINCT interaction_id) interactions,"
                f" COUNT(DISTINCT repo_key) repos"
                f" FROM analytics_events WHERE domain='skill'"
                f" AND actor_id IS NOT NULL AND {R}"
                f" GROUP BY actor_id ORDER BY last_seen DESC LIMIT 200",
                (frm, to)).fetchall()
            installs = conn.execute(
                f"SELECT installation_id, MAX(skill_version) skill_version,"
                f" MAX(hostname) hostname,"
                f" MIN(occurred_at) first_seen, MAX(occurred_at) last_seen,"
                f" COUNT(DISTINCT interaction_id) interactions"
                f" FROM analytics_events WHERE domain='skill'"
                f" AND installation_id IS NOT NULL AND {R}"
                f" GROUP BY installation_id ORDER BY last_seen DESC LIMIT 200",
                (frm, to)).fetchall()
            versions = conn.execute(
                f"SELECT COALESCE(skill_version,'unknown') v,"
                f" COUNT(DISTINCT installation_id) n"
                f" FROM analytics_events WHERE domain='skill' AND {R}"
                f" GROUP BY v ORDER BY n DESC", (frm, to)).fetchall()
            repos = conn.execute(
                f"SELECT repo_key, COUNT(DISTINCT actor_id) actors,"
                f" COUNT(DISTINCT interaction_id) interactions,"
                f" MAX(occurred_at) last_used"
                f" FROM analytics_events WHERE domain='skill'"
                f" AND repo_key IS NOT NULL AND {R}"
                f" GROUP BY repo_key ORDER BY last_used DESC LIMIT 200",
                (frm, to)).fetchall()
        return {"actors": [dict(r) for r in actors],
                "installations": [dict(r) for r in installs],
                "skill_versions": [dict(r) for r in versions],
                "repos": [dict(r) for r in repos]}

    async def stats_delivery(self, frm: str, to: str) -> dict:
        return await self._run(self._stats_delivery_sync, frm, to)

    def _stats_delivery_sync(self, frm: str, to: str) -> dict:
        R = "occurred_at >= ? AND occurred_at < ?"
        with self._conn() as conn:
            sync_outcomes = conn.execute(
                f"SELECT COALESCE(outcome, json_extract(detail,"
                f" '$.sync_outcome'), 'unknown') o, COUNT(*) n"
                f" FROM analytics_events WHERE event_type='sync.finished'"
                f" AND {R} GROUP BY o", (frm, to)).fetchall()
            deliveries = conn.execute(
                f"SELECT event_type, COUNT(*) n FROM analytics_events"
                f" WHERE observed_by='server_observed' AND event_type IN"
                f" ('wiki.resolve','wiki.manifest_delivered',"
                f"  'wiki.page_delivered','wiki.search_served',"
                f"  'skill.package_downloaded') AND {R}"
                f" GROUP BY event_type", (frm, to)).fetchall()
            zero_result = conn.execute(
                f"SELECT COUNT(*) FROM analytics_events WHERE {R} AND ("
                f" (event_type='search.performed' AND"
                f"  json_extract(detail,'$.result_count')=0) OR"
                f" (event_type='wiki.search_served' AND count_value=0))",
                (frm, to)).fetchone()[0]
            pages_used = conn.execute(
                "SELECT COALESCE(SUM(pages_used_count),0) FROM"
                " analytics_interactions WHERE started_at >= ? AND"
                " started_at < ?", (frm, to)).fetchone()[0]
        return {"sync_outcomes": {r["o"]: r["n"] for r in sync_outcomes},
                "deliveries": {r["event_type"]: r["n"] for r in deliveries},
                "zero_result_searches": zero_result,
                "pages_used_total": pages_used}

    async def stats_quality(self, frm: str, to: str) -> dict:
        return await self._run(self._stats_quality_sync, frm, to)

    def _stats_quality_sync(self, frm: str, to: str) -> dict:
        with self._conn() as conn:
            statuses = conn.execute(
                "SELECT status, COUNT(*) n FROM analytics_interactions"
                " WHERE started_at >= ? AND started_at < ?"
                " GROUP BY status", (frm, to)).fetchall()
            gaps = conn.execute(
                "SELECT COUNT(*) FROM analytics_events WHERE"
                " event_type='coverage.gap' AND occurred_at >= ? AND"
                " occurred_at < ?", (frm, to)).fetchone()[0]
            questions = conn.execute(
                "SELECT interaction_id, question, question_kind, status,"
                " repo_key, started_at, context_assisted"
                " FROM analytics_interactions WHERE start_event_id IS NOT NULL"
                " AND question IS NOT NULL AND question != ''"
                " AND started_at >= ? AND started_at < ?"
                " ORDER BY started_at DESC LIMIT 50", (frm, to)).fetchall()
        return {"interaction_statuses": {r["status"]: r["n"] for r in statuses},
                "coverage_gaps": gaps,
                "recent_questions": [dict(r) for r in questions]}

    async def stats_operations(self, frm: str, to: str) -> dict:
        return await self._run(self._stats_operations_sync, frm, to)

    def _stats_operations_sync(self, frm: str, to: str) -> dict:
        R = "occurred_at >= ? AND occurred_at < ?"
        with self._conn() as conn:
            by_type = conn.execute(
                f"SELECT event_type, COALESCE(outcome,'') o, COUNT(*) n"
                f" FROM analytics_events WHERE domain='prelude' AND {R}"
                f" AND (event_type LIKE 'generation.%'"
                f"      OR event_type LIKE 'stale_update.%'"
                f"      OR event_type LIKE 'commits.%'"
                f"      OR event_type LIKE 'source_changes.%'"
                f"      OR event_type LIKE 'conflict_reconcile.%'"
                f"      OR event_type IN ('conflict.resolved',"
                f"          'conflict.deferred'))"
                f" GROUP BY event_type, o",
                (frm, to)).fetchall()
        out: dict = {}
        for r in by_type:
            out.setdefault(r["event_type"], {})[r["o"] or "any"] = r["n"]
        return {"operations": out}

    async def list_interactions(self, frm: str, to: str, *, status=None,
                                repo_key=None, actor_id=None,
                                installation_id=None, limit=50) -> list:
        return await self._run(self._list_interactions_sync, frm, to,
                               status, repo_key, actor_id, installation_id,
                               limit)

    def _list_interactions_sync(self, frm, to, status, repo_key, actor_id,
                                installation_id, limit) -> list:
        limit = max(1, min(int(limit), 200))
        conds = ["started_at >= ?", "started_at < ?"]
        params: list = [frm, to]
        if status:
            conds.append("status = ?"); params.append(status)
        if repo_key:
            conds.append("repo_key = ?"); params.append(repo_key)
        if actor_id:
            conds.append("actor_id = ?"); params.append(actor_id)
        if installation_id:
            conds.append("installation_id = ?"); params.append(installation_id)
        with self._conn() as conn:
            rows = conn.execute(
                f"SELECT * FROM analytics_interactions WHERE"
                f" {' AND '.join(conds)} ORDER BY started_at DESC LIMIT {limit}",
                params).fetchall()
            return [dict(r) for r in rows]

    async def stats_repos(self, frm: str, to: str) -> list:
        return await self._run(self._stats_repos_sync, frm, to)

    def _stats_repos_sync(self, frm: str, to: str) -> list:
        R = "occurred_at >= ? AND occurred_at < ?"
        with self._conn() as conn:
            rows = conn.execute(
                f"SELECT repo_key,"
                f" COUNT(*) events,"
                f" COUNT(DISTINCT CASE WHEN domain='skill' THEN actor_id END)"
                f"   actors,"
                f" COUNT(DISTINCT CASE WHEN event_type='interaction.started'"
                f"   THEN interaction_id END) interactions,"
                f" SUM(CASE WHEN event_type='sync.finished' AND"
                f"   observed_by='client_reported' AND COALESCE(outcome,"
                f"   json_extract(detail,'$.sync_outcome'))"
                f"   IN ('refreshed','no_change') THEN 1 ELSE 0 END)"
                f"   successful_syncs,"
                f" MAX(occurred_at) last_activity"
                f" FROM analytics_events WHERE repo_key IS NOT NULL AND {R}"
                f" GROUP BY repo_key ORDER BY last_activity DESC LIMIT 200",
                (frm, to)).fetchall()
            return [dict(r) for r in rows]

    async def stats_repo_detail(self, repo_key: str, frm: str, to: str) -> dict:
        return await self._run(self._stats_repo_detail_sync, repo_key, frm, to)

    def _stats_repo_detail_sync(self, repo_key: str, frm: str, to: str) -> dict:
        R = "occurred_at >= ? AND occurred_at < ?"
        with self._conn() as conn:
            summary = conn.execute(
                f"SELECT event_type, COUNT(*) n FROM analytics_events"
                f" WHERE repo_key = ? AND {R} GROUP BY event_type",
                (repo_key, frm, to)).fetchall()
            recent = conn.execute(
                f"SELECT event_id, event_type, occurred_at, observed_by,"
                f" outcome, interaction_id, job_id FROM analytics_events"
                f" WHERE repo_key = ? AND {R}"
                f" ORDER BY occurred_at DESC, id DESC LIMIT 100",
                (repo_key, frm, to)).fetchall()
        return {"event_counts": {r["event_type"]: r["n"] for r in summary},
                "recent_events": [dict(r) for r in recent]}

    async def list_raw_events(self, frm: str, to: str, *, event_type=None,
                              interaction_id=None, limit=100) -> list:
        return await self._run(self._list_raw_events_sync, frm, to,
                               event_type, interaction_id, limit)

    def _list_raw_events_sync(self, frm, to, event_type, interaction_id,
                              limit) -> list:
        limit = max(1, min(int(limit), 500))
        conds = ["occurred_at >= ?", "occurred_at < ?"]
        params: list = [frm, to]
        if event_type:
            conds.append("event_type = ?"); params.append(event_type)
        if interaction_id:
            conds.append("interaction_id = ?"); params.append(interaction_id)
        with self._conn() as conn:
            rows = conn.execute(
                f"SELECT * FROM analytics_events WHERE {' AND '.join(conds)}"
                f" ORDER BY occurred_at DESC, id DESC LIMIT {limit}",
                params).fetchall()
            return [dict(r) for r in rows]

    # -- FAQ feature: READ-ONLY query surface (docs/FAQ_DESIGN.md §3.4) ------
    #
    # The FAQ pipeline consumes analytics as its sole input but must respect
    # this store's exclusive ownership of analytics.db — so it gets these
    # read-only methods instead of opening the database itself (codex O2).
    # None of them writes.

    async def faq_scan_started(self, since_received_at: Optional[str],
                               limit: int = 2000,
                               after_id: Optional[int] = None) -> tuple:
        return await self._run(self._faq_scan_started_sync,
                               since_received_at, limit, after_id)

    def _faq_scan_started_sync(self, since_received_at: Optional[str],
                               limit: int, after_id: Optional[int]) -> tuple:
        """New interaction.started events for FAQ intake staging.

        Discovery is by `received_at` (server intake time) with the caller
        passing `scan_hwm - overlap`; identity/dedup is the stable client
        `event_id` (anti-joined against the FAQ intake ledger by the caller).
        NEVER keyed on rowid: INTEGER PRIMARY KEY ids can be reused after
        pruning (FAQ_DESIGN §3.4 / codex A4). Returns (rows, max_received_at).
        """
        limit = max(1, min(int(limit), 10000))
        # Attribution falls back to the interaction PROJECTION: an unbound
        # generic-skill `start` stores its event with repo_key NULL, and the
        # key arrives on a LATER event in the same interaction (backfilled
        # into the projection by _apply_projection). Event rows are immutable
        # (payload_hash), so the fallback lives in this read path — without
        # it such questions are unattributable forever and never reach FAQ.
        conds = ["e.event_type = 'interaction.started'",
                 "COALESCE(e.repo_key, i.repo_key) IS NOT NULL"]
        params: list = []
        if since_received_at and after_id is not None:
            # Tie-breaker pagination (FAQ HR #3): >limit events sharing ONE
            # received_at would otherwise return the same LIMIT prefix forever.
            conds.append("(e.received_at > ? OR (e.received_at = ? AND e.id > ?))")
            params.extend([since_received_at, since_received_at, after_id])
        elif since_received_at:
            conds.append("e.received_at >= ?")
            params.append(since_received_at)
        with self._conn() as conn:
            rows = conn.execute(
                f"SELECT e.id, e.event_id, e.interaction_id,"
                f" COALESCE(e.repo_key, i.repo_key) AS repo_key,"
                f" e.session_id, e.occurred_at, e.received_at,"
                f" json_extract(e.detail, '$.question') AS question"
                f" FROM analytics_events e"
                f" LEFT JOIN analytics_interactions i"
                f" ON i.interaction_id = e.interaction_id"
                f" WHERE {' AND '.join(conds)}"
                f" ORDER BY e.received_at ASC, e.id ASC LIMIT {limit}",
                params).fetchall()
        out = [dict(r) for r in rows if (r["question"] or "").strip()]
        max_recv = rows[-1]["received_at"] if rows else since_received_at
        last_id = rows[-1]["id"] if rows else after_id
        return out, max_recv, last_id

    async def faq_window_interactions(self, since_iso: str,
                                      repo_key: Optional[str] = None,
                                      until_iso: Optional[str] = None,
                                      limit: Optional[int] = None) -> list:
        return await self._run(self._faq_window_interactions_sync,
                               since_iso, repo_key, until_iso, limit)

    def _faq_window_interactions_sync(self, since_iso: str,
                                      repo_key: Optional[str],
                                      until_iso: Optional[str],
                                      limit: Optional[int]) -> list:
        """One snapshot read of the scoring window (FAQ_DESIGN §5, codex B7):
        minimal columns only — (repo_key, question, session_id, started_at).

        `until_iso` bounds the window from above (S2R #3: analytics accepts
        timestamps up to the skew guard in the FUTURE; those must not score).
        `limit` bounds the DATABASE work (S2R #4): newest rows win — the query
        orders started_at DESC and the caller reverses. Callers pass
        recompute_max_rows + 1 to detect truncation."""
        conds = ["started_at >= ?", "question IS NOT NULL", "question != ''",
                 "repo_key IS NOT NULL"]
        params: list = [since_iso]
        if until_iso:
            conds.append("started_at <= ?")
            params.append(until_iso)
        if repo_key:
            conds.append("repo_key = ?")
            params.append(repo_key)
        lim = f" ORDER BY started_at DESC LIMIT {max(1, int(limit))}" \
            if limit else ""
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT repo_key, question, session_id, started_at"
                f" FROM analytics_interactions WHERE {' AND '.join(conds)}{lim}",
                params).fetchall()
            out = [dict(r) for r in rows]
            if limit:
                out.reverse()  # back to ascending for the caller
            return out

    async def faq_page_ids_for(self, interaction_ids: list) -> dict:
        return await self._run(self._faq_page_ids_for_sync, interaction_ids)

    def _faq_page_ids_for_sync(self, interaction_ids: list) -> dict:
        """Recover WHICH pages a bounded set of interactions touched, from
        context.used detail.page_ids + search.performed detail.selected_page_ids
        (FAQ_DESIGN §3.4 — an UNTRUSTED hint the FAQ layer re-validates against
        the real corpus page list before storing)."""
        out: dict = {}
        ids = [i for i in interaction_ids if i][:500]
        if not ids:
            return out
        with self._conn() as conn:
            for chunk_start in range(0, len(ids), 100):
                chunk = ids[chunk_start:chunk_start + 100]
                ph = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"SELECT interaction_id, event_type, detail"
                    f" FROM analytics_events"
                    f" WHERE interaction_id IN ({ph})"
                    f" AND event_type IN ('context.used', 'search.performed')",
                    chunk).fetchall()
                for r in rows:
                    try:
                        detail = json.loads(r["detail"] or "{}")
                    except ValueError:
                        continue
                    pids = (detail.get("page_ids") or
                            detail.get("selected_page_ids") or [])
                    if pids:
                        bucket = out.setdefault(r["interaction_id"], [])
                        for p in pids:
                            if isinstance(p, str) and p not in bucket:
                                bucket.append(p)
        return out

    async def faq_oldest_started_at(self) -> Optional[str]:
        return await self._run(self._faq_oldest_started_at_sync)

    def _faq_oldest_started_at_sync(self) -> Optional[str]:
        """Actual retention coverage, not configuration (FAQ_DESIGN §3.4, codex
        A5): the FAQ scoring window shrinks to what is really retained."""
        with self._conn() as conn:
            row = conn.execute(
                "SELECT MIN(occurred_at) AS oldest FROM analytics_events"
                " WHERE event_type = 'interaction.started'").fetchone()
            return row["oldest"] if row else None
