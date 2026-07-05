"""FAQ bounded merge — the first of the two LLM steps of FAQ_MAINTENANCE.

Contract: docs/FAQ_DESIGN.md §6 steps 2-3 and §7.1. Per repo:

  1. Build a bounded prompt: {new pending questions} + {compact cluster index}.
  2. claude -p with NO TOOLS (`call_llm(allowed_tools=[])`) and a fresh empty
     scratch cwd — pure text in, JSON decisions out. The merge model must have
     zero filesystem access (§7.1: omitting --allowedTools is NOT no-tools, and
     an inherited cwd would expose the server's working directory).
  3. Persist the whole decision batch FIRST (checkpoint ★ — a resumed run with
     persisted decisions skips the LLM call entirely).
  4. Apply decisions idempotently: each application commits its cluster effect,
     the source ledger row's pending→done flip, and the decision's applied=1
     flag in ONE faq.db transaction (S1R #1 / r3 #3).

Merging is conservative by prompt (§7.1) and non-destructive by construction:
the raw phrasing is always retained as a variant, so a bad merge stays
manually repairable (there is no automated split operation yet — codex
report-review #8). A malformed or unknown decision is skipped WITHOUT consuming its
question (the ledger row stays pending → retried next run); a decision whose
question_id does not exist in the ledger is marked applied as a no-op so a
hallucinated id cannot retry forever.
"""
from __future__ import annotations

import json
import logging
import shutil
import tempfile
from typing import Any, Dict, List, Optional

from api import wiki_prompts
from api.faq_store import FaqConfig, FAQStore, utc_now_iso
from api.jobs.stale_update import _parse_llm_json
from api.wiki_llm import call_llm

logger = logging.getLogger(__name__)

_VALID_ACTIONS = {"merge_into_existing_cluster", "create_new_cluster",
                  "related_not_duplicate", "discard"}


_MAX_CANONICAL_CHARS = 160   # index entries are context, not content
_MAX_INDEX_CLUSTERS = 400    # freshness-ordered head; the tail merges next runs


def _english_candidate(*cands: Optional[str]) -> Optional[str]:
    """First non-empty CJK-free candidate — e.g. a Chinese canonical_question
    with a good question_en still yields an English canonical instead of
    failing the whole decision at the store guard."""
    from api.faq_store import _CJK_RE
    for c in cands:
        c = (c or "").strip()
        if c and not _CJK_RE.search(c):
            return c
    return None


async def build_cluster_index(fstore: FAQStore, repo_key: str) -> List[Dict[str, Any]]:
    """Compact index of this repo's latent+served clusters for the merge
    context (§6 step 2), freshness-ordered and size-bounded (S3R #1). Archived
    clusters are deliberately absent — revival is exact-fingerprint only in v1."""
    out: List[Dict[str, Any]] = []
    for row in await fstore.list_clusters(repo_key):
        if row["status"] == "archived":
            continue
        out.append({
            "cluster_id": row["id"],
            "canonical": row["canonical"][:_MAX_CANONICAL_CHARS],
            "status": row["status"],
            "relevant_pages": [p.get("page_id") for p in
                               json.loads(row["relevant_pages"] or "[]")][:5],
            "freshness": round(row["freshness"], 2),
        })
        if len(out) >= _MAX_INDEX_CLUSTERS:
            break
    return out


