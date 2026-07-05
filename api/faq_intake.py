"""FAQ intake + signal recompute — the zero-LLM half of FAQ_MAINTENANCE.

Contract: docs/FAQ_DESIGN.md §3.4 (replay-safe intake), §5 (signals & scores),
§6 steps 1/4. This module orchestrates the two stores across their ownership
boundary: AnalyticsStore is read-only INPUT; FAQStore owns all FAQ state.

The maintenance job (api/jobs/faq_maintenance.py) calls:
  1. stage_new_questions()   — analytics → intake ledger (idempotent)
  2. precheck_pending()      — exact-fingerprint hits consumed; rest → merge queue
  3. recompute_repo_scores() — 100d daily_signals rebuild + score caches
"""
from __future__ import annotations

import logging
import re
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Tuple

from api.faq_store import (
    FaqConfig,
    FAQStore,
    daily_signal,
    normalize_question,
    question_hash,
    utc_now,
    utc_now_iso,
)
from api.job_model import now_aware, system_tz

logger = logging.getLogger(__name__)


# ReDoS bounds (S2R #6): Python's re has no timeout, so both the pattern and
# the subject are hard-capped. A >100-char pattern falls back to substring-only;
# regex runs against at most the first 512 normalized chars of the question.
_MAX_REGEX_PATTERN_LEN = 100
_MAX_REGEX_SUBJECT_LEN = 512


def _matches_ignored(question: str, patterns: List[str]) -> bool:
    """ignored_patterns semantics: case-insensitive substring OR regex (a
    pattern that fails to compile is treated as a plain substring). Bounded
    against catastrophic backtracking — see the caps above."""
    q = normalize_question(question)
    subject = question[:_MAX_REGEX_SUBJECT_LEN]
    for p in patterns or []:
        pn = (p or "").strip().lower()
        if not pn:
            continue
        if pn in q:
            return True
        if len(p) > _MAX_REGEX_PATTERN_LEN:
            continue  # substring already checked; too long to trust as regex
        try:
            if re.search(p, subject, re.IGNORECASE):
                return True
        except re.error:
            pass
    return False


async def stage_new_questions(astore, fstore: FAQStore, cfg: FaqConfig,
                              run_id: str,
                              cfg_for_repo=None) -> Dict[str, int]:
    """§6 step 1 STAGE: scan analytics by received_at (overlap window +
    event_id anti-join via INSERT OR IGNORE), apply ignored_patterns at intake
    (staged as done/'ignored' — auditable, never clustered), advance scan_hwm
    only after staging succeeds."""
    hwm = await fstore.latest_scan_hwm()
    since = None
    if hwm:
        try:
            since = (datetime.fromisoformat(hwm)
                     - timedelta(hours=cfg.scan_overlap_hours)).isoformat()
        except ValueError:
            since = None
    staged = ignored = scanned = 0
    max_recv = hwm
    batch_limit = cfg.max_new_global_per_run
    # Batch loop (S2R #1): a single bounded batch starves permanently once the
    # overlap window alone contains `limit` already-staged events — the scan
    # would return the same rows forever and never reach newer ones. So we keep
    # advancing `since` past each full batch (dedup is the ledger's INSERT OR
    # IGNORE) until a short batch (caught up) or the per-run staging cap.
    last_id = None
    while True:
        rows, max_recv_batch, last_id_batch = await astore.faq_scan_started(
            since, limit=batch_limit, after_id=last_id)
        if not rows:
            break
        scanned += len(rows)
        ledger_rows = []
        for r in rows:
            entry = {
                "event_id": r["event_id"],
                "repo_key": r["repo_key"],
                "interaction_id": r["interaction_id"],
                "question": r["question"],
                "session_id": r.get("session_id"),
                "occurred_at": r["occurred_at"],
            }
            row_cfg = cfg_for_repo(r["repo_key"]) if cfg_for_repo else cfg
            if _matches_ignored(r["question"], row_cfg.ignored_patterns):
                entry["status"] = "done"
                entry["note"] = "ignored"
                ignored += 1
            ledger_rows.append(entry)
        staged += await fstore.stage_intake(ledger_rows, cfg)
        max_recv = max_recv_batch or max_recv
        if len(rows) < batch_limit:
            break                       # caught up
        if staged >= cfg.max_new_global_per_run:
            break                       # real per-run bound: NEW rows staged
        # Equal-received_at ties paginate via (received_at, id) — HR #3:
        # never bail, never re-fetch the same prefix.
        since = max_recv_batch
        last_id = last_id_batch
    if max_recv and max_recv != hwm:
        await fstore.advance_scan_hwm(run_id, max_recv)
    return {"scanned": scanned, "staged": staged, "ignored": ignored}


