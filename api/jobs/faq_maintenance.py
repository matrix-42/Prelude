"""FAQ_MAINTENANCE — the nightly usage→FAQ pipeline (docs/FAQ_DESIGN.md §6).

Global-singleton, repo-less job (sentinel repo_key "__global__", same pattern
as CONFLICT_RECONCILE): one schedule row, at most one active job, toggled by
the schedule's `enabled` flag. In LLM_JOB_TYPES, so it serializes with all
other LLM jobs on the per-provider lock.

Pipeline per repo (★ = resume checkpoint via store.update_resume_context):
  0. RECONCILE artifacts to faq.db truth (+ conflict-finalization sweep)
  1. INTAKE: stage new questions (ledger) + fingerprint precheck
  2. MERGE (LLM, no tools) — persist decisions first ★
  3. APPLY decisions (atomic effect+ledger+applied)
  4. RECOMPUTE daily signals + scores
  5. STATE MACHINE → admission plan (no mutation)
  6. PAGE GENERATION (LLM, read-only tools, SOURCE ONLY) + citation gate +
     staged publication ★ per page + conflict finalization
  7. RENDER artifacts (index/rankings/manifest + faq.revision)
  8. GC (never fails the job)

Idle LLM-skip: steps 2/6 no-op when there is nothing to do; steps 0/4/5/7/8
ALWAYS run (time-driven decay/TTL/caps must advance even on a quiet night).
RateLimitError/RetryableError propagate to the executor (job pauses/resumes);
everything already committed is skipped on the rerun (decisions persisted,
pages by content-hash reconcile, ledger by pending/done).
"""
from __future__ import annotations

import asyncio
import json
import logging
import uuid

from api import analytics
from api.faq_config import (async_wiki_artifact_lock,
                            load_faq_config)
from api.faq_intake import (
    precheck_pending,
    recompute_repo_scores,
    stage_new_questions,
)
from api.faq_merge import run_merge_for_repo
from api.faq_publish import (
    faq_page_relpath,
    faq_pages_dir,
    generate_faq_answer,
    repair_bare_citations,
    publish_page,
    reconcile_artifacts,
    refresh_variant_blocks,
    render_artifacts,
    validate_citations,
)
from api.faq_store import (FAQStore, PublicationConflict,
                           utc_now, utc_now_iso)
from api.git_log import head_sha
from api.job_model import (
    JobProgress,
    JobType,
    PreludeJob,
    RateLimitError,
    RetryableError,
    now_aware,
)
from api.jobs import register
from api.conflict_model import ConflictStatus

logger = logging.getLogger(__name__)