def _build_prompt(repo_key: str, questions: List[dict],
                  cluster_index: List[dict], cfg: FaqConfig) -> tuple:
    """Render the prompt within max_merge_prompt_chars — ENFORCED (S3R #1):
    - the cluster index is halved until the base prompt fits;
    - questions are added until the cap; overflow questions are deferred
      (ledger rows stay pending — O6 spillover);
    - a question too large to fit even alone is returned in `oversized` and
      the caller consumes it as done/'oversized' (it can never fit, so leaving
      it pending would retry forever).
    Returns (prompt, included_questions, oversized_questions)."""
    tmpl = wiki_prompts.load("faq_merge")

    def render(index: List[dict], qs: List[dict]) -> str:
        return tmpl.format(
            repo_key=repo_key,
            cluster_index_json=json.dumps(index, ensure_ascii=False, indent=1),
            questions_json=json.dumps(
                [{"question_id": r["event_id"], "question": r["question"]}
                 for r in qs], ensure_ascii=False, indent=1))

    index = list(cluster_index)
    while index and len(render(index, [])) > cfg.max_merge_prompt_chars // 2:
        index = index[:len(index) // 2]   # keep the freshness-ordered head

    included: List[dict] = []
    oversized: List[dict] = []
    prompt = ""
    for q in questions:
        rendered = render(index, included + [q])
        if len(rendered) > cfg.max_merge_prompt_chars:
            if not included:
                oversized.append(q)      # cannot fit even alone
                continue
            break                        # cap reached; rest deferred
        prompt = rendered
        included.append(q)
    if not included:
        prompt = ""
    return prompt, included, oversized


def _validate_decisions(raw: Any) -> List[dict]:
    decisions = (raw or {}).get("decisions")
    if not isinstance(decisions, list):
        raise ValueError("merge output has no decisions list")
    out = []
    for d in decisions:
        if not isinstance(d, dict):
            continue
        if d.get("action") not in _VALID_ACTIONS:
            continue
        if not d.get("question_id"):
            continue
        out.append(d)
    return out


async def run_merge_for_repo(fstore: FAQStore, repo_key: str,
                             pending_rows: List[dict], cfg: FaqConfig, *,
                             run_id: str, provider: str,
                             model: Optional[str] = None) -> Dict[str, int]:
    """§6 steps 2+3 for one repo. Resume-safe: if decisions for (run_id, repo)
    are already persisted, the LLM call is skipped and application proceeds
    from the persisted batch."""
    stats = {"llm_called": 0, "decisions": 0, "applied": 0, "skipped": 0,
             "deferred": 0, "oversized": 0}
    if not await fstore.has_decisions(run_id, repo_key):
        if not pending_rows:
            return stats
        cluster_index = await build_cluster_index(fstore, repo_key)
        prompt, included, oversized = _build_prompt(repo_key, pending_rows,
                                                    cluster_index, cfg)
        # A question that cannot fit even alone can never merge — consume it
        # (done/'oversized', logged) instead of retrying forever (S3R #1).
        for q in oversized:
            logger.warning("faq merge %s: question %s exceeds the prompt cap "
                           "alone — consumed as oversized",
                           repo_key, q["event_id"])
            await fstore.mark_ledger_done(q["event_id"], run_id,
                                          note="oversized")
        stats["oversized"] = len(oversized)
        stats["deferred"] = len(pending_rows) - len(included) - len(oversized)
        if not included:
            return stats
        scratch = tempfile.mkdtemp(prefix="prelude-faq-merge-")
        try:
            text = await call_llm(provider=provider, model=model,
                                  prompt=prompt, cwd=scratch,
                                  allowed_tools=[])
            stats["llm_called"] = 1
        finally:
            shutil.rmtree(scratch, ignore_errors=True)
        decisions = _validate_decisions(_parse_llm_json(text))
        if not decisions:
            # Persist an explicit empty-batch checkpoint (S3R #3): without a
            # row, has_decisions stays false and a resumed run would re-ask
            # the LLM for the same batch.
            decisions = [{"action": "__empty_batch__"}]
        # Persist FIRST (★): the checkpoint that makes a rate-limited or
        # crashed run resume without re-asking the LLM.
        await fstore.save_decisions(run_id, repo_key, decisions)
    applied = await apply_decisions(fstore, repo_key, run_id,
                                    pending_rows, cfg)
    stats.update(applied)
    return stats


async def apply_decisions(fstore: FAQStore, repo_key: str, run_id: str,
                          pending_rows: List[dict],
                          cfg: FaqConfig) -> Dict[str, int]:
    """§6 step 3: apply every unapplied persisted decision. Idempotent — each
    application is one transaction (effect + ledger flip + applied flag), and a
    replayed batch finds them already applied."""
    rows_by_event = {r["event_id"]: r for r in pending_rows}
    stats = {"decisions": 0, "applied": 0, "skipped": 0}
    now_iso = utc_now_iso()
    consumed: set = set()
    created_by_qid: dict = {}   # same-batch dedup: question_id → new cluster id
    for drow in await fstore.unapplied_decisions(run_id, repo_key):
        stats["decisions"] += 1
        seq = drow["seq"]
        d = json.loads(drow["decision_json"])
        if d.get("action") == "__empty_batch__":
            await fstore.mark_decision_applied(run_id, repo_key, seq)
            continue
        qid = d.get("question_id")
        if qid in consumed:
            # The prompt requires each question_id exactly once; a duplicated
            # id must not double-apply. No-op the extra decision.
            await fstore.mark_decision_applied(run_id, repo_key, seq)
            stats["skipped"] += 1
            continue
        src = rows_by_event.get(qid)
        if src is None:
            # Hallucinated/stale question id: no ledger row to consume. Mark
            # applied as a no-op so it cannot retry forever.
            logger.warning("faq merge %s: decision %s references unknown "
                           "question_id %r — no-op", repo_key, seq,
                           d.get("question_id"))
            await fstore.mark_decision_applied(run_id, repo_key, seq)
            stats["skipped"] += 1
            continue
        async def _valid_target(cid):
            """A merge/related target must exist IN THIS REPO and not be
            archived (S3R #2): a cross-repo id would break repo isolation and
            an archived target would bypass exact-fingerprint-only revival."""
            if not cid:
                return False
            row = await fstore.get_cluster(cid)
            return (row is not None and row["repo_key"] == repo_key
                    and row["status"] != "archived")

        action = d["action"]
        # English-only archive (user rule): the merge output carries
        # question_en — the stored variant display text. Hashing/dedup stays
        # on the RAW text; only display fields are English. The store hard-
        # rejects CJK display fields (codex report-review #6): such a decision
        # lands in the containment path below — ledger stays pending, the
        # question is re-judged by a fresh LLM call next run.
        q_en = _english_candidate(d.get("question_en"), src["question"]) \
            or src["question"]
        canonical = _english_candidate(d.get("canonical_question"), q_en) \
            or d.get("canonical_question") or q_en
        try:
            if action == "discard":
                # Not a real question (test strings, "question 3", meta):
                # consume the ledger row, never create a cluster (user #4).
                await fstore.mark_ledger_done(src["event_id"], run_id,
                                              note="discarded")
                await fstore.mark_decision_applied(run_id, repo_key, seq)
                consumed.add(qid)
                stats["applied"] += 1
                continue
            if action == "merge_into_existing_cluster":
                target = d.get("cluster_id")
                if isinstance(target, str) and target.startswith("same_as:"):
                    # Same-batch duplicate (E2E D1.1): resolve to the cluster
                    # created for the referenced question in THIS apply pass.
                    target = created_by_qid.get(target[len("same_as:"):])
                if await _valid_target(target):
                    await fstore.attach_variant(
                        target, repo_key, src["question"],
                        event_id=src["event_id"], run_id=run_id,
                        now_iso=now_iso, decision=(run_id, repo_key, seq),
                        display_question=q_en)
                else:
                    # Unknown/foreign/archived target: degrade to create
                    # (logged) rather than dropping the question (S3R #2).
                    logger.warning("faq merge %s: invalid merge target %r — "
                                   "creating instead", repo_key, target)
                    await fstore.create_cluster(
                        repo_key, q_en, question=src["question"],
                        event_id=src["event_id"], run_id=run_id,
                        now_iso=now_iso, pinned_slugs=cfg.pinned_clusters,
                        decision=(run_id, repo_key, seq),
                        display_question=q_en)
            elif action == "create_new_cluster":
                created_by_qid[qid] = await fstore.create_cluster(
                    repo_key, canonical,
                    question=src["question"], event_id=src["event_id"],
                    run_id=run_id, now_iso=now_iso,
                    pinned_slugs=cfg.pinned_clusters,
                    decision=(run_id, repo_key, seq),
                    display_question=q_en)
            else:  # related_not_duplicate
                new_id = created_by_qid[qid] = await fstore.create_cluster(
                    repo_key, canonical,
                    question=src["question"], event_id=src["event_id"],
                    run_id=run_id, now_iso=now_iso,
                    pinned_slugs=cfg.pinned_clusters,
                    decision=(run_id, repo_key, seq),
                    display_question=q_en)
                related = d.get("cluster_id")
                if related and new_id != related and await _valid_target(related):
                    # Best-effort symmetric metadata; not part of any gate.
                    # Same repo/status validation as merge targets (S3R #2).
                    try:
                        await fstore.link_related(new_id, related)
                    except Exception as e:  # noqa: BLE001
                        logger.warning("faq merge: link_related failed: %s", e)
            consumed.add(qid)
            stats["applied"] += 1
        except Exception as e:  # noqa: BLE001 — per-decision containment:
            # the decision stays unapplied and its ledger row stays pending;
            # the next run retries both.
            logger.error("faq merge %s: decision %s failed: %s",
                         repo_key, seq, e)
            stats["skipped"] += 1
    return stats
