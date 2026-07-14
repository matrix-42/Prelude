"""FAQ store — the SOLE owner of faq.db.

Design contract: docs/FAQ_DESIGN.md (v3.2, codex-converged). The FAQ feature is a
usage-driven, branch-scoped, capacity-bounded question cache:

- STATE (clusters / variants / signals / intake ledger / runs / merge audit /
  tombstones) lives here, in a dedicated SQLite database. It is NOT regenerable
  and must survive a wikicache force_rebuild purge.
- ARTIFACTS (FAQ pages, FAQ_INDEX, rankings) live in the wikicache and are a pure
  function of this state — they are rendered elsewhere (faq_maintenance job).

Ownership mirrors job_store.py (sole owner of jobs.db) and analytics_store.py
(sole owner of analytics.db): nothing else opens faq.db. All public methods are
async, wrapping the sync sqlite core in asyncio.to_thread so the event loop never
blocks.

Key invariants implemented here (anchored to the design doc):
- Three-state lifecycle: latent → served → archived; only the state machine moves
  clusters; GC never touches latent/served (§1, §9).
- `served` ⇒ a validated page exists — promotion is committed by the CALLER only
  after the citation gate passes (§6/§8); this store just provides the atomic
  transition (promote + demote victim + tombstone bookkeeping in one txn).
- Scoring: signal(c,d) = min(q_count, cap) + uniq_sessions*weight; freshness =
  half-life-weighted window sum; ranking = plain window sum (§5).
- Two admission routes: absolute gate + relative top-up (free slots only, no
  grace, retry cooldown) (§8).
- Everything bounded: TTLs AND numeric caps; GC is one idempotent function whose
  failure must never fail the caller (§9).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import re
import sqlite3
import unicodedata
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from api.job_model import now_aware, system_tz


def utc_now():
    """UTC-aware datetime — FAQ's only clock (see utc_now_iso)."""
    from datetime import datetime, timezone
    return datetime.now(timezone.utc)


def utc_now_iso() -> str:
    """UTC ISO timestamp — the ONLY clock FAQ persists/compares (HR sweep
    critical #1: mixed-offset ISO strings compare lexicographically in SQLite
    and Python; normalizing every stored bound to UTC makes string order ==
    instant order)."""
    return utc_now().isoformat()

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