async def handle_faq_maintenance(job: PreludeJob, store) -> None:
    fstore = await asyncio.to_thread(FAQStore)
    astore = analytics._store()

    rc = job.resume_dict()
    run_id = rc.get("run_id") or uuid.uuid4().hex[:16]
    repos_done = set(rc.get("repos_done") or [])
    base_cfg = load_faq_config("_", "_", "_")  # global defaults (no repo file)
    prev_hwm = await fstore.latest_scan_hwm()
    run_id = await fstore.open_run(
        run_id, json.dumps({"served_limit": base_cfg.served_limit}),
        scan_hwm=prev_hwm)
    await store.update_resume_context(job.job_id, {
        "phase": "start", "run_id": run_id, "repos_done": sorted(repos_done)})

    # ---- Step 1 (global): stage + precheck --------------------------------
    # Per-repo intake POLICY (S5R #3): ignored_patterns / caps come from each
    # repo's own config, resolved lazily by repo_key and cached for the run.
    from api.job_model import parse_repo_key as _prk
    _cfg_cache: dict = {}

    def cfg_for(repo_key: str):
        if repo_key not in _cfg_cache:
            try:
                rt, ow, rp, _lg = _prk(repo_key)
                _cfg_cache[repo_key] = load_faq_config(rt, ow, rp)
            except Exception:  # noqa: BLE001 — unparseable → defaults
                _cfg_cache[repo_key] = base_cfg
        return _cfg_cache[repo_key]

    stage_stats = await stage_new_questions(astore, fstore, base_cfg, run_id,
                                            cfg_for_repo=cfg_for)
    to_merge = await precheck_pending(fstore, base_cfg, run_id,
                                      cfg_for_repo=cfg_for)

    # Iteration set: every repo with FAQ state OR new questions.
    repos = sorted(set(await fstore.cluster_repo_keys()) | set(to_merge))
    stats = {"repos": len(repos), "stage": stage_stats, "pages": 0,
             "promoted": 0, "demoted": 0, "conflicts_resolved": 0,
             "gate_failures": 0}
    logger.info(f"[{job.job_id}] faq maintenance: {len(repos)} repo(s), "
                f"stage={stage_stats}")

    ckpt = {"run_id": run_id, "repos_done": repos_done}
    for idx, rk in enumerate(repos, start=1):
        if rk in repos_done:
            continue
        await store.update_progress(job.job_id, JobProgress(
            steps_total=len(repos), steps_done=len(repos_done),
            current_step=f"repo {idx}/{len(repos)}: {rk}"))
        try:
            await _process_repo(job, store, fstore, astore, rk,
                                to_merge.get(rk, []), run_id, stats, ckpt)
        except (RateLimitError, RetryableError):
            raise                      # job-level pause; checkpoints hold
        except Exception as e:  # noqa: BLE001 — per-repo containment
            logger.error(f"[{job.job_id}] faq repo {rk} failed: {e}")
            stats.setdefault("repo_failures", []).append(
                {"repo_key": rk, "error": str(e)[:200]})
        repos_done.add(rk)
        await store.update_resume_context(job.job_id, {
            "phase": "repos", "run_id": run_id,
            "repos_done": sorted(repos_done)})

    # ---- Claude token health probe (token-expiry design; danger zone D8) --
    await _claude_token_health_probe(store, job.job_id)

    # ---- Step 8: GC + close (never fails the job) -------------------------
    gc_stats = await fstore.gc(base_cfg)
    stats["gc"] = gc_stats
    await fstore.close_run(run_id, json.dumps(stats),
                           vacuumed=bool(gc_stats.get("vacuumed")))
    # Surface the run result on the job record (the UI's Progress field and
    # event timeline showed only "—") — parity with conflict_reconcile's
    # final progress line.
    await store.update_progress(job.job_id, JobProgress(
        steps_total=len(repos) or 1, steps_done=len(repos) or 1,
        current_step=(
            f"done — {stats['promoted']} promoted, {stats['demoted']} demoted,"
            f" {stats['pages']} pages, {stats['gate_failures']} gate-blocked,"
            f" {stats['repos']} repos"),
        summary=json.dumps(stats)))
    logger.info(f"[{job.job_id}] faq maintenance done: {json.dumps(stats)}")
    return None                        # never a successor dict (codex A10)


async def _claude_token_health_probe(store, job_id: str) -> None:
    """Nightly Claude-token health check (danger zone D8). Informational
    only and HARD fail-open: every exception is swallowed, and this NEVER
    falls back to a paid `claude -p` call (codex R2 cadence guardrail —
    the CLI-ping fallback is deploy-time/manual only)."""
    try:
        import os as _os
        if _os.environ.get("PRELUDE_TOKEN_PROBE_DISABLED") == "1":
            return
        tok = _os.environ.get("CLAUDE_CODE_OAUTH_TOKEN")
        if not tok:
            return
        from api.claude_token_probe import (probe_claude_token,
                                            token_fingerprint)
        state, detail = await asyncio.to_thread(probe_claude_token, tok)
        await store.record_claude_token_probe(
            token_fingerprint(tok), state, detail, now_aware().isoformat())
        logger.info(f"[{job_id}] claude token probe: {state}"
                    + (f" ({detail})" if detail else ""))
    except Exception as e:  # noqa: BLE001 — D8 rule
        logger.debug(f"[{job_id}] claude token probe skipped: {e}")