async def precheck_pending(fstore: FAQStore, cfg: FaqConfig,
                           run_id: str,
                           cfg_for_repo=None) -> Dict[str, List[dict]]:
    """§6 step 1 CONSUME (the LLM-free part): exact-fingerprint hits are
    counted (variant count++/revival) in the same transaction that flips their
    ledger row to done. Everything else stays pending and is returned grouped
    by repo for the merge step, bounded by the per-repo cap."""
    now_iso = utc_now_iso()
    to_merge: Dict[str, List[dict]] = defaultdict(list)
    rows = await fstore.pending_rows(limit=cfg.max_new_global_per_run)
    per_repo_seen: Dict[str, int] = defaultdict(int)
    for r in rows:
        rk = r["repo_key"]
        th = question_hash(r["question"])
        hit = await fstore.bump_variant(
            rk, th, event_id=r["event_id"], run_id=run_id, now_iso=now_iso,
            norm_text=normalize_question(r["question"]),
            question=r["question"])
        if hit is not None:
            continue  # consumed (count++ or revival), ledger flipped in-txn
        row_cfg = cfg_for_repo(rk) if cfg_for_repo else cfg
        if per_repo_seen[rk] >= row_cfg.max_new_per_repo_per_run:
            continue  # spillover: stays pending for the next run (O6)
        if _matches_ignored(r["question"], row_cfg.ignored_patterns):
            # A pattern added AFTER staging still drops the question here
            # (defense in depth; consumed as done/'ignored').
            await fstore.mark_ledger_done(r["event_id"], run_id, note="ignored")
            continue
        per_repo_seen[rk] += 1
        to_merge[rk].append(dict(r))
    return dict(to_merge)


def _effective_window_start(cfg: FaqConfig, now: datetime,
                            oldest_retained: Optional[str]) -> datetime:
    """Coverage check (§3.4, codex A5): shrink the scoring window to what the
    analytics store actually retains — never assume configured retention."""
    start = now - timedelta(days=cfg.lookback_days)
    if oldest_retained:
        try:
            oldest = datetime.fromisoformat(oldest_retained.replace("Z", "+00:00"))
            if oldest > start:
                logger.info(
                    "faq recompute: window shrunk to actual coverage %s "
                    "(configured lookback %sd)", oldest.date(), cfg.lookback_days)
                start = oldest
        except ValueError:
            pass
    return start


async def recompute_repo_scores(astore, fstore: FAQStore, repo_key: str,
                                cfg: FaqConfig,
                                now: Optional[datetime] = None) -> Dict[str, int]:
    """§6 step 4: rebuild this repo's daily_signals over the effective window
    from one analytics snapshot, then refresh freshness/uniq/ranks — one
    FAQStore transaction (codex B7). daily_signals is a cache, not a ledger:
    the rebuild is idempotent by construction."""
    now = now or utc_now()
    oldest = await astore.faq_oldest_started_at()
    start = _effective_window_start(cfg, now, oldest)
    # Row guard enforced IN the query (S2R #4: bounding after materializing the
    # whole window bounds nothing). +1 detects truncation; newest rows win.
    # Upper bound `until` excludes future-skewed timestamps (S2R #3).
    rows = await astore.faq_window_interactions(
        start.isoformat(), repo_key=repo_key, until_iso=now.isoformat(),
        limit=cfg.recompute_max_rows + 1)
    truncated = 0
    if len(rows) > cfg.recompute_max_rows:
        truncated = 1  # ≥1 older row cut; exact count unknown by design
        rows = rows[-cfg.recompute_max_rows:]
        logger.warning("faq recompute %s: window exceeds %d rows — oldest rows "
                       "truncated (measure; incremental aggregation is the v2 "
                       "path)", repo_key, cfg.recompute_max_rows)
    vmap = await fstore.variant_map(repo_key)
    tz = system_tz()
    # (cluster, day) → q_count + per-day session set; plus true window-wide
    # distinct sessions per cluster (the publish-gate count — S1 refactor).
    per_day_q: Dict[Tuple[str, str], int] = defaultdict(int)
    per_day_sessions: Dict[Tuple[str, str], set] = defaultdict(set)
    window_sessions: Dict[str, set] = defaultdict(set)
    matched = 0
    for r in rows:
        cid = vmap.get(question_hash(r["question"]))
        if cid is None:
            continue  # question not (yet) clustered — scores nothing
        matched += 1
        try:
            occurred = datetime.fromisoformat(
                r["started_at"].replace("Z", "+00:00"))
            day = occurred.astimezone(tz).strftime("%Y-%m-%d")
        except ValueError:
            continue
        key = (cid, day)
        per_day_q[key] += 1
        sess = r.get("session_id")
        if sess:
            per_day_sessions[key].add(sess)
            window_sessions[cid].add(sess)
    signal_rows = [
        (cid, day, q, len(per_day_sessions.get((cid, day), ())))
        for (cid, day), q in sorted(per_day_q.items())
    ]
    uniq_by_cluster = {cid: len(s) for cid, s in window_sessions.items()}
    await fstore.replace_signals_and_rescore(
        repo_key, signal_rows, uniq_by_cluster, cfg, now)
    return {"window_rows": len(rows), "matched": matched,
            "signal_rows": len(signal_rows), "truncated": truncated}


async def active_repo_keys_in_window(astore, cfg: FaqConfig,
                                     now: Optional[datetime] = None) -> List[str]:
    """Repos with any question in the window — the maintenance iteration set."""
    now = now or utc_now()
    start = now - timedelta(days=cfg.lookback_days)
    rows = await astore.faq_window_interactions(start.isoformat(),
                                                until_iso=now.isoformat())
    return sorted({r["repo_key"] for r in rows})
