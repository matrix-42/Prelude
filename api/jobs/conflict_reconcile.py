"""CONFLICT_RECONCILE handler — the global singleton job that reconciles
reported wiki<->source conflicts (see docs/CONFLICT_FEEDBACK_DESIGN.md).

Repo-less job: it scans EVERY pending conflict across all wikis in one pass;
each conflict carries its own repo_key, from which the wiki's context is
derived on demand. Fired by the sentinel-keyed global schedule that the Auto
Correction toggle controls. Serialized with GENERATE_WIKI / STALE_UPDATE via
the per-provider LLM lock (it is in LLM_JOB_TYPES), so it cannot edit a page
concurrently with a stale-update.

Two passes:
  1. DETERMINISTIC (no LLM): dismiss conflicts whose wiki/page no longer
     exists (`dismissed_invalid`). Cheap; runs for the whole queue first so a
     later rate-limit can't block deterministic cleanup.
  2. SOURCE + LLM verify/fix (capped per run): for each survivor, lease it,
     read the page + the cited source AT THE WIKI'S BASELINE COMMIT, and ask
     the LLM whether the page genuinely misdescribes that source. Only a
     confirmed generation-error is edited (via apply_edits + shrink-guard +
     atomic write). The report is UNTRUSTED — the source decides.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import tempfile
from typing import Optional

from api import wiki_storage
from api.conflict_model import ConflictStatus, is_safe_page_id
from api.job_model import (
    JobProgress, JobType, RateLimitError, RetryableError, parse_repo_key,
)
from api.jobs import register
from api.wiki_markdown import (
    HeadingAmbiguous, HeadingNotFound, apply_edits,
)
# Reuse the existing JSON parse, shrink guard, and baseline resolver.
from api.jobs.stale_update import (
    _baseline_commit, _parse_llm_json, _shrink_guard,
)

logger = logging.getLogger(__name__)

_MAX_PER_RUN = int(os.environ.get("PRELUDE_CONFLICT_MAX_PER_RUN", "25"))


def _safe_verify_error(e: BaseException, page_md: Optional[str] = None) -> str:
    """Analytics-safe rendering of a verify/fix failure (codex CR-001,
    branch risk review B3 round 2).

    Principle: never persist LLM-controlled text UNLESS it provably already
    exists in the wiki page on disk — then it is previously-persisted wiki
    content and adds zero new exposure. Concretely:

    - HeadingNotFound / HeadingAmbiguous: render the STRUCTURED
      `heading_path` attribute (never the interpolated message). Each
      element is kept verbatim only if it occurs as a substring of
      `page_md`; anything else (hallucinated target, smuggled secret) is
      replaced by a length placeholder. The mismatch case that matters for
      diagnosis (prod conflict #16: plain-text vs backticked heading) keeps
      its text — the plain form is a substring of the backticked heading.
    - json.JSONDecodeError: message is parser-generated (kind + line/col),
      safe to keep.
    - Everything else — including InvalidEditOp, whose messages interpolate
      whole LLM op fields — persists the exception TYPE ONLY; full text
      stays in the container log via logger.warning.

    Types are matched EXACTLY (no isinstance): a future subclass must opt
    in consciously rather than inherit the allowlist."""
    if type(e) in (HeadingNotFound, HeadingAmbiguous):
        path = getattr(e, "heading_path", None)
        if isinstance(path, list) and page_md:
            shown = [
                el if isinstance(el, str) and el in page_md
                else f"<not-in-page len={len(str(el))}>"
                for el in path
            ]
            return f"{type(e).__name__}: heading_path={shown!r}"[:300]
        return type(e).__name__
    if type(e) is json.JSONDecodeError:
        return f"{type(e).__name__}: {e}"[:300]
    return type(e).__name__


async def handle_conflict_reconcile(job, store) -> None:
    """Executor entrypoint — wraps the implementation with the terminal
    conflict_reconcile.failed analytics fact (pauses are not failures)."""
    from api import analytics
    from api.job_model import RateLimitError as _RLE, RetryableError as _RE
    try:
        await _handle_conflict_reconcile_impl(job, store)
    except Exception as e:
        if not isinstance(e, (_RLE, _RE)):
            await analytics.record(
                event_type=analytics.E.RECONCILE_FAILED, source="worker",
                job_id=job.job_id, outcome="failed",
                detail={"error": str(e)[:500]})
        raise


async def _handle_conflict_reconcile_impl(job, store) -> None:
    from api import analytics
    # Reclaim leases from a crashed/timed-out prior run, then seed resume.
    await store.recover_stale_leases()
    await store.update_resume_context(
        job.job_id, {"phase": "starting", "processed": []})

    await analytics.record(event_type=analytics.E.RECONCILE_STARTED,
                           source="worker", job_id=job.job_id)
    pending = await store.list_conflicts(
        status=ConflictStatus.PENDING.value, limit=2000)
    total = len(pending)
    await analytics.record(event_type=analytics.E.RECONCILE_QUEUE,
                           source="worker", job_id=job.job_id,
                           count_value=total)
    logger.info(f"[{job.job_id}] conflict reconcile: {total} pending")
    await store.update_progress(job.job_id, JobProgress(
        steps_total=1, steps_done=0,
        current_step=f"reconciling {total} conflict(s)",
        pages_total=total, pages_completed=0, pages_done=[]))

    async def _note_resolved(c, status, action=""):
        # repo_key attribution (codex U16 consult find): without it, no
        # consumer can say WHICH context a resolution belongs to.
        await analytics.record(
            event_type=analytics.E.CONFLICT_RESOLVED, source="worker",
            job_id=job.job_id, conflict_id=c.id, repo_key=c.repo_key,
            outcome=status.value, detail={"action": action})

    ctx_cache: dict = {}

    def ctx_for(repo_key):
        if repo_key not in ctx_cache:
            ctx_cache[repo_key] = _wiki_context(repo_key)
        return ctx_cache[repo_key]

    # ----- Pass 1: deterministic (no LLM) -----
    survivors = []  # (conflict, ctx, current_md)
    resolved = 0
    for c in pending:
        if not is_safe_page_id(c.page_id):
            await store.resolve_conflict(
                c.id, status=ConflictStatus.DISMISSED_INVALID, job_id=job.job_id,
                resolution={"action": "dismissed_invalid",
                            "reason": "unsafe page_id",
                            "phase": "deterministic"})
            await _note_resolved(c, ConflictStatus.DISMISSED_INVALID,
                                 "unsafe_page_id")
            resolved += 1
            continue
        if c.page_id.startswith("prelude-faq__"):
            # FAQ pages are owned by FAQ_MAINTENANCE — the wiki-oriented fixer
            # must never edit them (FAQ single-writer, FAQ_DESIGN §11).
            # Durable handoff: record the conflict id on the cluster; the
            # conflict row STAYS PENDING here and is resolved only after FAQ
            # publishes a regenerated page (completion-driven, r2 #4/r3 #2).
            # Derived artifacts (index/rankings) have no cluster: mark the
            # repo for artifact re-render and resolve immediately (r2 #5).
            handled = await _handoff_faq_conflict(store, job, c)
            if handled:
                resolved += 1
            continue
        ctx = ctx_for(c.repo_key)
        if ctx is None:
            await store.resolve_conflict(
                c.id, status=ConflictStatus.DISMISSED_INVALID, job_id=job.job_id,
                resolution={"action": "dismissed_invalid",
                            "reason": "wiki not found / unparseable repo_key",
                            "phase": "deterministic"})
            await _note_resolved(c, ConflictStatus.DISMISSED_INVALID,
                                 "wiki_not_found")
            resolved += 1
            continue
        current = _read_current_page(ctx, c.page_id)
        if current is None:
            await store.resolve_conflict(
                c.id, status=ConflictStatus.DISMISSED_INVALID, job_id=job.job_id,
                resolution={"action": "dismissed_invalid",
                            "reason": "page no longer exists",
                            "phase": "deterministic"})
            await _note_resolved(c, ConflictStatus.DISMISSED_INVALID,
                                 "page_missing")
            resolved += 1
            continue
        survivors.append((c, ctx, current))

    # ----- Pass 2: source + LLM verify/fix (capped) -----
    llm_done = 0
    for c, ctx, current in survivors:
        if llm_done >= _MAX_PER_RUN:
            logger.info(
                f"[{job.job_id}] per-run cap {_MAX_PER_RUN} reached; "
                f"{len(survivors) - llm_done} conflict(s) left pending")
            break
        if not await store.claim_conflict(c.id, job_id=job.job_id):
            continue  # claimed/processed elsewhere
        llm_done += 1
        # Re-read AFTER claiming: an earlier conflict in THIS run may have just
        # edited this same page, so the pass-1 snapshot can be stale — using it
        # would let a later fix silently clobber an earlier one. Processing is
        # sequential within the job, so the re-read sees the prior write.
        current = _read_current_page(ctx, c.page_id)
        if current is None:
            await store.resolve_conflict(
                c.id, status=ConflictStatus.DISMISSED_INVALID, job_id=job.job_id,
                resolution={"action": "dismissed_invalid",
                            "reason": "page disappeared before processing"})
            await _note_resolved(c, ConflictStatus.DISMISSED_INVALID,
                                 "page_disappeared")
            resolved += 1
            continue
        try:
            status, resolution, new_md = await _verify_and_fix(job, c, ctx, current)
            page_hash = _sha16(current)
            if new_md is not None and new_md != current:
                guarded = _shrink_guard(job.job_id, c.page_id, current, new_md)
                if guarded != current:
                    _atomic_write(_page_path(ctx, c.page_id), guarded)
                else:
                    status = ConflictStatus.DISMISSED_ALREADY_CORRECT
                    resolution = {"action": "dismissed_already_correct",
                                  "reason": "proposed edit rejected by shrink guard"}
            await store.resolve_conflict(
                c.id, status=status, resolution=resolution,
                last_checked_page_hash=page_hash, job_id=job.job_id)
            await _note_resolved(c, status,
                                 str(resolution.get("verdict") or ""))
            resolved += 1
        except (RateLimitError, RetryableError):
            await store.release_conflict_lease(c.id)  # back to pending
            await analytics.record(
                event_type=analytics.E.CONFLICT_DEFERRED, source="worker",
                job_id=job.job_id, conflict_id=c.id,
                detail={"reason": "rate_limited"})
            raise  # job-level: executor pauses/retries the whole run
        except Exception as e:  # per-conflict containment
            logger.warning(
                f"[{job.job_id}] conflict {c.id} verify/fix failed; leaving "
                f"pending: {e}")
            await store.release_conflict_lease(c.id)
            await analytics.record(
                event_type=analytics.E.CONFLICT_DEFERRED, source="worker",
                job_id=job.job_id, conflict_id=c.id,
                # Persist the actual exception (capped): with only the
                # "verify_failed" tag, prod conflict #16's 3-day stall
                # (2026-07-18) needed a live local repro to diagnose —
                # the real error lived solely in container logs.
                detail={"reason": "verify_failed",
                        "error": _safe_verify_error(e, page_md=current)})
        await store.update_progress(job.job_id, JobProgress(
            steps_total=1, steps_done=0,
            current_step=f"verified {llm_done} (resolved {resolved})",
            pages_total=total, pages_completed=resolved, pages_done=[]))

    logger.info(
        f"[{job.job_id}] conflict reconcile done: {total} examined, "
        f"{resolved} resolved, {llm_done} LLM-checked")
    await analytics.record(
        event_type=analytics.E.RECONCILE_COMPLETED, source="worker",
        job_id=job.job_id, outcome="ok", count_value=resolved,
        detail={"examined": total, "resolved": resolved,
                "llm_checked": llm_done})
    await store.update_progress(job.job_id, JobProgress(
        steps_total=1, steps_done=1,
        current_step=f"done — {resolved} resolved of {total}",
        pages_total=total, pages_completed=total, pages_done=[]))

    # One audit row per run (not per conflict — per-conflict history lives in
    # wiki_conflict_events). Skip empty nightly runs to keep the ledger clean.
    if total:
        from api.job_model import TriggerType
        from api import audit
        await audit.record(
            store, action=audit.A.CONFLICT_RECONCILE_RUN,
            actor_kind=("scheduler" if job.trigger == TriggerType.SCHEDULED
                        else "api"),
            detail={"examined": total, "resolved": resolved,
                    "llm_checked": llm_done, "still_pending": total - resolved},
            job_id=job.job_id,
        )


async def _verify_and_fix(job, c, ctx, current_md):
    """Ask the LLM whether the page misdescribes the BASELINE source, and fix
    only if so. Returns (status, resolution_dict, new_md_or_None). Raises on
    rate-limit/retryable (handled job-level) or on unrecoverable LLM output."""
    from api.wiki_llm import call_llm
    from api import wiki_prompts
    from api.git_log import citation_path, read_file_at_commit

    rt, ow, rp, lg, branch, storage_dir, repo_path, baseline = ctx[:8]
    subfolder = _ctx_subfolder(ctx)
    cpath = citation_path(c.source_ref)
    baseline_source = None
    if repo_path and baseline and cpath:
        # `git show <commit>:<path>` resolves <path> from the git ROOT regardless
        # of cwd/-C (read_file_at_commit shells `git -C repo_path show`). The
        # citation is SCOPE-relative for a scoped wiki, so it must be prefixed
        # with the subfolder to become CLONE-relative — otherwise git show reads
        # the wrong file (or nothing). repo_path (= scope_root) only steers which
        # .git is used; it still walks up to the clone root's .git. Whole-repo
        # ('' subfolder) → no prefix → byte-identical to pre-P6.
        show_path = f"{subfolder}/{cpath}" if subfolder else cpath
        baseline_source = read_file_at_commit(repo_path, baseline, show_path)

    tmpl = wiki_prompts.load("conflict_reconcile")
    prompt = tmpl.format(
        page_id=c.page_id,
        page_path=_page_path(ctx, c.page_id),
        page_md=current_md,
        baseline_short=(baseline[:8] if baseline else "?"),
        wiki_claim=c.wiki_claim or "(none)",
        source_truth=c.source_truth or "(none)",
        source_ref=c.source_ref or "(none)",
        note=c.note or "(none)",
        citation_path=cpath or "(none)",
        baseline_source=(baseline_source if baseline_source is not None
                         else "(source unavailable at baseline)"),
    )
    raw = await call_llm(
        provider=job.provider, model=job.params_dict().get("model"),
        prompt=prompt, cwd=(repo_path or None), effort="medium")
    parsed = _parse_llm_json(raw)
    verdict = (parsed.get("verdict") or "").strip()
    reason = (parsed.get("reason") or "")[:1000]

    if verdict == "no_discrepancy":
        return (ConflictStatus.DISMISSED_ALREADY_CORRECT,
                {"verdict": verdict, "reason": reason}, None)
    if verdict == "source_unavailable":
        return (ConflictStatus.DISMISSED_FALSE_ALARM,
                {"verdict": verdict, "reason": reason}, None)
    if verdict == "page_missing":
        return (ConflictStatus.DISMISSED_INVALID,
                {"verdict": verdict, "reason": reason}, None)
    if verdict == "fix":
        mode = parsed.get("mode")
        if mode == "full_rewrite":
            content = parsed.get("content")
            if not isinstance(content, str) or not content.strip():
                raise RuntimeError("fix/full_rewrite missing `content`")
            new_md = content
        elif mode == "edits":
            edits = parsed.get("edits") or []
            if not isinstance(edits, list):
                raise RuntimeError(f"edits is not a list: {edits!r}")
            if not edits:
                return (ConflictStatus.DISMISSED_ALREADY_CORRECT,
                        {"verdict": "no_discrepancy",
                         "reason": reason or "no edits emitted"}, None)
            new_md = apply_edits(current_md, edits)  # may raise EditError
        else:
            raise RuntimeError(f"fix with unknown mode: {mode!r}")
        return (ConflictStatus.RESOLVED_FIXED,
                {"verdict": verdict, "reason": reason, "mode": mode}, new_md)
    raise RuntimeError(f"unknown verdict: {verdict!r}")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _wiki_context(repo_key):
    """Return (repo_type, owner, repo, language, branch, storage_dir,
    repo_path, baseline, subfolder) for a conflict's wiki, or None if the
    wiki is gone / the key is unparseable.

    P6: the conflict's repo_key is the SCOPED 5-part key (the subfolder is
    hashed into its identity segment), so `subfolder_for_key` recovers the right
    scope from generation.yaml ('' for whole-repo). storage_dir + baseline + the
    page read are then scoped — a subfolder conflict never touches the whole-repo
    wiki's manifest/baseline/pages. Whole-repo ('') is byte-identical to before.

    `subfolder` is APPENDED last (not inserted) so the legacy positional
    contract is preserved: storage_dir stays at index 5, repo_path at 6,
    baseline at 7 — callers/tests that built the 8-tuple keep working, and
    `*_`-style unpacks ignore the new field. Reader helpers default it to ''.
    """
    try:
        rt, ow, rp, lg = parse_repo_key(repo_key)
    except Exception:
        return None
    try:
        branch = wiki_storage.branch_for_key(repo_key)
    except Exception:
        branch = None
    # Branch-as-identity: without a recoverable branch we cannot compute a
    # storage dir (make_repo_key would raise). Treat the wiki as unavailable
    # rather than crashing the reconcile run.
    if not branch:
        return None
    # P6 — recover the scope FAIL-CLOSED. A scoped conflict that silently fell
    # back to subfolder="" would target the WHOLE-REPO wiki (read its pages,
    # edit them, advance its baseline) — exactly the corruption we must prevent.
    # Mirror the P4 status cross-check: only TRUST a recovered subfolder when it
    # hashes back to the key's identity segment. If the key is provably scoped
    # (segment != branch_id(branch)) but we cannot recover a subfolder that
    # validates, the wiki is unavailable for this conflict (-> None ->
    # dismissed_invalid with a clear reason) rather than reading whole-repo.
    from api.job_model import _try_split_5part, branch_id as _bid, scope_id as _sid
    _split = _try_split_5part(repo_key)
    _key_seg = _split[3] if _split else None
    try:
        subfolder = wiki_storage.subfolder_for_key(repo_key)
    except Exception:
        subfolder = None  # recovery error — decide below against the key segment
    try:
        _is_scoped_key = _key_seg is not None and _key_seg != _bid(branch)
    except Exception:
        _is_scoped_key = _key_seg is not None
    if _is_scoped_key:
        # The key demands a non-empty scope. Refuse unless the recovered value
        # reproduces the exact identity segment.
        if not subfolder:
            return None
        try:
            if _sid(branch, subfolder) != _key_seg:
                return None
        except Exception:
            return None
    else:
        # Whole-repo key (segment == branch_id(branch)): the scope MUST be ''.
        # Cross-check the OTHER direction too — corrupt generation.yaml carrying
        # a non-empty init.subfolder must NOT redirect a whole-repo conflict into
        # a scoped dir. Force '' regardless of what subfolder_for_key returned
        # (and a recovery error/None also collapses to '') → byte-identical to
        # pre-P6.
        subfolder = ""
    storage_dir = wiki_storage.get_storage_dir(ow, rp, rt, lg, branch, subfolder)
    if not os.path.isdir(storage_dir):
        return None
    try:
        baseline = _baseline_commit(rt, ow, rp, lg, branch, subfolder)
    except Exception:
        baseline = None
    repo_path = None
    try:
        import yaml
        gen_path = os.path.join(storage_dir, "generation.yaml")
        if os.path.exists(gen_path):
            with open(gen_path, encoding="utf-8") as f:
                gen = yaml.safe_load(f) or {}
            repo_path = (gen.get("init") or {}).get("repo_path")
    except Exception:
        repo_path = None
    return (rt, ow, rp, lg, branch, storage_dir, repo_path, baseline, subfolder)


def _ctx_subfolder(ctx) -> str:
    """Recover the scope from a wiki ctx, defaulting to '' for a legacy 8-tuple
    (whole-repo). `subfolder` is the appended 9th element."""
    return ctx[8] if len(ctx) > 8 else ""


def _read_current_page(ctx, page_id):
    rt, ow, rp, lg, branch, *_ = ctx
    subfolder = _ctx_subfolder(ctx)
    try:
        return wiki_storage.read_page(ow, rp, rt, lg, page_id, branch, subfolder)
    except Exception:
        return None


def _page_path(ctx, page_id) -> str:
    storage_dir = ctx[5]  # storage_dir stays at index 5 (subfolder appended last)
    return str(wiki_storage._resolve_multi_page_path(storage_dir, page_id))


def _sha16(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()[:16]


def _atomic_write(path: str, content: str) -> None:
    d = os.path.dirname(path)
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
        os.replace(tmp, path)
    finally:
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except OSError:
            pass


# Side-effect: register on import.
async def _handoff_faq_conflict(store, job, c) -> bool:
    """Route a prelude-faq__* conflict to the FAQ subsystem (FAQ_DESIGN §11).

    Returns True when the conflict reached a terminal status here (resolved /
    dismissed); False when it was handed off and stays pending for FAQ to
    resolve on successful publish. Best-effort: any FAQ-side failure leaves
    the conflict pending for the next run (never breaks reconcile).
    """
    from api.faq_store import FAQStore, faq_db_exists
    slug = c.page_id[len("prelude-faq__"):]
    try:
        if slug in ("index", "rankings"):
            if faq_db_exists():
                _fs = await asyncio.to_thread(FAQStore)
                await _fs.set_rerender_needed(c.repo_key, True)
            await store.resolve_conflict(
                c.id, status=ConflictStatus.RESOLVED_FIXED, job_id=job.job_id,
                resolution={"action": "faq_artifact_rerender",
                            "reason": "derived FAQ artifact; re-rendered by "
                                      "the next FAQ_MAINTENANCE run",
                            "phase": "deterministic"})
            return True
        if not faq_db_exists():
            await store.resolve_conflict(
                c.id, status=ConflictStatus.DISMISSED_INVALID, job_id=job.job_id,
                resolution={"action": "dismissed_invalid",
                            "reason": "FAQ store absent",
                            "phase": "deterministic"})
            return True
        fstore = await asyncio.to_thread(FAQStore)
        cluster = await fstore.get_cluster_by_slug(c.repo_key, slug)
        if cluster is None:
            await store.resolve_conflict(
                c.id, status=ConflictStatus.DISMISSED_INVALID, job_id=job.job_id,
                resolution={"action": "dismissed_invalid",
                            "reason": "no FAQ cluster for page",
                            "phase": "deterministic"})
            return True
        already = c.id in json.loads(cluster["pending_conflict_ids"] or "[]")
        if not already:
            await fstore.add_regen_reason(cluster["id"], "conflict",
                                          conflict_id=c.id)
            logger.info(f"[{job.job_id}] handed off FAQ conflict #{c.id} "
                        f"to cluster {cluster['id']}")
        return False  # stays pending; FAQ resolves on publish
    except Exception as e:  # noqa: BLE001 — leave pending for next run
        logger.warning(f"[{job.job_id}] FAQ conflict handoff failed "
                       f"(#{c.id}, ignored): {e}")
        return False


register(JobType.CONFLICT_RECONCILE, handle_conflict_reconcile)