async def _process_repo(job, store, fstore: FAQStore, astore, rk: str,
                        merge_rows: list, run_id: str, stats: dict,
                        ckpt: dict) -> None:
    from api.jobs.conflict_reconcile import _wiki_context
    ctx = _wiki_context(rk)
    if ctx is None:
        logger.warning(f"[{job.job_id}] faq: wiki context missing for {rk}")
        return
    repo_type, owner, repo, language, branch, storage_dir, repo_path, \
        _baseline, subfolder = ctx
    cfg = load_faq_config(repo_type, owner, repo)
    if not cfg.enabled:
        logger.info(f"[{job.job_id}] faq disabled for {rk}")
        for r in merge_rows:      # consume staged rows: no clustering (HR #10)
            await fstore.mark_ledger_done(r["event_id"], run_id,
                                          note="disabled")
        return

    # Step 0: reconcile (+ finalize any conflicts left half-done by a crash
    # after publish — resolve-first is idempotent, then clear).
    async with async_wiki_artifact_lock(rk):
        rec = await reconcile_artifacts(fstore, rk, storage_dir, cfg)
    await _finalize_conflict_leftovers(store, fstore, rk, stats)

    # Steps 2+3: merge (LLM #1) — skips itself when nothing is pending.
    if merge_rows or await fstore.has_decisions(run_id, rk):
        await run_merge_for_repo(fstore, rk, merge_rows, cfg, run_id=run_id,
                                 provider=job.provider,
                                 model=job.params_dict().get("model"))

    # Step 4: recompute scores (always).
    await recompute_repo_scores(astore, fstore, rk, cfg)

    # Step 5: state machine + admission plan (always).
    sm = await fstore.run_state_machine(rk, cfg)

    # Step 6: page generation (LLM #2), budget-capped, priority-ordered.
    selection = await _select_pages(fstore, rk, sm, rec, cfg)
    if selection and (not repo_path
                      or not await asyncio.to_thread(head_sha, repo_path)):
        logger.warning(f"[{job.job_id}] faq: no usable clone for {rk} — "
                       f"page generation deferred")
        selection = []
    for item in selection[:cfg.max_page_updates_per_run]:
        await _generate_one(job, store, fstore, rk, item, storage_dir,
                            repo_path, subfolder, cfg, stats, ckpt)

    # Step 6.5: zero-LLM Also-asked refresh for served pages whose variant
    # set changed below the rewrite threshold (user rule: merged phrasings
    # appear on the page at the next run, not months later).
    # Step 7: render artifacts (cheap; also clears rerender_needed).
    async with async_wiki_artifact_lock(rk):
        n = await refresh_variant_blocks(fstore, rk, storage_dir, cfg)
        if n:
            stats["variants_refreshed"] = stats.get("variants_refreshed", 0) + n
        await render_artifacts(fstore, rk, storage_dir, cfg)


async def _select_pages(fstore: FAQStore, rk: str, sm, rec, cfg) -> list:
    """§6 step-6 selection priority: (a0) missing served page → (a) conflict
    regen (capped) → (b) admissions → (c) stale-flagged → (d) new variants →
    (e) age. Each item: {"cluster_id", "kind", "route", "victim_id"}."""
    out, seen = [], set()

    def add(cid, kind, route=1, victim=None):
        if cid not in seen:
            seen.add(cid)
            out.append({"cluster_id": cid, "kind": kind, "route": route,
                        "victim_id": victim})

    for cid in rec.get("missing_served", []):
        add(cid, "missing")
    conflict_budget = cfg.max_conflict_regens_per_run
    rows = await fstore.list_clusters(rk)
    by_id = {r["id"]: r for r in rows}
    for r in rows:
        reasons = set(json.loads(r["regen_reasons"] or "[]"))
        if r["status"] == "served" and "conflict" in reasons \
                and conflict_budget > 0:
            add(r["id"], "conflict")
            conflict_budget -= 1
    for cand in sm.admissions:
        add(cand.cluster_id, "admission", cand.route, cand.victim_id)
    for r in rows:
        if r["status"] != "served":
            continue
        reasons = set(json.loads(r["regen_reasons"] or "[]"))
        if "stale" in reasons:
            add(r["id"], "stale")
    # (d) variants-based rewrite BEFORE (e) age (S5R #7 — §6 priority order).
    for r in rows:
        if r["status"] == "served" and r["variants_at_write"]:
            n = await fstore.variant_count(r["id"])
            if n - r["variants_at_write"] >= cfg.min_new_variants_for_rewrite:
                add(r["id"], "variants")
    for r in rows:
        if (r["status"] == "served" and cfg.page_max_age_days
                and r["page_written_at"]
                and r["page_written_at"] < _days_ago_iso(cfg.page_max_age_days)):
            add(r["id"], "age")
    return out