# PRAGMA foreign_keys is per-connection in SQLite (defaults OFF) — _connect()
# turns it on for every connection so the ON DELETE CASCADEs below are live.
PRAGMAS = (
    "PRAGMA journal_mode = WAL",
    "PRAGMA busy_timeout = 10000",
    "PRAGMA foreign_keys = ON",
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS clusters (
    id                   TEXT PRIMARY KEY,          -- "<repo_hash12>-<slug>", globally unique
    repo_key             TEXT NOT NULL,
    slug                 TEXT NOT NULL,             -- page filename stem, unique per repo
    canonical            TEXT NOT NULL,
    status               TEXT NOT NULL DEFAULT 'latent',  -- latent | served | archived
    pinned               INTEGER NOT NULL DEFAULT 0,
    grace_until          TEXT,
    freshness            REAL NOT NULL DEFAULT 0,
    uniq_sessions_100d   INTEGER NOT NULL DEFAULT 0,
    rank_7d              INTEGER,
    rank_30d             INTEGER,
    rank_100d            INTEGER,
    score_7d             REAL NOT NULL DEFAULT 0,
    score_30d            REAL NOT NULL DEFAULT 0,
    score_100d           REAL NOT NULL DEFAULT 0,
    answer_source        TEXT,                      -- source | failed | NULL
    relevant_pages       TEXT NOT NULL DEFAULT '[]',-- JSON wiki-page-id HINTS from
                                                    -- analytics (merge context ONLY —
                                                    -- never page-gen input: source-only rule)
    cited_files          TEXT NOT NULL DEFAULT '[]',-- JSON [path,...] gate-validated SOURCE
                                                    -- citations at last publication; the
                                                    -- stale-refresh trigger channel
    related_ids          TEXT NOT NULL DEFAULT '[]',
    regen_reasons        TEXT NOT NULL DEFAULT '[]',-- JSON subset of ["conflict","stale"]
    failed_regens        INTEGER NOT NULL DEFAULT 0,
    pending_conflict_ids TEXT NOT NULL DEFAULT '[]',
    last_gen_attempt_at  TEXT,
    no_grace             INTEGER NOT NULL DEFAULT 0,-- 1 = Route-2 promotion (no grace)
    page_content_hash    TEXT,
    page_written_at      TEXT,
    variants_at_write    INTEGER NOT NULL DEFAULT 0,
    wiki_commit_at_write TEXT,
    first_seen           TEXT NOT NULL,
    last_seen            TEXT NOT NULL,
    created_at           TEXT NOT NULL,
    updated_at           TEXT NOT NULL,
    UNIQUE (repo_key, slug)
);
CREATE INDEX IF NOT EXISTS idx_clusters_rs ON clusters (repo_key, status);

CREATE TABLE IF NOT EXISTS variants (
    repo_key   TEXT NOT NULL,
    text_hash  TEXT NOT NULL,          -- FULL sha256 hex of the normalized text
    norm_text  TEXT,                   -- NULL after archival slimming
    cluster_id TEXT NOT NULL REFERENCES clusters(id) ON DELETE CASCADE,
    question   TEXT,                   -- representative raw phrasing; NULL after slimming
    count      INTEGER NOT NULL DEFAULT 1,
    first_seen TEXT NOT NULL,
    last_seen  TEXT NOT NULL,
    PRIMARY KEY (repo_key, text_hash)
);
CREATE INDEX IF NOT EXISTS idx_variants_cluster ON variants (cluster_id);

CREATE TABLE IF NOT EXISTS daily_signals (
    cluster_id    TEXT NOT NULL REFERENCES clusters(id) ON DELETE CASCADE,
    day           TEXT NOT NULL,       -- YYYY-MM-DD in the configured tz
    q_count       INTEGER NOT NULL,
    uniq_sessions INTEGER NOT NULL,
    PRIMARY KEY (cluster_id, day)
);

CREATE TABLE IF NOT EXISTS intake_ledger (
    event_id       TEXT PRIMARY KEY,   -- stable analytics client UUID
    repo_key       TEXT NOT NULL,
    interaction_id TEXT NOT NULL,
    question       TEXT NOT NULL,
    session_id     TEXT,
    occurred_at    TEXT NOT NULL,
    staged_at      TEXT NOT NULL,
    status         TEXT NOT NULL DEFAULT 'pending',  -- pending | done
    done_run_id    TEXT,
    note           TEXT                -- e.g. 'ignored' (auditable intake filtering)
);
CREATE INDEX IF NOT EXISTS idx_intake_pending ON intake_ledger (status, repo_key);

CREATE TABLE IF NOT EXISTS tombstones (
    repo_key     TEXT NOT NULL,
    page_path    TEXT NOT NULL,        -- relative to the wiki storage dir
    created_at   TEXT NOT NULL,
    delete_after TEXT NOT NULL,
    PRIMARY KEY (repo_key, page_path)
);

CREATE TABLE IF NOT EXISTS repo_state (
    repo_key        TEXT PRIMARY KEY,
    rerender_needed INTEGER NOT NULL DEFAULT 0,
    updated_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS faq_runs (
    run_id      TEXT PRIMARY KEY,
    scan_hwm    TEXT,                  -- received_at watermark (never a rowid)
    config_json TEXT NOT NULL,
    stats_json  TEXT,
    vacuumed    INTEGER NOT NULL DEFAULT 0,
    started_at  TEXT NOT NULL,
    finished_at TEXT
);

CREATE TABLE IF NOT EXISTS merge_decisions (
    run_id        TEXT NOT NULL,
    repo_key      TEXT NOT NULL,
    seq           INTEGER NOT NULL,
    decision_json TEXT NOT NULL,
    applied       INTEGER NOT NULL DEFAULT 0,
    created_at    TEXT NOT NULL,
    PRIMARY KEY (run_id, repo_key, seq)
);
"""


def faq_db_path() -> str:
    """Resolve the faq.db location (env-overridable for tests)."""
    p = os.environ.get("PRELUDE_FAQ_DB_PATH")
    if p:
        return p
    return os.path.join(os.path.expanduser("~/.prelude"), "faq.db")


def faq_db_exists() -> bool:
    """Existence probe WITHOUT creating the DB (r2 #9: constructing a store
    creates the file as a side effect; cross-job best-effort callers must probe
    first)."""
    return os.path.isfile(faq_db_path())


def _connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=10, isolation_level=None)
    conn.row_factory = sqlite3.Row
    for pragma in PRAGMAS:
        conn.execute(pragma)
    return conn


# ---------------------------------------------------------------------------
# Config (global defaults; per-repo YAML overrides are merged by the caller)
# ---------------------------------------------------------------------------

@dataclass
class FaqConfig:
    """Effective FAQ policy (design §12). Flat where it keeps call sites simple."""
    enabled: bool = True
    served_limit: int = 100
    # signal
    q_count_cap_per_day: int = 5
    session_weight: int = 2
    # freshness
    half_life_days: int = 30
    lookback_days: int = 100
    # publish — Route 1 (absolute gate)
    min_freshness: float = 8.0
    min_uniq_sessions: int = 2
    admission_margin_ratio: float = 1.10
    admission_margin_abs: float = 1.0
    grace_days: int = 14
    max_page_updates_per_run: int = 30
    max_conflict_regens_per_run: int = 5
    demote_after_failed_regens: int = 2
    # publish — Route 2 (relative top-up)
    topup_enabled: bool = True
    # 3.0 minus one night's decay: a prior-day single ask reads ~2.93 at the
    # nightly run and must still qualify (§8: one genuine ask admits).
    topup_floor_freshness: float = 2.9
    topup_floor_uniq_sessions: int = 1
    topup_max_per_run: int = 5
    # Gate-failure retry backoff, in days, indexed by failed_regens (1-based):
    # 1st/2nd failure → retry next day (transient failures like an
    # under-specified citation recover fast), 3rd → 5 days; beyond the list a
    # question is GIVEN UP (no more retries — it stops burning quota). A later
    # source change re-opens it (STALE_UPDATE resets failed_regens).
    topup_retry_cooldown_schedule: List[int] = field(
        default_factory=lambda: [1, 1, 5])
    # intake
    max_new_per_repo_per_run: int = 200
    max_new_global_per_run: int = 2000
    max_merge_prompt_chars: int = 60000
    scan_overlap_hours: int = 48
    recompute_max_rows: int = 50000
    # ranking
    ranking_windows: Dict[str, Dict[str, int]] = field(default_factory=lambda: {
        "7d": {"days": 7, "limit": 5},
        "30d": {"days": 30, "limit": 10},
        "100d": {"days": 100, "limit": 30},
    })
    ranking_include_latent: bool = True
    # page
    min_new_variants_for_rewrite: int = 3
    page_max_age_days: int = 180
    page_min_chars: int = 80
    tombstone_hours: int = 48
    # caps
    max_latent_per_repo: int = 2000
    max_archived_per_repo: int = 5000
    max_clusters_global: int = 50000
    max_fingerprints_per_repo: int = 20000
    max_pending_ledger_per_repo: int = 5000
    # retention
    merge_decisions_days: int = 180
    faq_runs_keep: int = 400
    # ≥ lookback_days: the age TTL never archives a cluster whose asks are
    # still inside the 100d ranking window (numeric caps may still evict
    # weakest-first under overflow).
    latent_ttl_days: int = 100
    archived_ttl_days: int = 365
    variants_per_cluster: int = 100
    intake_ledger_days: int = 100
    vacuum_interval_days: int = 30
    # per-repo lists
    pinned_clusters: List[str] = field(default_factory=list)
    ignored_patterns: List[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Pure functions: normalization, hashing, scoring (design §5)
# ---------------------------------------------------------------------------

_WS_RE = re.compile(r"\s+")


def normalize_question(text: str) -> str:
    """NFC + lowercase + whitespace-collapsed form used for exact matching."""
    return _WS_RE.sub(" ", unicodedata.normalize("NFC", text or "").lower()).strip()


def question_hash(text: str) -> str:
    """FULL sha256 hex of the normalized text (no truncation — Codex B10)."""
    return hashlib.sha256(normalize_question(text).encode("utf-8")).hexdigest()


# CJK unified (+ext A) / kana / Hangul / CJK punctuation / fullwidth forms.
_CJK_RE = re.compile(r"[　-ヿ㐀-䶿一-鿿"
                     r"가-힯豈-﫿＀-￯]")


def _assert_english_display(text: str, what: str) -> None:
    """HARD guard for the English-only archive (codex report-review #6: the
    prompt-level rule alone lets a missing question_en fall back to raw CJK
    text). Raises so the merge decision stays unapplied/pending and is
    re-judged next run instead of poisoning display fields. Hashing/dedup are
    unaffected — they run on the raw text."""
    if text and _CJK_RE.search(text):
        raise ValueError(
            f"English-only archive: {what} contains CJK text — "
            f"question_en missing or invalid: {text[:80]!r}")


def daily_signal(q_count: int, uniq_sessions: int, cfg: FaqConfig) -> float:
    """signal(c,d) = min(q_count, CAP) * 1 + uniq_sessions * WEIGHT.

    The per-day cap plus per-day session dedup (uniq_sessions is already a
    distinct count) means a single agent's retry loop cannot climb the score.
    """
    return float(min(max(q_count, 0), cfg.q_count_cap_per_day)
                 + max(uniq_sessions, 0) * cfg.session_weight)


def decay_weight(age_days: float, half_life_days: int) -> float:
    """0.5 ** (age/half_life); age clamps at 0 (future days count as today)."""
    return 0.5 ** (max(age_days, 0.0) / float(half_life_days))


def freshness_from_signals(
    signals: Iterable[Tuple[str, float]], now: datetime, cfg: FaqConfig,
) -> float:
    """freshness(c) = Σ signal(c,d) * 0.5^(age_days/half_life) over the window.

    `signals` yields (day 'YYYY-MM-DD', signal_value). Days outside
    lookback_days contribute nothing (they should not be stored anyway).
    """
    today = now.date()
    total = 0.0
    for day_str, sig in signals:
        try:
            d = datetime.strptime(day_str, "%Y-%m-%d").date()
        except ValueError:
            continue
        age = (today - d).days
        # Same half-open window as window_sum (codex report-review #1);
        # future-dated days (clock skew) are excluded, not counted at full
        # weight via decay_weight's negative-age clamp.
        if not 0 <= age < cfg.lookback_days:
            continue
        total += sig * decay_weight(float(age), cfg.half_life_days)
    return total


def window_sum(
    signals: Iterable[Tuple[str, float]], now: datetime, window_days: int,
) -> float:
    """ranking(c,w) = plain sum of signal over the last `window_days` (§5)."""
    today = now.date()
    total = 0.0
    for day_str, sig in signals:
        try:
            d = datetime.strptime(day_str, "%Y-%m-%d").date()
        except ValueError:
            continue
        if 0 <= (today - d).days < window_days:
            total += sig
    return total


def retry_cooldown_days(failed_regens: int, cfg: FaqConfig) -> Optional[int]:
    """Days to wait before re-attempting a gate-failed cluster, indexed by
    failed_regens (1-based). Returns None when retries are exhausted (give up).
    failed_regens 0 with a recorded attempt is treated as the first tier."""
    sched = cfg.topup_retry_cooldown_schedule or [1]
    n = max(1, int(failed_regens or 0))
    return sched[n - 1] if n <= len(sched) else None


def in_retry_cooldown(last_gen_attempt_at: Optional[str], failed_regens: int,
                      cfg: FaqConfig, now: datetime) -> bool:
    """True → this cluster must not be (re)admitted yet. No prior attempt →
    never in cooldown; retries exhausted → permanently held until a source
    change resets failed_regens (via STALE_UPDATE)."""
    if not last_gen_attempt_at:
        return False
    days = retry_cooldown_days(failed_regens, cfg)
    if days is None:
        return True                                     # given up
    return last_gen_attempt_at > (now - timedelta(days=days)).isoformat()


def make_cluster_id(repo_key: str, slug: str) -> str:
    """Globally unique cluster id (r2 #B11): '<repo_hash12>-<slug>'."""
    h = hashlib.sha256(repo_key.encode("utf-8")).hexdigest()[:12]
    return f"{h}-{slug}"


_SLUG_RE = re.compile(r"[^a-z0-9-]+")


def make_slug(canonical: str, max_len: int = 60) -> str:
    """Boring filename-safe slug from a canonical question."""
    s = _SLUG_RE.sub("-", normalize_question(canonical)).strip("-")
    s = re.sub(r"-{2,}", "-", s)
    return (s[:max_len].rstrip("-")) or "question"


# ---------------------------------------------------------------------------
# Admission plan (state machine output — design §6 step 5 / §8)
# ---------------------------------------------------------------------------

@dataclass
class AdmissionCandidate:
    cluster_id: str
    route: int                    # 1 = absolute gate, 2 = top-up
    victim_id: Optional[str]      # served cluster to demote iff this one publishes


@dataclass
class StateMachineResult:
    archived: List[str] = field(default_factory=list)
    cap_evicted: List[str] = field(default_factory=list)
    admissions: List[AdmissionCandidate] = field(default_factory=list)


class PublicationConflict(Exception):
    """The admission plan went stale between planning and publication (S1R #2):
    capacity gone, victim no longer evictable, or cluster state changed. The
    caller skips this candidate; the next nightly run re-plans from fresh state.
    """


class FAQStore:
    """Async facade over the sync sqlite core (same shape as JobStore)."""

    # Columns added after a table first shipped: CREATE TABLE IF NOT EXISTS
    # alone never retrofits them (S4R #3) — a dev/test DB created by an
    # earlier build would fail with "no such column". Idempotent ALTERs.
    _MIGRATIONS = (
        ("clusters", "cited_files", "TEXT NOT NULL DEFAULT '[]'"),
        ("clusters", "last_gen_attempt_at", "TEXT"),
        ("clusters", "no_grace", "INTEGER NOT NULL DEFAULT 0"),
        ("clusters", "page_content_hash", "TEXT"),
        ("clusters", "pending_conflict_ids", "TEXT NOT NULL DEFAULT '[]'"),
        ("clusters", "failed_regens", "INTEGER NOT NULL DEFAULT 0"),
        ("clusters", "regen_reasons", "TEXT NOT NULL DEFAULT '[]'"),
        ("intake_ledger", "note", "TEXT"),
        ("merge_decisions", "repo_key", "TEXT NOT NULL DEFAULT ''"),
    )

    def __init__(self, db_path: Optional[str] = None):
        self._db_path = db_path or faq_db_path()
        os.makedirs(os.path.dirname(self._db_path) or ".", exist_ok=True)
        conn = _connect(self._db_path)
        try:
            conn.executescript(SCHEMA)
            for table, col, decl in self._MIGRATIONS:
                have = {r[1] for r in conn.execute(
                    f"PRAGMA table_info({table})").fetchall()}
                if col not in have:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
                    logger.info("faq.db migration: %s.%s added", table, col)
            # FK hygiene sweep (LIFE P2 finding): an out-of-band writer
            # without PRAGMA foreign_keys=ON can leave variants/daily_signals
            # rows pointing at deleted clusters. Such orphans then re-match
            # old analytics events every night and recompute's signal INSERT
            # hits 'FOREIGN KEY constraint failed' — a self-sustaining
            # per-repo failure. Idempotent repair at every store init.
            for table in ("variants", "daily_signals"):
                cur = conn.execute(
                    f"DELETE FROM {table} WHERE cluster_id NOT IN"
                    f" (SELECT id FROM clusters)")
                if cur.rowcount:
                    logger.warning("faq.db FK hygiene: removed %d orphan"
                                   " %s row(s)", cur.rowcount, table)
            conn.commit()
        finally:
            conn.close()

    # -- infrastructure ----------------------------------------------------

    async def _run(self, fn, *args, **kwargs):
        return await asyncio.to_thread(fn, *args, **kwargs)

    def _conn(self) -> sqlite3.Connection:
        return _connect(self._db_path)

    # =======================================================================
    # Variants / clusters (intake + merge surface)
    # =======================================================================

    def _lookup_variant_sync(self, repo_key: str, text_hash: str) -> Optional[sqlite3.Row]:
        conn = self._conn()
        try:
            return conn.execute(
                "SELECT v.*, c.status AS cluster_status FROM variants v "
                "JOIN clusters c ON c.id = v.cluster_id "
                "WHERE v.repo_key = ? AND v.text_hash = ?",
                (repo_key, text_hash)).fetchone()
        finally:
            conn.close()

    async def lookup_variant(self, repo_key: str, text_hash: str):
        return await self._run(self._lookup_variant_sync, repo_key, text_hash)

    def _bump_variant_sync(self, repo_key: str, text_hash: str, *,
                           event_id: str, run_id: str, now_iso: str,
                           norm_text: str, question: str) -> Optional[str]:
        """Exact-fingerprint hit: count++/last_seen AND flip the ledger row to
        done — in ONE transaction (§6 step 1). An archived hit revives the
        cluster to latent. Returns the cluster_id affected (None = no variant).

        CLAIM-FIRST (S2R #2): the ledger flip runs before the effect, and the
        effect is applied only when the flip actually claimed the pending row
        (rowcount == 1). Two overlapping prechecks reading the same pending row
        therefore cannot both increment — the loser's UPDATE matches zero rows
        and its transaction becomes a no-op that still reports the owner.
        """
        conn = self._conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT v.cluster_id, c.status, c.slug, c.repo_key AS crk "
                "FROM variants v "
                "JOIN clusters c ON c.id = v.cluster_id "
                "WHERE v.repo_key = ? AND v.text_hash = ?",
                (repo_key, text_hash)).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                return None
            if event_id:
                claimed = conn.execute(
                    "UPDATE intake_ledger SET status = 'done', done_run_id = ? "
                    "WHERE event_id = ? AND status = 'pending'",
                    (run_id, event_id)).rowcount
                if claimed == 0:
                    # Already consumed by an earlier/concurrent pass: report the
                    # owner but apply no effect (idempotent replay).
                    conn.execute("COMMIT")
                    return row["cluster_id"]
            conn.execute(
                "UPDATE variants SET count = count + 1, last_seen = ?, "
                # revival un-slims: restore text if it was dropped at archival
                "norm_text = COALESCE(norm_text, ?), question = COALESCE(question, ?) "
                "WHERE repo_key = ? AND text_hash = ?",
                (now_iso, norm_text, question, repo_key, text_hash))
            if row["status"] == "archived":
                conn.execute(
                    "UPDATE clusters SET status = 'latent', last_seen = ?, "
                    "updated_at = ? WHERE id = ?",
                    (now_iso, now_iso, row["cluster_id"]))
                # Revival cancels any tombstone on its page path in the SAME
                # transaction (§6 step 1; S1R #5).
                conn.execute(
                    "DELETE FROM tombstones WHERE repo_key = ? AND page_path = ?",
                    (row["crk"], f"modules/prelude-faq/pages/{row['slug']}.md"))
            else:
                conn.execute(
                    "UPDATE clusters SET last_seen = ?, updated_at = ? WHERE id = ?",
                    (now_iso, now_iso, row["cluster_id"]))
            conn.execute("COMMIT")
            return row["cluster_id"]
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise
        finally:
            conn.close()

    async def bump_variant(self, repo_key: str, text_hash: str, **kw):
        return await self._run(
            lambda: self._bump_variant_sync(repo_key, text_hash, **kw))

    @staticmethod
    def _finish_intake_txn(conn: sqlite3.Connection, *, event_id: Optional[str],
                           run_id: str,
                           decision: Optional[Tuple[str, str, int]]) -> None:
        """Shared tail of every merge-effect transaction (S1R #1): the ledger
        pending→done flip AND the decision applied=1 commit WITH the effect."""
        if event_id:
            conn.execute(
                "UPDATE intake_ledger SET status = 'done', done_run_id = ?"
                " WHERE event_id = ? AND status = 'pending'",
                (run_id, event_id))
        if decision is not None:
            conn.execute(
                "UPDATE merge_decisions SET applied = 1"
                " WHERE run_id = ? AND repo_key = ? AND seq = ?", decision)

    def _hash_owner(self, conn: sqlite3.Connection, repo_key: str,
                    text_hash: str) -> Optional[sqlite3.Row]:
        return conn.execute(
            "SELECT cluster_id FROM variants WHERE repo_key = ? AND text_hash = ?",
            (repo_key, text_hash)).fetchone()

    def _create_cluster_sync(
        self, repo_key: str, canonical: str, *,
        question: str, event_id: Optional[str], run_id: str, now_iso: str,
        relevant_pages: Optional[List[Dict[str, Any]]] = None,
        pinned_slugs: Sequence[str] = (),
        decision: Optional[Tuple[str, str, int]] = None,
        display_question: Optional[str] = None,
    ) -> str:
        """Create a latent cluster + its first variant + ledger flip + decision
        applied — ONE transaction. Slug collisions get a numeric suffix. Pins
        from per-repo config seed ONCE, at creation (§3.7).

        Fingerprint-ownership guard (S1R #4): if the question's hash already
        maps to a cluster in this repo (stale/duplicate decision, concurrent
        apply), NO orphan cluster is created — the effect is applied to the
        existing owner and its id is returned.
        """
        norm = normalize_question(question)
        th = question_hash(question)
        shown = display_question or question   # English-only archive display
        _assert_english_display(canonical, "canonical")
        _assert_english_display(shown, "variant display")
        base_slug = make_slug(canonical)
        conn = self._conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            owner = self._hash_owner(conn, repo_key, th)
            if owner is not None:
                conn.execute(
                    "UPDATE variants SET count = count + 1, last_seen = ?"
                    " WHERE repo_key = ? AND text_hash = ?",
                    (now_iso, repo_key, th))
                conn.execute(
                    "UPDATE clusters SET last_seen = ?, updated_at = ? WHERE id = ?",
                    (now_iso, now_iso, owner["cluster_id"]))
                self._finish_intake_txn(conn, event_id=event_id, run_id=run_id,
                                        decision=decision)
                conn.execute("COMMIT")
                logger.info("faq create_cluster: hash already owned by %s — "
                            "attached instead", owner["cluster_id"])
                return owner["cluster_id"]
            slug = base_slug
            n = 2
            while conn.execute(
                    "SELECT 1 FROM clusters WHERE repo_key = ? AND slug = ?",
                    (repo_key, slug)).fetchone():
                slug = f"{base_slug}-{n}"
                n += 1
            cid = make_cluster_id(repo_key, slug)
            pinned = 1 if slug in pinned_slugs or base_slug in pinned_slugs else 0
            conn.execute(
                "INSERT INTO clusters (id, repo_key, slug, canonical, status, pinned,"
                " relevant_pages, first_seen, last_seen, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, 'latent', ?, ?, ?, ?, ?, ?)",
                (cid, repo_key, slug, canonical, pinned,
                 json.dumps(relevant_pages or []), now_iso, now_iso, now_iso, now_iso))
            conn.execute(
                "INSERT INTO variants (repo_key, text_hash, norm_text,"
                " cluster_id, question, count, first_seen, last_seen)"
                " VALUES (?, ?, ?, ?, ?, 1, ?, ?)",
                (repo_key, th, norm, cid, shown, now_iso, now_iso))
            self._finish_intake_txn(conn, event_id=event_id, run_id=run_id,
                                    decision=decision)
            conn.execute("COMMIT")
            return cid
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise
        finally:
            conn.close()

    async def create_cluster(self, repo_key: str, canonical: str, **kw) -> str:
        return await self._run(
            lambda: self._create_cluster_sync(repo_key, canonical, **kw))

    def _attach_variant_sync(self, cluster_id: str, repo_key: str, question: str,
                             *, event_id: Optional[str], run_id: str,
                             now_iso: str,
                             decision: Optional[Tuple[str, str, int]] = None,
                             display_question: Optional[str] = None) -> str:
        """Merge decision: attach a phrasing to a cluster + ledger flip +
        decision applied — ONE transaction (S1R #1).

        Fingerprint-ownership guard (S1R #4): the (repo, hash) mapping is
        authoritative — if the hash already belongs to a DIFFERENT cluster, the
        effect goes to that owner (logged), never split across two clusters.
        Returns the cluster id that actually received the variant.
        """
        norm = normalize_question(question)
        th = question_hash(question)
        conn = self._conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            owner = self._hash_owner(conn, repo_key, th)
            target = cluster_id
            if owner is not None and owner["cluster_id"] != cluster_id:
                logger.info("faq attach_variant: hash owned by %s, not %s — "
                            "applying to owner", owner["cluster_id"], cluster_id)
                target = owner["cluster_id"]
            shown = display_question or question
            _assert_english_display(shown, "variant display")
            conn.execute(
                "INSERT INTO variants (repo_key, text_hash, norm_text, cluster_id,"
                " question, count, first_seen, last_seen)"
                " VALUES (?, ?, ?, ?, ?, 1, ?, ?)"
                " ON CONFLICT(repo_key, text_hash) DO UPDATE SET"
                " count = count + 1, last_seen = excluded.last_seen",
                (repo_key, th, norm, target, shown, now_iso, now_iso))
            conn.execute(
                "UPDATE clusters SET last_seen = ?, updated_at = ? WHERE id = ?",
                (now_iso, now_iso, target))
            self._finish_intake_txn(conn, event_id=event_id, run_id=run_id,
                                    decision=decision)
            conn.execute("COMMIT")
            return target
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise
        finally:
            conn.close()

    async def attach_variant(self, cluster_id: str, repo_key: str,
                             question: str, **kw) -> str:
        return await self._run(
            lambda: self._attach_variant_sync(cluster_id, repo_key, question, **kw))

    def _get_cluster_sync(self, cluster_id: str) -> Optional[sqlite3.Row]:
        conn = self._conn()
        try:
            return conn.execute(
                "SELECT * FROM clusters WHERE id = ?", (cluster_id,)).fetchone()
        finally:
            conn.close()

    async def get_cluster(self, cluster_id: str):
        return await self._run(self._get_cluster_sync, cluster_id)

    def _list_clusters_sync(self, repo_key: str,
                            status: Optional[str] = None) -> List[sqlite3.Row]:
        conn = self._conn()
        try:
            if status:
                return conn.execute(
                    "SELECT * FROM clusters WHERE repo_key = ? AND status = ?"
                    " ORDER BY freshness DESC, last_seen DESC",
                    (repo_key, status)).fetchall()
            return conn.execute(
                "SELECT * FROM clusters WHERE repo_key = ?"
                " ORDER BY freshness DESC, last_seen DESC", (repo_key,)).fetchall()
        finally:
            conn.close()

    async def list_clusters(self, repo_key: str, status: Optional[str] = None):
        return await self._run(self._list_clusters_sync, repo_key, status)

    def _list_served_recent_sync(self, limit: int) -> List[sqlite3.Row]:
        """CROSS-repo served clusters by last occurrence — the Home page's
        "Recent questions" feed (U16). Genuinely recency-ordered (last_seen),
        unlike the score-ordered per-window rankings; served-only so every
        row has a published, source-verified answer page."""
        conn = self._conn()
        try:
            return conn.execute(
                "SELECT repo_key, canonical, slug, last_seen FROM clusters"
                " WHERE status = 'served'"
                " ORDER BY last_seen DESC, id LIMIT ?",
                (max(1, min(int(limit), 20)),)).fetchall()
        finally:
            conn.close()

    async def list_served_recent(self, limit: int = 5):
        return await self._run(self._list_served_recent_sync, limit)

    # =======================================================================
    # Scores (design §5) — recompute caches from daily_signals
    # =======================================================================

    def _replace_signals_and_rescore_sync(
        self, repo_key: str, rows: Sequence[Tuple[str, str, int, int]],
        uniq_sessions_by_cluster: Dict[str, int],
        cfg: FaqConfig, now: datetime,
    ) -> None:
        """DELETE + rebuild this repo's daily_signals, then refresh every
        cluster's freshness / uniq_sessions_100d / window scores + ranks — ONE
        transaction per repo (Codex B7). `rows` = (cluster_id, day, q_count,
        uniq_sessions). `uniq_sessions_by_cluster` is the TRUE distinct-session
        count over the window, computed by the caller from the raw analytics
        rows — per-day distinct counts cannot be summed without double-counting
        a session that spans days, so the store does not try."""
        conn = self._conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "DELETE FROM daily_signals WHERE cluster_id IN"
                " (SELECT id FROM clusters WHERE repo_key = ?)", (repo_key,))
            conn.executemany(
                "INSERT OR REPLACE INTO daily_signals"
                " (cluster_id, day, q_count, uniq_sessions) VALUES (?, ?, ?, ?)",
                rows)
            # Pull back per-cluster series and recompute score caches.
            per_cluster: Dict[str, List[Tuple[str, float, int]]] = {}
            for r in conn.execute(
                    "SELECT ds.cluster_id, ds.day, ds.q_count, ds.uniq_sessions"
                    " FROM daily_signals ds JOIN clusters c ON c.id = ds.cluster_id"
                    " WHERE c.repo_key = ?", (repo_key,)).fetchall():
                sig = daily_signal(r["q_count"], r["uniq_sessions"], cfg)
                per_cluster.setdefault(r["cluster_id"], []).append(
                    (r["day"], sig, r["uniq_sessions"]))
            now_iso = now.isoformat()
            all_ids = [r["id"] for r in conn.execute(
                "SELECT id FROM clusters WHERE repo_key = ? AND status != 'archived'",
                (repo_key,)).fetchall()]
            windows = {k: v["days"] for k, v in cfg.ranking_windows.items()}
            scored: Dict[str, Dict[str, float]] = {}
            for cid in all_ids:
                series = [(d, s) for d, s, _u in per_cluster.get(cid, [])]
                fresh = freshness_from_signals(series, now, cfg)
                uniq_100 = int(uniq_sessions_by_cluster.get(cid, 0))
                s7 = window_sum(series, now, windows.get("7d", 7))
                s30 = window_sum(series, now, windows.get("30d", 30))
                s100 = window_sum(series, now, windows.get("100d", 100))
                scored[cid] = {"f": fresh, "u": uniq_100,
                               "7": s7, "30": s30, "100": s100}
            # Ranks: 1-based position within each window, by score desc.
            ranks: Dict[str, Dict[str, Optional[int]]] = {c: {} for c in scored}
            for wk in ("7", "30", "100"):
                ordered = sorted(
                    (c for c in scored if scored[c][wk] > 0),
                    key=lambda c: (-scored[c][wk], c))
                for pos, c in enumerate(ordered, start=1):
                    ranks[c][wk] = pos
            for cid, s in scored.items():
                conn.execute(
                    "UPDATE clusters SET freshness = ?, uniq_sessions_100d = ?,"
                    " score_7d = ?, score_30d = ?, score_100d = ?,"
                    " rank_7d = ?, rank_30d = ?, rank_100d = ?, updated_at = ?"
                    " WHERE id = ?",
                    (s["f"], s["u"], s["7"], s["30"], s["100"],
                     ranks[cid].get("7"), ranks[cid].get("30"),
                     ranks[cid].get("100"), now_iso, cid))
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise
        finally:
            conn.close()

    async def replace_signals_and_rescore(self, repo_key: str, rows,
                                          uniq_sessions_by_cluster, cfg, now):
        return await self._run(
            self._replace_signals_and_rescore_sync, repo_key, rows,
            uniq_sessions_by_cluster, cfg, now)

    # =======================================================================
    # State machine (design §6 step 5 / §8) — archival, caps, admission plan
    # =======================================================================

    def _run_state_machine_sync(self, repo_key: str, cfg: FaqConfig,
                                now: datetime) -> StateMachineResult:
        res = StateMachineResult()
        now_iso = now.isoformat()
        conn = self._conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            # 1) latent cold → archived (slim: drop signal rows + variant TEXT,
            #    keep the hash→cluster mapping rows for revival — r2 #B12).
            cold_cutoff = (now - timedelta(days=cfg.latent_ttl_days)).isoformat()
            cold = conn.execute(
                "SELECT id FROM clusters WHERE repo_key = ? AND status = 'latent'"
                " AND last_seen <= ? AND freshness < ?",
                (repo_key, cold_cutoff, cfg.min_freshness)).fetchall()
            for r in cold:
                self._archive_slim(conn, r["id"], now_iso)
                res.archived.append(r["id"])
            # 2) archived cold → physically deleted (cascades take variants +
            #    signals with it).
            dead_cutoff = (now - timedelta(days=cfg.archived_ttl_days)).isoformat()
            conn.execute(
                "DELETE FROM clusters WHERE repo_key = ? AND status = 'archived'"
                " AND last_seen <= ?", (repo_key, dead_cutoff))
            # 3) numeric caps (weakest-first for latent, oldest for archived).
            for status, cap, order in (
                    ("latent", cfg.max_latent_per_repo, "freshness ASC, last_seen ASC"),
                    ("archived", cfg.max_archived_per_repo, "last_seen ASC")):
                over = conn.execute(
                    f"SELECT id FROM clusters WHERE repo_key = ? AND status = ?"
                    f" ORDER BY {order} LIMIT max(0,"
                    f" (SELECT COUNT(*) FROM clusters WHERE repo_key = ? AND status = ?)"
                    f" - ?)", (repo_key, status, repo_key, status, cap)).fetchall()
                for r in over:
                    if status == "latent":
                        self._archive_slim(conn, r["id"], now_iso)
                        res.cap_evicted.append(r["id"])
                    else:
                        conn.execute("DELETE FROM clusters WHERE id = ?", (r["id"],))
                        res.cap_evicted.append(r["id"])
            # 3b) served over the (possibly lowered) cap → demote weakest
            #     evictable members until at/below limit (E2E D3.4: a resized
            #     cache must shrink; pinned/grace members are not evictable, so
            #     a fully-protected overage persists — logged).
            over = conn.execute(
                "SELECT * FROM clusters WHERE repo_key = ? AND status = 'served'"
                " AND pinned = 0 AND (grace_until IS NULL OR grace_until <= ?)"
                " ORDER BY freshness ASC, last_seen ASC",
                (repo_key, now_iso)).fetchall()
            n_served = conn.execute(
                "SELECT COUNT(*) AS n FROM clusters WHERE repo_key = ?"
                " AND status = 'served'", (repo_key,)).fetchone()["n"]
            excess = n_served - cfg.served_limit
            for r in over[:max(0, excess)]:
                conn.execute(
                    "UPDATE clusters SET status = 'latent', grace_until = NULL,"
                    " no_grace = 0, updated_at = ? WHERE id = ?",
                    (now_iso, r["id"]))
                delete_after = (now + timedelta(
                    hours=cfg.tombstone_hours)).isoformat()
                conn.execute(
                    "INSERT OR REPLACE INTO tombstones"
                    " (repo_key, page_path, created_at, delete_after)"
                    " VALUES (?, ?, ?, ?)",
                    (repo_key, f"modules/prelude-faq/pages/{r['slug']}.md",
                     now_iso, delete_after))
                res.cap_evicted.append(r["id"])
            if excess > len(over):
                logger.warning("faq: %s served overage %d not fully shrinkable"
                               " (pinned/grace)", repo_key, excess - len(over))
            # 4) expire grace windows.
            conn.execute(
                "UPDATE clusters SET grace_until = NULL"
                " WHERE repo_key = ? AND grace_until IS NOT NULL AND grace_until <= ?",
                (repo_key, now_iso))
            # 5) admission plan (NO mutation — commit happens at publication).
            served = conn.execute(
                "SELECT * FROM clusters WHERE repo_key = ? AND status = 'served'"
                " ORDER BY freshness ASC", (repo_key,)).fetchall()
            latent = conn.execute(
                "SELECT * FROM clusters WHERE repo_key = ? AND status = 'latent'"
                " ORDER BY freshness DESC, uniq_sessions_100d DESC, last_seen DESC",
                (repo_key,)).fetchall()
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise
        finally:
            conn.close()

        res.admissions = self._plan_admissions(served, latent, cfg, now)
        return res

    @staticmethod
    def _archive_slim(conn: sqlite3.Connection, cluster_id: str,
                      now_iso: str) -> None:
        """archived + slimmed in one place: signals deleted, variant text
        nulled, mapping rows retained (revival), status flipped."""
        conn.execute("DELETE FROM daily_signals WHERE cluster_id = ?", (cluster_id,))
        conn.execute(
            "UPDATE variants SET norm_text = NULL, question = NULL"
            " WHERE cluster_id = ?", (cluster_id,))
        conn.execute(
            "UPDATE clusters SET status = 'archived', updated_at = ? WHERE id = ?",
            (now_iso, cluster_id))

    def _plan_admissions(self, served: List[sqlite3.Row],
                         latent: List[sqlite3.Row], cfg: FaqConfig,
                         now: datetime) -> List[AdmissionCandidate]:
        """Two-route admission plan (§8). Pure: no DB mutation here."""
        now_iso = now.isoformat()
        plan: List[AdmissionCandidate] = []
        served_count = len(served)
        # Evictable victims, weakest first: not pinned, not in a LIVE grace
        # window (no_grace promotions have none by construction).
        victims = [r for r in served
                   if not r["pinned"]
                   and not (r["grace_until"] and r["grace_until"] > now_iso)]
        used_victims: set = set()

        # Route 1 — absolute gate. The failed-gen cooldown applies here too
        # (LIFE finding: hot-but-unanswerable questions retried the gate every
        # run — attempt 9 observed — burning 2 LLM calls each; topup already
        # had the cooldown, Route 1 lacked it). Backoff is now tiered by
        # failed_regens (see in_retry_cooldown).
        route1 = [r for r in latent
                  if r["freshness"] >= cfg.min_freshness
                  and r["uniq_sessions_100d"] >= cfg.min_uniq_sessions
                  and not in_retry_cooldown(
                      r["last_gen_attempt_at"], r["failed_regens"], cfg, now)]
        free = cfg.served_limit - served_count
        for r in route1:
            if free > 0:
                plan.append(AdmissionCandidate(r["id"], 1, None))
                free -= 1
                continue
            # Full: contest the weakest evictable member (dual margin).
            victim = next((v for v in victims if v["id"] not in used_victims), None)
            if victim is None:
                continue  # all grace/pinned → candidate stays latent (tested)
            if (r["freshness"] >= victim["freshness"] * cfg.admission_margin_ratio
                    and r["freshness"] >= victim["freshness"] + cfg.admission_margin_abs):
                used_victims.add(victim["id"])
                plan.append(AdmissionCandidate(r["id"], 1, victim["id"]))
        # Route 2 — relative top-up: free slots only, floor + cooldown, no
        # eviction ever.
        if cfg.topup_enabled and free > 0:
            planned = {c.cluster_id for c in plan}
            topup_left = cfg.topup_max_per_run
            for r in latent:
                if free <= 0 or topup_left <= 0:
                    break
                if r["id"] in planned:
                    continue
                if r["freshness"] < cfg.topup_floor_freshness:
                    continue
                if r["uniq_sessions_100d"] < cfg.topup_floor_uniq_sessions:
                    continue
                if in_retry_cooldown(r["last_gen_attempt_at"],
                                     r["failed_regens"], cfg, now):
                    continue  # tiered failed-top-up cooldown (r4 #6)
                plan.append(AdmissionCandidate(r["id"], 2, None))
                free -= 1
                topup_left -= 1
        # Bound the whole plan by the nightly page budget; Route-1 first.
        return plan[:cfg.max_page_updates_per_run]

    async def run_state_machine(self, repo_key: str, cfg: FaqConfig,
                                now: Optional[datetime] = None) -> StateMachineResult:
        return await self._run(
            self._run_state_machine_sync, repo_key, cfg, now or utc_now())

    # =======================================================================
    # Publication transitions (called AFTER the citation gate passed — §6/§8)
    # =======================================================================

    def _commit_publication_sync(
        self, cluster_id: str, *, route: int, victim_id: Optional[str],
        page_content_hash: str, wiki_commit: str,
        cited_files: List[str], variants_count: int,
        answer_source: str,
        cleared_reasons: Sequence[str], cfg: FaqConfig, now: datetime,
        cleared_conflict_ids: Sequence[int] = (),
    ) -> None:
        """The single faq.db transaction of the staged-publication protocol
        (§6 step 6.2): promote/refresh + demote victim + tombstone bookkeeping
        + metadata + compare-and-clear regen reasons.

        REVALIDATES the admission plan inside the transaction (S1R #2): the
        plan was computed earlier from a snapshot; capacity and victim
        eligibility are re-checked here, and a stale plan raises
        PublicationConflict (caller skips; next run re-plans)."""
        now_iso = now.isoformat()
        conn = self._conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM clusters WHERE id = ?",
                               (cluster_id,)).fetchone()
            if row is None:
                raise ValueError(f"unknown cluster {cluster_id}")
            if row["status"] == "archived":
                raise PublicationConflict(f"{cluster_id} archived since planning")
            victim_row = None
            if victim_id:
                victim_row = conn.execute(
                    "SELECT * FROM clusters WHERE id = ?", (victim_id,)).fetchone()
                if (victim_row is None or victim_row["status"] != "served"
                        or victim_row["pinned"]
                        or (victim_row["grace_until"]
                            and victim_row["grace_until"] > now_iso)):
                    raise PublicationConflict(
                        f"victim {victim_id} no longer evictable")
            if row["status"] != "served" and victim_id is None:
                served_now = conn.execute(
                    "SELECT COUNT(*) AS n FROM clusters"
                    " WHERE repo_key = ? AND status = 'served'",
                    (row["repo_key"],)).fetchone()["n"]
                if served_now >= cfg.served_limit:
                    raise PublicationConflict(
                        f"served set full ({served_now}) for {row['repo_key']}")
            grace_until = None
            no_grace = 1 if route == 2 else 0
            if row["status"] != "served" and route == 1:
                grace_until = (now + timedelta(days=cfg.grace_days)).isoformat()
            # compare-and-clear: remove only reasons captured at generation
            # start; reasons added mid-generation survive (r2 #10). Same for
            # resolved conflict ids (S1R #10 — cleared AFTER jobs.db resolution,
            # ordering per §6).
            current = set(json.loads(row["regen_reasons"] or "[]"))
            remaining = set(current) - set(cleared_reasons)
            cur_cids = json.loads(row["pending_conflict_ids"] or "[]")
            remaining_cids = [c for c in cur_cids
                              if c not in set(cleared_conflict_ids)]
            # HR sweep critical #2: a conflict that ARRIVED DURING generation
            # shares the string reason 'conflict' with the one this page fixed.
            # If any conflict id remains pending, the reason must survive the
            # compare-and-clear — otherwise the finalize sweep would resolve
            # the newcomer against a page generated before it was reported.
            if remaining_cids:
                remaining.add("conflict")
            remaining = sorted(remaining)
            conn.execute(
                "UPDATE clusters SET status = 'served',"
                " grace_until = COALESCE(?, grace_until), no_grace = ?,"
                " page_content_hash = ?, page_written_at = ?,"
                " wiki_commit_at_write = ?, cited_files = ?,"
                " variants_at_write = ?, answer_source = ?, failed_regens = 0,"
                " last_gen_attempt_at = ?, regen_reasons = ?,"
                " pending_conflict_ids = ?, updated_at = ?"
                " WHERE id = ?",
                (grace_until, no_grace, page_content_hash, now_iso, wiki_commit,
                 json.dumps(cited_files), variants_count, answer_source,
                 now_iso, json.dumps(remaining), json.dumps(remaining_cids),
                 now_iso, cluster_id))
            # Publishing this path cancels any tombstone on it (r3 #4).
            page_rel = f"modules/prelude-faq/pages/{row['slug']}.md"
            conn.execute("DELETE FROM tombstones WHERE repo_key = ? AND page_path = ?",
                         (row["repo_key"], page_rel))
            if victim_row is not None:
                # Victim page path is DERIVED from the victim row, never
                # caller-optional (S1R #6): an eviction without its tombstone
                # cannot happen.
                delete_after = (now + timedelta(hours=cfg.tombstone_hours)).isoformat()
                conn.execute(
                    "UPDATE clusters SET status = 'latent', grace_until = NULL,"
                    " no_grace = 0, updated_at = ? WHERE id = ?",
                    (now_iso, victim_id))
                conn.execute(
                    "INSERT OR REPLACE INTO tombstones"
                    " (repo_key, page_path, created_at, delete_after)"
                    " VALUES (?, ?, ?, ?)",
                    (victim_row["repo_key"],
                     f"modules/prelude-faq/pages/{victim_row['slug']}.md",
                     now_iso, delete_after))
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise
        finally:
            conn.close()

    async def commit_publication(self, cluster_id: str, **kw) -> None:
        return await self._run(
            lambda: self._commit_publication_sync(cluster_id, **kw))

    def _record_failed_gen_sync(self, cluster_id: str, now: datetime) -> int:
        """Gate failure: keep everything, bump failed_regens, stamp the attempt
        (top-up cooldown). Returns the new failed_regens count."""
        now_iso = now.isoformat()
        conn = self._conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE clusters SET failed_regens = failed_regens + 1,"
                " last_gen_attempt_at = ?, answer_source = 'failed',"
                " updated_at = ? WHERE id = ?", (now_iso, now_iso, cluster_id))
            n = conn.execute("SELECT failed_regens FROM clusters WHERE id = ?",
                             (cluster_id,)).fetchone()
            conn.execute("COMMIT")
            return int(n["failed_regens"]) if n else 0
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise
        finally:
            conn.close()

    async def record_failed_gen(self, cluster_id: str,
                                now: Optional[datetime] = None) -> int:
        return await self._run(
            self._record_failed_gen_sync, cluster_id, now or utc_now())

    def _demote_cluster_sync(self, cluster_id: str, cfg: FaqConfig,
                             now: datetime) -> None:
        """served → latent + tombstone its page (manifest removal is the
        renderer's job; physical deletion is the tombstone's)."""
        now_iso = now.isoformat()
        conn = self._conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT repo_key, slug, status FROM clusters WHERE id = ?",
                (cluster_id,)).fetchone()
            if row and row["status"] == "served":
                conn.execute(
                    "UPDATE clusters SET status = 'latent', grace_until = NULL,"
                    " no_grace = 0, updated_at = ? WHERE id = ?",
                    (now_iso, cluster_id))
                delete_after = (now + timedelta(hours=cfg.tombstone_hours)).isoformat()
                conn.execute(
                    "INSERT OR REPLACE INTO tombstones"
                    " (repo_key, page_path, created_at, delete_after)"
                    " VALUES (?, ?, ?, ?)",
                    (row["repo_key"], f"modules/prelude-faq/pages/{row['slug']}.md",
                     now_iso, delete_after))
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise
        finally:
            conn.close()

    async def demote_cluster(self, cluster_id: str, cfg: FaqConfig,
                             now: Optional[datetime] = None) -> None:
        return await self._run(
            self._demote_cluster_sync, cluster_id, cfg, now or utc_now())

    # =======================================================================
    # Regen flags (cross-job channel — §11), pins, repo flags, tombstones
    # =======================================================================

    def _add_regen_reason_sync(self, cluster_id: str, reason: str,
                               conflict_id: Optional[int], now_iso: str) -> None:
        conn = self._conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT regen_reasons, pending_conflict_ids FROM clusters"
                " WHERE id = ?", (cluster_id,)).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                return
            reasons = set(json.loads(row["regen_reasons"] or "[]"))
            reasons.add(reason)
            cids = json.loads(row["pending_conflict_ids"] or "[]")
            if conflict_id is not None and conflict_id not in cids:
                cids.append(conflict_id)
            conn.execute(
                "UPDATE clusters SET regen_reasons = ?, pending_conflict_ids = ?,"
                " updated_at = ? WHERE id = ?",
                (json.dumps(sorted(reasons)), json.dumps(cids), now_iso, cluster_id))
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise
        finally:
            conn.close()

    async def add_regen_reason(self, cluster_id: str, reason: str,
                               conflict_id: Optional[int] = None) -> None:
        return await self._run(self._add_regen_reason_sync, cluster_id, reason,
                               conflict_id, utc_now_iso())

    def _clear_regen_reasons_sync(self, cluster_id: str,
                                  reasons: Sequence[str], now_iso: str) -> None:
        """Compare-and-clear NON-conflict regen reasons (S5R #5): a
        non-conflict rewrite that keeps failing stops retrying until a NEW
        trigger arrives — without touching pending conflicts or the page."""
        conn = self._conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT regen_reasons FROM clusters WHERE id = ?",
                (cluster_id,)).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                return
            remaining = sorted(set(json.loads(row["regen_reasons"] or "[]"))
                               - set(reasons))
            conn.execute(
                "UPDATE clusters SET regen_reasons = ?, updated_at = ?"
                " WHERE id = ?", (json.dumps(remaining), now_iso, cluster_id))
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise
        finally:
            conn.close()

    async def clear_regen_reasons(self, cluster_id: str,
                                  reasons: Sequence[str]) -> None:
        return await self._run(self._clear_regen_reasons_sync, cluster_id,
                               reasons, utc_now_iso())

    def _clear_conflict_state_sync(self, cluster_id: str,
                                   conflict_ids: Sequence[int],
                                   clear_reason: bool, now_iso: str) -> None:
        """Compare-and-clear resolved conflict ids (+ optionally the 'conflict'
        regen reason) — the S1R #10 primitive for the dismissal path, where no
        publication transaction runs. Called AFTER jobs.db resolution (§6
        ordering: resolve-first, idempotent-retry)."""
        conn = self._conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT regen_reasons, pending_conflict_ids FROM clusters"
                " WHERE id = ?", (cluster_id,)).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                return
            cids = [c for c in json.loads(row["pending_conflict_ids"] or "[]")
                    if c not in set(conflict_ids)]
            reasons = set(json.loads(row["regen_reasons"] or "[]"))
            if clear_reason and not cids:
                reasons.discard("conflict")
            conn.execute(
                "UPDATE clusters SET pending_conflict_ids = ?, regen_reasons = ?,"
                " updated_at = ? WHERE id = ?",
                (json.dumps(cids), json.dumps(sorted(reasons)), now_iso,
                 cluster_id))
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise
        finally:
            conn.close()

    async def clear_conflict_state(self, cluster_id: str,
                                   conflict_ids: Sequence[int],
                                   clear_reason: bool = True) -> None:
        return await self._run(self._clear_conflict_state_sync, cluster_id,
                               conflict_ids, clear_reason,
                               utc_now_iso())

    def _flag_citing_clusters_sync(self, repo_key: str,
                                   changed_files: Sequence[str],
                                   reason: str, now_iso: str) -> int:
        """STALE_UPDATE hook (§11, source-only rule): flag served clusters
        whose gate-validated SOURCE citations intersect the actually-changed
        file paths. FAQ pages never depend on wiki pages, so refresh triggers
        key on source files. Returns flagged count."""
        changed = set(changed_files)
        if not changed:
            return 0
        flagged = 0
        conn = self._conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            for row in conn.execute(
                    "SELECT id, cited_files, regen_reasons FROM clusters"
                    " WHERE repo_key = ? AND status = 'served'", (repo_key,)):
                cited = set(json.loads(row["cited_files"] or "[]"))
                if not (cited & changed):
                    continue
                reasons = set(json.loads(row["regen_reasons"] or "[]"))
                if reason not in reasons:
                    reasons.add(reason)
                    conn.execute(
                        "UPDATE clusters SET regen_reasons = ?, updated_at = ?"
                        " WHERE id = ?",
                        (json.dumps(sorted(reasons)), now_iso, row["id"]))
                flagged += 1
            conn.execute("COMMIT")
            return flagged
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise
        finally:
            conn.close()

    async def flag_citing_clusters(self, repo_key: str,
                                   changed_files: Sequence[str],
                                   reason: str = "stale") -> int:
        return await self._run(self._flag_citing_clusters_sync, repo_key,
                               changed_files, reason, utc_now_iso())

    def _cluster_repo_keys_sync(self) -> List[str]:
        # Iteration set includes repos whose ONLY remaining state is a live
        # tombstone or a rerender flag (HR #5): without them, an orphaned page
        # would never get its deferred deletion or re-render.
        conn = self._conn()
        try:
            keys = {r["repo_key"] for r in conn.execute(
                "SELECT DISTINCT repo_key FROM clusters")}
            keys |= {r["repo_key"] for r in conn.execute(
                "SELECT DISTINCT repo_key FROM tombstones")}
            keys |= {r["repo_key"] for r in conn.execute(
                "SELECT repo_key FROM repo_state WHERE rerender_needed = 1")}
            return sorted(keys)
        finally:
            conn.close()

    async def cluster_repo_keys(self) -> List[str]:
        return await self._run(self._cluster_repo_keys_sync)

    def _get_cluster_by_slug_sync(self, repo_key: str,
                                  slug: str) -> Optional[sqlite3.Row]:
        conn = self._conn()
        try:
            return conn.execute(
                "SELECT * FROM clusters WHERE repo_key = ? AND slug = ?",
                (repo_key, slug)).fetchone()
        finally:
            conn.close()

    async def get_cluster_by_slug(self, repo_key: str, slug: str):
        return await self._run(self._get_cluster_by_slug_sync, repo_key, slug)

    def _variant_count_sync(self, cluster_id: str) -> int:
        conn = self._conn()
        try:
            return conn.execute(
                "SELECT COUNT(*) AS n FROM variants WHERE cluster_id = ?",
                (cluster_id,)).fetchone()["n"]
        finally:
            conn.close()

    async def variant_count(self, cluster_id: str) -> int:
        return await self._run(self._variant_count_sync, cluster_id)

    def _variant_texts_sync(self, cluster_id: str, limit: int) -> List[str]:
        # Fully deterministic order: count ties would otherwise reorder the
        # page's Also-asked block between runs and thrash page_content_hash.
        conn = self._conn()
        try:
            return [r["question"] for r in conn.execute(
                "SELECT question FROM variants WHERE cluster_id = ?"
                " AND question IS NOT NULL"
                " ORDER BY count DESC, first_seen ASC, text_hash ASC LIMIT ?",
                (cluster_id, limit)).fetchall()]
        finally:
            conn.close()

    async def variant_texts(self, cluster_id: str, limit: int = 10) -> List[str]:
        return await self._run(self._variant_texts_sync, cluster_id, limit)

    def _variant_rows_sync(self, cluster_id: str, limit: int) -> List[Dict[str, Any]]:
        conn = self._conn()
        try:
            return [{"question": r["question"], "count": r["count"]}
                    for r in conn.execute(
                        "SELECT question, count FROM variants"
                        " WHERE cluster_id = ? AND question IS NOT NULL"
                        " ORDER BY count DESC, first_seen ASC, text_hash ASC"
                        " LIMIT ?", (cluster_id, limit)).fetchall()]
        finally:
            conn.close()

    async def variant_rows(self, cluster_id: str,
                           limit: int = 50) -> List[Dict[str, Any]]:
        """Display-layer feed: (question, count) rows, deterministic order."""
        return await self._run(self._variant_rows_sync, cluster_id, limit)

    def _update_page_hash_sync(self, cluster_id: str,
                               page_content_hash: str) -> bool:
        """Deterministic Also-asked refresh commit (step 6.5): move ONLY
        page_content_hash. variants_at_write is deliberately untouched so the
        min_new_variants_for_rewrite trigger still fires. Revalidates in-txn
        that the cluster is still served — a concurrent demotion wins and the
        caller must discard its staged file."""
        conn = self._conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT status FROM clusters WHERE id = ?",
                               (cluster_id,)).fetchone()
            if row is None or row["status"] != "served":
                conn.execute("ROLLBACK")
                return False
            conn.execute(
                "UPDATE clusters SET page_content_hash = ?, updated_at = ?"
                " WHERE id = ?",
                (page_content_hash, utc_now_iso(), cluster_id))
            conn.execute("COMMIT")
            return True
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise
        finally:
            conn.close()

    async def update_page_hash(self, cluster_id: str,
                               page_content_hash: str) -> bool:
        return await self._run(self._update_page_hash_sync, cluster_id,
                               page_content_hash)

    def _set_pinned_sync(self, cluster_id: str, pinned: bool) -> None:
        conn = self._conn()
        try:
            conn.execute("UPDATE clusters SET pinned = ?, updated_at = ? WHERE id = ?",
                         (1 if pinned else 0, utc_now_iso(), cluster_id))
        finally:
            conn.close()

    async def set_pinned(self, cluster_id: str, pinned: bool) -> None:
        return await self._run(self._set_pinned_sync, cluster_id, pinned)

    def _set_rerender_sync(self, repo_key: str, needed: bool) -> None:
        conn = self._conn()
        try:
            conn.execute(
                "INSERT INTO repo_state (repo_key, rerender_needed, updated_at)"
                " VALUES (?, ?, ?) ON CONFLICT(repo_key) DO UPDATE SET"
                " rerender_needed = excluded.rerender_needed,"
                " updated_at = excluded.updated_at",
                (repo_key, 1 if needed else 0, utc_now_iso()))
        finally:
            conn.close()

    async def set_rerender_needed(self, repo_key: str, needed: bool = True) -> None:
        return await self._run(self._set_rerender_sync, repo_key, needed)

    def _due_tombstones_sync(self, repo_key: str, now_iso: str) -> List[sqlite3.Row]:
        conn = self._conn()
        try:
            return conn.execute(
                "SELECT * FROM tombstones WHERE repo_key = ? AND delete_after <= ?",
                (repo_key, now_iso)).fetchall()
        finally:
            conn.close()

    async def due_tombstones(self, repo_key: str):
        return await self._run(self._due_tombstones_sync, repo_key,
                               utc_now_iso())

    def _live_tombstone_paths_sync(self, repo_key: str, now_iso: str) -> set:
        conn = self._conn()
        try:
            return {r["page_path"] for r in conn.execute(
                "SELECT page_path FROM tombstones WHERE repo_key = ?"
                " AND delete_after > ?", (repo_key, now_iso)).fetchall()}
        finally:
            conn.close()

    async def live_tombstone_paths(self, repo_key: str) -> set:
        return await self._run(self._live_tombstone_paths_sync, repo_key,
                               utc_now_iso())

    def _remove_tombstone_sync(self, repo_key: str, page_path: str) -> None:
        conn = self._conn()
        try:
            conn.execute("DELETE FROM tombstones WHERE repo_key = ? AND page_path = ?",
                         (repo_key, page_path))
        finally:
            conn.close()

    async def remove_tombstone(self, repo_key: str, page_path: str) -> None:
        return await self._run(self._remove_tombstone_sync, repo_key, page_path)

    # =======================================================================
    # Intake ledger (§3.4) — staging is implemented in S2 (analytics side);
    # the store-side primitives live here.
    # =======================================================================

    def _stage_intake_sync(self, rows: Sequence[Dict[str, Any]],
                           cfg: FaqConfig) -> int:
        """INSERT-OR-IGNORE staged rows; enforce the per-repo pending cap by
        dropping OLDEST pending rows (explicit, logged load-shedding — r4 #3).
        Returns the number of newly staged rows."""
        now_iso = utc_now_iso()
        staged = 0
        conn = self._conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            for r in rows:
                cur = conn.execute(
                    "INSERT OR IGNORE INTO intake_ledger"
                    " (event_id, repo_key, interaction_id, question, session_id,"
                    "  occurred_at, staged_at, status, note)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (r["event_id"], r["repo_key"], r["interaction_id"],
                     r["question"], r.get("session_id"), r["occurred_at"],
                     now_iso, r.get("status", "pending"), r.get("note")))
                staged += cur.rowcount
            # Per-repo pending cap.
            for rk_row in conn.execute(
                    "SELECT repo_key, COUNT(*) AS n FROM intake_ledger"
                    " WHERE status = 'pending' GROUP BY repo_key").fetchall():
                excess = rk_row["n"] - cfg.max_pending_ledger_per_repo
                if excess > 0:
                    conn.execute(
                        "DELETE FROM intake_ledger WHERE event_id IN ("
                        " SELECT event_id FROM intake_ledger"
                        " WHERE repo_key = ? AND status = 'pending'"
                        " ORDER BY occurred_at ASC LIMIT ?)",
                        (rk_row["repo_key"], excess))
                    logger.warning(
                        "faq intake: load-shed %d oldest pending rows for %s "
                        "(cap %d)", excess, rk_row["repo_key"],
                        cfg.max_pending_ledger_per_repo)
            conn.execute("COMMIT")
            return staged
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise
        finally:
            conn.close()

    async def stage_intake(self, rows: Sequence[Dict[str, Any]],
                           cfg: FaqConfig) -> int:
        return await self._run(self._stage_intake_sync, rows, cfg)

    def _mark_ledger_done_sync(self, event_id: str, run_id: str,
                               note: Optional[str]) -> None:
        """Consume a ledger row WITHOUT a cluster effect (e.g. an oversized
        question that can never fit a merge prompt — S3R #1). Single-statement
        atomic; idempotent via the status guard."""
        conn = self._conn()
        try:
            conn.execute(
                "UPDATE intake_ledger SET status = 'done', done_run_id = ?,"
                " note = COALESCE(?, note) WHERE event_id = ? AND status = 'pending'",
                (run_id, note, event_id))
        finally:
            conn.close()

    async def mark_ledger_done(self, event_id: str, run_id: str,
                               note: Optional[str] = None) -> None:
        return await self._run(self._mark_ledger_done_sync, event_id, run_id,
                               note)

    def _variant_map_sync(self, repo_key: str) -> Dict[str, str]:
        """Read-only {text_hash: cluster_id} for the signal recompute (§5)."""
        conn = self._conn()
        try:
            return {r["text_hash"]: r["cluster_id"] for r in conn.execute(
                "SELECT text_hash, cluster_id FROM variants WHERE repo_key = ?",
                (repo_key,)).fetchall()}
        finally:
            conn.close()

    async def variant_map(self, repo_key: str) -> Dict[str, str]:
        return await self._run(self._variant_map_sync, repo_key)

    def _pending_rows_sync(self, repo_key: Optional[str],
                           limit: int) -> List[sqlite3.Row]:
        conn = self._conn()
        try:
            if repo_key:
                return conn.execute(
                    "SELECT * FROM intake_ledger WHERE status = 'pending'"
                    " AND repo_key = ? ORDER BY occurred_at ASC LIMIT ?",
                    (repo_key, limit)).fetchall()
            return conn.execute(
                "SELECT * FROM intake_ledger WHERE status = 'pending'"
                " ORDER BY occurred_at ASC LIMIT ?", (limit,)).fetchall()
        finally:
            conn.close()

    async def pending_rows(self, repo_key: Optional[str] = None,
                           limit: int = 10000):
        return await self._run(self._pending_rows_sync, repo_key, limit)

    # =======================================================================
    # Runs + merge decisions
    # =======================================================================

    def _open_run_sync(self, run_id: Optional[str], config_json: str,
                       scan_hwm: Optional[str]) -> str:
        rid = run_id or uuid.uuid4().hex[:16]
        conn = self._conn()
        try:
            conn.execute(
                "INSERT INTO faq_runs (run_id, scan_hwm, config_json, started_at)"
                " VALUES (?, ?, ?, ?) ON CONFLICT(run_id) DO NOTHING",
                (rid, scan_hwm, config_json, utc_now_iso()))
            return rid
        finally:
            conn.close()

    async def open_run(self, run_id: Optional[str], config_json: str,
                       scan_hwm: Optional[str] = None) -> str:
        return await self._run(self._open_run_sync, run_id, config_json, scan_hwm)

    def _latest_scan_hwm_sync(self) -> Optional[str]:
        conn = self._conn()
        try:
            row = conn.execute(
                "SELECT scan_hwm FROM faq_runs WHERE scan_hwm IS NOT NULL"
                " ORDER BY started_at DESC LIMIT 1").fetchone()
            return row["scan_hwm"] if row else None
        finally:
            conn.close()

    async def latest_scan_hwm(self) -> Optional[str]:
        return await self._run(self._latest_scan_hwm_sync)

    def _advance_scan_hwm_sync(self, run_id: str, hwm: str) -> None:
        conn = self._conn()
        try:
            conn.execute("UPDATE faq_runs SET scan_hwm = ? WHERE run_id = ?",
                         (hwm, run_id))
        finally:
            conn.close()

    async def advance_scan_hwm(self, run_id: str, hwm: str) -> None:
        return await self._run(self._advance_scan_hwm_sync, run_id, hwm)

    def _close_run_sync(self, run_id: str, stats_json: str,
                        vacuumed: bool) -> None:
        conn = self._conn()
        try:
            conn.execute(
                "UPDATE faq_runs SET stats_json = ?, vacuumed = ?, finished_at = ?"
                " WHERE run_id = ?",
                (stats_json, 1 if vacuumed else 0,
                 utc_now_iso(), run_id))
        finally:
            conn.close()

    async def close_run(self, run_id: str, stats_json: str,
                        vacuumed: bool = False) -> None:
        return await self._run(self._close_run_sync, run_id, stats_json, vacuumed)

    def _save_decisions_sync(self, run_id: str, repo_key: str,
                             decisions: Sequence[Dict[str, Any]]) -> None:
        now_iso = utc_now_iso()
        conn = self._conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            for i, d in enumerate(decisions):
                conn.execute(
                    "INSERT OR IGNORE INTO merge_decisions"
                    " (run_id, repo_key, seq, decision_json, created_at)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (run_id, repo_key, i, json.dumps(d), now_iso))
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise
        finally:
            conn.close()

    async def save_decisions(self, run_id: str, repo_key: str,
                             decisions) -> None:
        return await self._run(self._save_decisions_sync, run_id, repo_key,
                               decisions)

    def _unapplied_decisions_sync(self, run_id: str,
                                  repo_key: str) -> List[sqlite3.Row]:
        conn = self._conn()
        try:
            return conn.execute(
                "SELECT * FROM merge_decisions WHERE run_id = ? AND repo_key = ?"
                " AND applied = 0 ORDER BY seq ASC",
                (run_id, repo_key)).fetchall()
        finally:
            conn.close()

    async def unapplied_decisions(self, run_id: str, repo_key: str):
        return await self._run(self._unapplied_decisions_sync, run_id, repo_key)

    def _mark_decision_applied_sync(self, run_id: str, repo_key: str,
                                    seq: int) -> None:
        conn = self._conn()
        try:
            conn.execute(
                "UPDATE merge_decisions SET applied = 1"
                " WHERE run_id = ? AND repo_key = ? AND seq = ?",
                (run_id, repo_key, seq))
        finally:
            conn.close()

    async def mark_decision_applied(self, run_id: str, repo_key: str,
                                    seq: int) -> None:
        return await self._run(self._mark_decision_applied_sync, run_id,
                               repo_key, seq)

    def _has_decisions_sync(self, run_id: str, repo_key: str) -> bool:
        conn = self._conn()
        try:
            return conn.execute(
                "SELECT 1 FROM merge_decisions WHERE run_id = ? AND repo_key = ?"
                " LIMIT 1", (run_id, repo_key)).fetchone() is not None
        finally:
            conn.close()

    async def has_decisions(self, run_id: str, repo_key: str) -> bool:
        return await self._run(self._has_decisions_sync, run_id, repo_key)

    def _link_related_sync(self, a: str, b: str, now_iso: str) -> None:
        """Symmetric related_not_duplicate linkage (§7.1) — set-union both
        sides; idempotent; best-effort metadata (not part of any gate)."""
        conn = self._conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            for src, dst in ((a, b), (b, a)):
                row = conn.execute(
                    "SELECT related_ids FROM clusters WHERE id = ?",
                    (src,)).fetchone()
                if row is None:
                    continue
                rel = json.loads(row["related_ids"] or "[]")
                if dst not in rel:
                    rel.append(dst)
                    conn.execute(
                        "UPDATE clusters SET related_ids = ?, updated_at = ?"
                        " WHERE id = ?", (json.dumps(rel), now_iso, src))
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise
        finally:
            conn.close()

    async def link_related(self, a: str, b: str) -> None:
        return await self._run(self._link_related_sync, a, b,
                               utc_now_iso())

    # =======================================================================
    # GC (design §9) — one idempotent function; failure only logs
    # =======================================================================

    def _gc_sync(self, cfg: FaqConfig, now: datetime) -> Dict[str, int]:
        """All TTL trims + numeric caps in one transaction; VACUUM (rare)
        outside it. NEVER touches latent/served clusters (only the state
        machine moves those). Returns per-table deletion counts."""
        stats: Dict[str, int] = {}
        now_iso = now.isoformat()
        conn = self._conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            cut = (now - timedelta(days=cfg.merge_decisions_days)).isoformat()
            stats["merge_decisions"] = conn.execute(
                "DELETE FROM merge_decisions WHERE created_at < ?", (cut,)).rowcount
            stats["faq_runs"] = conn.execute(
                "DELETE FROM faq_runs WHERE run_id NOT IN ("
                " SELECT run_id FROM faq_runs ORDER BY started_at DESC LIMIT ?)",
                (cfg.faq_runs_keep,)).rowcount
            cut = (now - timedelta(days=cfg.intake_ledger_days)).isoformat()
            stats["intake_ledger"] = conn.execute(
                "DELETE FROM intake_ledger WHERE status = 'done' AND staged_at < ?",
                (cut,)).rowcount
            # variants per-cluster cap: drop ONLY the text of the overflow
            # (retain hash mapping — r2 #B12), preserving the FIRST variant
            # (earliest first_seen) plus the highest-count rows (§9; S1R #9).
            for c in conn.execute(
                    "SELECT cluster_id, COUNT(*) AS n FROM variants"
                    " WHERE question IS NOT NULL GROUP BY cluster_id"
                    " HAVING n > ?", (cfg.variants_per_cluster,)).fetchall():
                overflow = c["n"] - cfg.variants_per_cluster
                conn.execute(
                    "UPDATE variants SET question = NULL, norm_text = NULL"
                    " WHERE rowid IN ("
                    "  SELECT rowid FROM variants WHERE cluster_id = ?"
                    "  AND question IS NOT NULL"
                    "  AND rowid != (SELECT rowid FROM variants WHERE cluster_id = ?"
                    "                ORDER BY first_seen ASC LIMIT 1)"
                    "  ORDER BY count ASC, last_seen ASC LIMIT ?)",
                    (c["cluster_id"], c["cluster_id"], overflow))
            # per-repo fingerprint cap (r2 #14): drop oldest mapping rows of
            # ARCHIVED clusters beyond the cap. Deletion is deliberately bounded
            # to archived rows — live latent/served variants are never deleted
            # (S1R #8), so a repo can remain over-cap when its live variants
            # alone exceed it; those are already bounded by variants_per_cluster
            # × cluster caps. Log the residual.
            for r in conn.execute(
                    "SELECT v.repo_key, COUNT(*) AS n FROM variants v"
                    " GROUP BY v.repo_key HAVING n > ?",
                    (cfg.max_fingerprints_per_repo,)).fetchall():
                excess = r["n"] - cfg.max_fingerprints_per_repo
                deleted = conn.execute(
                    "DELETE FROM variants WHERE rowid IN ("
                    " SELECT v.rowid FROM variants v"
                    " JOIN clusters c ON c.id = v.cluster_id"
                    " WHERE v.repo_key = ? AND c.status = 'archived'"
                    " ORDER BY v.last_seen ASC LIMIT ?)",
                    (r["repo_key"], excess)).rowcount
                stats["fingerprints"] = stats.get("fingerprints", 0) + deleted
                if deleted < excess:
                    logger.warning(
                        "faq gc: %s still %d fingerprints over cap after "
                        "archived-row deletion (live rows are never deleted)",
                        r["repo_key"], excess - deleted)
            # Expired tombstone rows whose page deletion already happened are
            # removed by the reconciler; here we only drop very stale rows.
            cut = (now - timedelta(days=30)).isoformat()
            stats["tombstones"] = conn.execute(
                "DELETE FROM tombstones WHERE delete_after <= ?", (cut,)).rowcount
            # Global cluster cap (S1R #3): the bound must actually reduce ROWS.
            # served/latent are never deleted here — instead: (1) DELETE oldest
            # archived rows beyond the cap; (2) if still over, archive-slim the
            # weakest latents AND delete them in the same pass (they are cap
            # overflow — the §9 cap contract takes precedence over latent
            # retention, loudly logged).
            total = conn.execute("SELECT COUNT(*) AS n FROM clusters").fetchone()["n"]
            if total > cfg.max_clusters_global:
                over = total - cfg.max_clusters_global
                stats["global_cap_deleted"] = conn.execute(
                    "DELETE FROM clusters WHERE id IN ("
                    " SELECT id FROM clusters WHERE status = 'archived'"
                    " ORDER BY last_seen ASC LIMIT ?)", (over,)).rowcount
                still_over = (conn.execute(
                    "SELECT COUNT(*) AS n FROM clusters").fetchone()["n"]
                    - cfg.max_clusters_global)
                if still_over > 0:
                    dropped = conn.execute(
                        "DELETE FROM clusters WHERE id IN ("
                        " SELECT id FROM clusters WHERE status = 'latent'"
                        " ORDER BY freshness ASC, last_seen ASC LIMIT ?)",
                        (still_over,)).rowcount
                    stats["global_cap_deleted"] += dropped
                    logger.warning(
                        "faq gc: global cluster cap dropped %d weakest LATENT "
                        "clusters (cap %d)", dropped, cfg.max_clusters_global)
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise
        finally:
            conn.close()
        return stats

    def _maybe_vacuum_sync(self, cfg: FaqConfig, now: datetime) -> bool:
        conn = self._conn()
        try:
            row = conn.execute(
                "SELECT started_at FROM faq_runs WHERE vacuumed = 1"
                " ORDER BY started_at DESC LIMIT 1").fetchone()
            if row:
                last = datetime.fromisoformat(row["started_at"])
                if (now - last).days < cfg.vacuum_interval_days:
                    return False
            conn.execute("VACUUM")
            return True
        finally:
            conn.close()

    def _purge_repo_sync(self, repo_key: str) -> Dict[str, int]:
        """Wiki delete cascade (P1): remove EVERYTHING this identity owns.
        clusters delete cascades variants + daily_signals (FK ON DELETE
        CASCADE, enforced — _connect sets PRAGMA foreign_keys=ON). One
        transaction: a half-purged repo would resurrect via orphan matching."""
        conn = self._conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            out = {
                "clusters": conn.execute(
                    "DELETE FROM clusters WHERE repo_key = ?",
                    (repo_key,)).rowcount,
                "intake_ledger": conn.execute(
                    "DELETE FROM intake_ledger WHERE repo_key = ?",
                    (repo_key,)).rowcount,
                "tombstones": conn.execute(
                    "DELETE FROM tombstones WHERE repo_key = ?",
                    (repo_key,)).rowcount,
                "repo_state": conn.execute(
                    "DELETE FROM repo_state WHERE repo_key = ?",
                    (repo_key,)).rowcount,
                "merge_decisions": conn.execute(
                    "DELETE FROM merge_decisions WHERE repo_key = ?",
                    (repo_key,)).rowcount,
            }
            conn.execute("COMMIT")
            return out
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise
        finally:
            conn.close()

    async def purge_repo(self, repo_key: str) -> Dict[str, int]:
        return await self._run(self._purge_repo_sync, repo_key)

    async def gc(self, cfg: FaqConfig,
                 now: Optional[datetime] = None) -> Dict[str, int]:
        """GC wrapper: failure logs and returns {} — it must never fail the
        maintenance job (§9)."""
        try:
            n = now or utc_now()
            stats = await self._run(self._gc_sync, cfg, n)
            if await self._run(self._maybe_vacuum_sync, cfg, n):
                stats["vacuumed"] = 1
            return stats
        except Exception as e:  # noqa: BLE001 — GC is best-effort by contract
            logger.error(f"faq gc failed (will retry next run): {e}")
            return {}