def _days_ago_iso(days: int) -> str:
    from datetime import timedelta
    return (utc_now() - timedelta(days=days)).isoformat()


async def _generate_one(job, store, fstore: FAQStore, rk: str, item: dict,
                        storage_dir: str, repo_path: str, subfolder: str,
                        cfg, stats: dict, ckpt: dict) -> None:
    row = await fstore.get_cluster(item["cluster_id"])
    if row is None or row["status"] == "archived":
        return
    reasons_at_start = sorted(set(json.loads(row["regen_reasons"] or "[]")))
    conflict_ids = list(json.loads(row["pending_conflict_ids"] or "[]"))
    variants = await _variant_texts(fstore, rk, row["id"])
    head = await asyncio.to_thread(head_sha, repo_path)   # off-loop (S5R #6)
    # SOURCE-ONLY generation (user hard rule): question in, source out.
    text = await generate_faq_answer(
        provider=job.provider, model=job.params_dict().get("model"),
        canonical=row["canonical"], variants=variants,
        repo_path=repo_path, head_sha=head)
    # Repair bare-filename citations to full repo-relative paths BEFORE the
    # gate (one pass), so a real-but-under-specified citation is fixed rather
    # than rejected; the published page then carries the full path.
    text, n_repaired = await asyncio.to_thread(
        repair_bare_citations, text, repo_path, head, subfolder)
    if n_repaired:
        logger.info(f"[{job.job_id}] faq repaired {n_repaired} bare "
                    f"citation(s) for {row['id']}")
    gate = await asyncio.to_thread(          # git-show per citation (S5R #6)
        validate_citations, text, repo_path, head, subfolder,
        min_chars=cfg.page_min_chars)
    if gate.ok:
        try:
            async with async_wiki_artifact_lock(rk):
                await publish_page(
                    fstore, storage_dir=storage_dir, cluster_row=row,
                    content=text, route=item.get("route", 1),
                    victim_id=item.get("victim_id"), wiki_commit=head,
                    cited_files=gate.cited_paths,
                    cleared_reasons=reasons_at_start,
                    cleared_conflict_ids=[], cfg=cfg, variants=variants)
        except PublicationConflict as e:
            logger.warning(f"[{job.job_id}] faq publish skipped (stale plan): {e}")
            return
        stats["pages"] += 1
        if item["kind"] == "admission":
            stats["promoted"] += 1
            if item.get("victim_id"):
                stats["demoted"] += 1
        # Conflict finalization (§6 order): resolve in jobs.db FIRST
        # (idempotent), THEN clear ONLY the ids that actually resolved
        # (S5R #1) — a transient jobs.db failure keeps its id pending, and
        # the step-0 sweep retries it next run.
        resolved_ok = await _resolve_conflicts(
            store, job.job_id, conflict_ids,
            ConflictStatus.RESOLVED_FIXED,
            {"action": "faq_page_regenerated",
             "reason": "FAQ page regenerated and passed the citation gate"})
        stats["conflicts_resolved"] += len(resolved_ok)
        if resolved_ok:
            await fstore.clear_conflict_state(row["id"], resolved_ok)
        await store.update_resume_context(job.job_id, {
            "phase": "pages", "run_id": ckpt["run_id"],
            "repos_done": sorted(ckpt["repos_done"]),
            "last_page": row["id"]})
        return
    if gate.unanswerable or not gate.ok:
        stats["gate_failures"] += 1
        failed = await fstore.record_failed_gen(row["id"])
        logger.info(f"[{job.job_id}] faq gate failed for {row['id']}: "
                    f"{gate.reason} (attempt {failed})")
        if (row["status"] == "served"
                and failed >= cfg.demote_after_failed_regens):
            if conflict_ids:
                await _decide_demotion(store, fstore, job, row, repo_path,
                                       storage_dir, subfolder, conflict_ids,
                                       cfg, stats)
            else:
                # Non-conflict rewrite kept failing (§6, S5R #5): keep the
                # page, drop the triggering reasons so it stops retrying
                # until a NEW trigger (stale flag / more variants) arrives.
                non_conflict = [r for r in reasons_at_start if r != "conflict"]
                await fstore.clear_regen_reasons(row["id"],
                                                 non_conflict or ["stale"])
                logger.info(f"[{job.job_id}] faq: {row['id']} rewrite keeps "
                            f"failing — page kept, triggers cleared")


async def _decide_demotion(store, fstore: FAQStore, job, row, repo_path,
                           storage_dir, subfolder, conflict_ids, cfg,
                           stats) -> None:
    """After the failure cap: DETERMINISTIC re-validation of the EXISTING page
    decides (§6, r3 #2) — an unverified report can never demote a page whose
    citations still hold."""
    import os
    page = os.path.join(faq_pages_dir(storage_dir), f"{row['slug']}.md")
    try:
        with open(page, encoding="utf-8") as f:
            existing = f.read()
    except OSError:
        existing = ""
    head = await asyncio.to_thread(head_sha, repo_path)
    still_valid = (await asyncio.to_thread(
        validate_citations, existing, repo_path, head, subfolder,
        min_chars=cfg.page_min_chars)).ok
    if still_valid:
        resolved_ok = await _resolve_conflicts(
            store, job.job_id, conflict_ids,
            ConflictStatus.DISMISSED_FALSE_ALARM,
            {"action": "faq_unsubstantiated",
             "reason": f"{cfg.demote_after_failed_regens} regen attempts could"
                       " not improve the page and its citations remain valid;"
                       " report unsubstantiated"})
        if resolved_ok:
            await fstore.clear_conflict_state(row["id"], resolved_ok)
    else:
        await fstore.demote_cluster(row["id"], cfg)
        stats["demoted"] += 1
        resolved_ok = await _resolve_conflicts(
            store, job.job_id, conflict_ids,
            ConflictStatus.RESOLVED_FIXED,
            {"action": "faq_page_removed",
             "reason": "existing citations no longer valid; page demoted "
                       "(removal is the fix)"})
        if resolved_ok:
            await fstore.clear_conflict_state(row["id"], resolved_ok)


async def _finalize_conflict_leftovers(store, fstore: FAQStore, rk: str,
                                       stats: dict) -> None:
    """Crash-after-publish sweep: a SERVED cluster holding pending_conflict_ids
    but no 'conflict' regen reason already published its fix — finish the
    resolve-then-clear ordering."""
    for r in await fstore.list_clusters(rk, "served"):
        cids = json.loads(r["pending_conflict_ids"] or "[]")
        reasons = set(json.loads(r["regen_reasons"] or "[]"))
        if cids and "conflict" not in reasons:
            resolved_ok = await _resolve_conflicts(
                store, "faq-finalize", cids, ConflictStatus.RESOLVED_FIXED,
                {"action": "faq_page_regenerated",
                 "reason": "finalized after restart"})
            stats["conflicts_resolved"] += len(resolved_ok)
            if resolved_ok:
                await fstore.clear_conflict_state(r["id"], resolved_ok)


async def _resolve_conflicts(store, job_id: str, conflict_ids: list,
                             status, resolution: dict) -> list:
    """Resolve conflicts in jobs.db; return ONLY the ids that succeeded or
    were already terminal (S5R #1). Failed ids stay pending in faq.db so the
    next run retries them."""
    from api.conflict_model import TERMINAL_CONFLICT_STATUSES
    ok = []
    for cid in conflict_ids:
        try:
            existing = await store.get_conflict(cid)
            if existing is None:
                ok.append(cid)      # gone → nothing to resolve, clearable
                continue
            if str(existing.status) in {str(t) for t in
                                        TERMINAL_CONFLICT_STATUSES} \
                    or getattr(existing.status, "value", existing.status) in {
                        getattr(t, "value", t)
                        for t in TERMINAL_CONFLICT_STATUSES}:
                ok.append(cid)      # already terminal → do NOT overwrite
                continue            # (HR #8: resolve is not idempotent)
            await store.resolve_conflict(cid, status=status, job_id=job_id,
                                         resolution=resolution)
            ok.append(cid)
        except Exception as e:  # noqa: BLE001
            logger.warning("faq: conflict %s resolve failed (kept "
                           "pending): %s", cid, e)
    return ok


async def _variant_texts(fstore: FAQStore, rk: str, cluster_id: str) -> list:
    return await fstore.variant_texts(cluster_id)


register(JobType.FAQ_MAINTENANCE, handle_faq_maintenance)
