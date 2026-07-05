"""GENERATE_WIKI handler.

Bridges the new control plane (PreludeJob + JobStore) to the existing
generation pipeline (`run_wiki_generation`). The pipeline mutates a
`WikiJob` in-process; we mirror its progress into the JobStore at a
periodic cadence and on completion.

The full WikiJob → PreludeJob elimination is deferred. This slice
proves persistence + rate-limit handling work without rewriting the
500-line pipeline. The bridge is small and well-isolated.

Resume semantics
----------------
`reconstruct_resume_state(job, wiki_root)` applies the precedence rule:
  1. disk artifacts (most authoritative)
  2. generation.yaml (committed module list)
  3. resume_context (advisory hint for the in-progress module)

The pipeline's existing disk-scan logic in `run_wiki_generation` already
covers (1) and (2). The hint (3) is consulted by the new system when
spawning a resumed job — it bumps the job's priority and tags the run
as `RATE_LIMIT_RESUME`/`RETRY` via `trigger`. Because the pipeline reads
disk first, no behavioral change is needed there.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import asdict
from typing import Any, Optional

from api.job_model import (
    JobProgress,
    JobType,
    PreludeJob,
    StepRecord,
    now_aware,
    parse_repo_key,
)
from api.jobs import register


logger = logging.getLogger(__name__)


PROGRESS_POLL_INTERVAL_S = 1.0

# Completion-audit backfill chain cap: attempt 0 (the original run) may queue
# attempt 1, which may queue attempt 2; a page still missing after that is
# deterministic breakage — log loudly and stop instead of looping.
MAX_BACKFILL_ATTEMPTS = 2


def _wiki_job_to_progress(wiki_job: Any) -> JobProgress:
    """Translate a `wiki_generator.WikiJob` snapshot into JobProgress."""
    pages_done = [
        page_id
        for page_id, page in (wiki_job.pages or {}).items()
        if getattr(page, "status", "") == "completed"
    ]
    return JobProgress(
        steps_total=8,  # legacy pipeline has 8 nominal phases
        steps_done=int(round((wiki_job.progress_pct or 0.0) * 8)),
        current_step=wiki_job.current_step or "",
        step_log=[],
        pages_total=wiki_job.pages_total or 0,
        pages_completed=wiki_job.pages_completed or 0,
        pages_done=pages_done,
    )


def _wiki_job_to_resume_context(wiki_job) -> dict:
    """Snapshot the legacy WikiJob into the SCHEDULER.md resume_context shape.

    The handler-writes-resume_context-before-RateLimitError contract from
    `docs/SCHEDULER.md` §"Resume context" requires this. The legacy
    pipeline never updates a PreludeJob, so we mirror its in-memory
    state into the store's resume_context periodically. On
    `RateLimitError` the executor's `transition(RATE_LIMITED)` reads
    the latest snapshot from the row.
    """
    pages_done = [
        page_id
        for page_id, page in (wiki_job.pages or {}).items()
        if getattr(page, "status", "") == "completed"
    ]
    pages_pending = [
        page_id
        for page_id, page in (wiki_job.pages or {}).items()
        if getattr(page, "status", "") in ("pending", "generating")
    ]
    return {
        "current_module": getattr(wiki_job, "current_module", None),
        "current_step": wiki_job.current_step or "",
        "pages_done": pages_done,
        "pages_pending": pages_pending,
    }


async def _mirror_progress_loop(prelude_job_id: str, wiki_job_id: str, store):
    """Background task: every PROGRESS_POLL_INTERVAL_S, copy the live WikiJob
    snapshot into the store (both progress AND resume_context).

    resume_context is mirrored every tick — not only on rate-limit — so
    that whenever the executor catches RateLimitError, the latest
    checkpoint is already in the DB row. transition(RATE_LIMITED) sees
    it and persists; the executor passes resume_context=None per its
    own contract (see api.job_executor:_run RateLimitError branch).

    Cancelled by the caller when the run finishes (or via task.cancel)."""
    from api import wiki_generator
    try:
        while True:
            await asyncio.sleep(PROGRESS_POLL_INTERVAL_S)
            wj = wiki_generator._jobs.get(wiki_job_id)
            if wj is None:
                return
            try:
                await store.update_progress(prelude_job_id,
                                             _wiki_job_to_progress(wj))
                await store.update_resume_context(
                    prelude_job_id, _wiki_job_to_resume_context(wj),
                )
            except Exception:
                logger.exception(
                    f"[{prelude_job_id}] mirror write failed"
                )
            # If the legacy job reached a terminal state, stop polling.
            from api.wiki_generator import JobStatus as LegacyStatus
            if wj.status in (
                LegacyStatus.COMPLETED, LegacyStatus.FAILED,
                LegacyStatus.CANCELLED,
            ):
                return
    except asyncio.CancelledError:
        # Final flush on shutdown.
        from api import wiki_generator as wg
        wj = wg._jobs.get(wiki_job_id)
        if wj is not None:
            try:
                await store.update_progress(prelude_job_id,
                                             _wiki_job_to_progress(wj))
                await store.update_resume_context(
                    prelude_job_id, _wiki_job_to_resume_context(wj),
                )
            except Exception:
                pass
        raise


async def _generate_single_repo(
    *,
    params: dict,
    progress_cb=None,  # callable: (step_name: str, done: int, total: int) -> None
) -> None:
    """Core generation logic, callable directly without the job queue.

    The orchestrator's multi-module path uses this to avoid the
    parent-job-blocks-child-job deadlock described in
    docs/SCHEDULER.md §"Multi-module execution".

    Internally drives the legacy `run_wiki_generation` pipeline by
    constructing a transient WikiGenerateRequest + WikiJob entry. The
    legacy code's disk-scan resume covers prior-artifact recovery.
    """
    from api.wiki_generator import (
        WikiGenerateRequest, WikiJob, JobStatus as LegacyStatus,
        _jobs as _legacy_jobs, run_wiki_generation,
    )

    request = WikiGenerateRequest(**{
        k: v for k, v in params.items()
        if k in WikiGenerateRequest.model_fields
    })

    legacy_job_id = params.get("__legacy_job_id") or _new_legacy_id()
    legacy_job = WikiJob(
        job_id=legacy_job_id,
        owner=request.owner,
        repo=request.repo,
        repo_type=request.repo_type,
        repo_url=request.repo_url,
        local_path=request.local_path,
        provider=request.provider,
        model=request.model,
        language=request.language,
        branch=request.branch,  # Phase 3: branch is part of wiki identity
        # Subfolder scope (docs/SUBFOLDER_WIKI_DESIGN.md). "" = whole repo
        # (byte-identical to today). Threaded into every storage call so a
        # scoped wiki's pages land under its distinct identity dir.
        subfolder=request.subfolder,
        tier=request.tier,
        created_at=time.time(),
        updated_at=time.time(),
    )
    _legacy_jobs[legacy_job_id] = legacy_job

    try:
        await run_wiki_generation(legacy_job_id, request)
        if legacy_job.status == LegacyStatus.FAILED:
            raise RuntimeError(legacy_job.error or "wiki generation failed")
        if legacy_job.status == LegacyStatus.CANCELLED:
            raise asyncio.CancelledError()
    finally:
        # Best-effort progress flush via the cb so the caller can mirror the
        # final state (page counts, current_step) before returning.
        if progress_cb is not None:
            try:
                progress_cb(
                    legacy_job.current_step or "",
                    legacy_job.pages_completed or 0,
                    legacy_job.pages_total or 0,
                )
            except Exception:
                logger.exception("progress_cb on final flush failed")


def _new_legacy_id() -> str:
    import uuid
    return f"bridge-{uuid.uuid4()}"


def _purge_repo_artifacts(
    repo_type: str, owner: str, repo: str, language: str,
    branch: Optional[str] = None, subfolder: str = "",
) -> None:
    """Delete and recreate the wiki output directory for a repo.

    Idempotent — a missing directory is not an error. Called by
    handle_generate_wiki when force_rebuild=True is in job params.
    Phase 3: branch-aware — only purges the (repo, branch) wiki, never
    a sibling branch. `subfolder` (default '') scopes the identity dir so a
    whole-repo regen never purges a subfolder wiki (or vice versa).
    """
    import os
    import shutil
    from api import wiki_storage
    storage_dir = wiki_storage.get_storage_dir(
        owner, repo, repo_type, language, branch, subfolder)
    if os.path.isdir(storage_dir):
        shutil.rmtree(storage_dir, ignore_errors=False)
        logger.info(f"force_rebuild: purged {storage_dir}")
    os.makedirs(storage_dir, exist_ok=True)


def _purge_repo_artifacts_by_key(repo_key: str) -> None:
    """Delete and recreate the wiki output dir resolved DIRECTLY from a 5-part
    wiki key (`get_storage_dir_by_key`).

    Preferred over `_purge_repo_artifacts` wherever the caller holds the exact
    `repo_key`: the subfolder is hashed into the key's identity segment and
    cannot be reversed, so deriving the dir from the key (rather than re-deriving
    it from a possibly-divergent (branch, subfolder) pair) guarantees the purge
    targets exactly the wiki the key names — never a sibling scope. Idempotent.
    """
    import os
    import shutil
    from api import wiki_storage
    from api.faq_config import wiki_artifact_lock
    storage_dir = wiki_storage.get_storage_dir_by_key(repo_key)
    # Per-wiki artifact lock (FAQ_DESIGN §3.8): FAQ_MAINTENANCE runs under the
    # sentinel repo_key, so the active-job guard above cannot see it — the
    # flock (in a stable root OUTSIDE this dir) serializes purge vs an
    # in-flight FAQ publication on the same wiki.
    with wiki_artifact_lock(repo_key):
        if os.path.isdir(storage_dir):
            shutil.rmtree(storage_dir, ignore_errors=False)
            logger.info(f"force_rebuild: purged {storage_dir}")
        os.makedirs(storage_dir, exist_ok=True)


async def handle_generate_wiki(job: PreludeJob, store) -> None:
    """Top-level handler invoked by JobExecutor.

    Wires a progress-mirror task and runs the legacy pipeline. Errors
    (including RateLimitError raised by wiki_llm) propagate up to the
    executor, which transitions to RATE_LIMITED / FAILED appropriately.

    Artifact purging (force_rebuild) is handled at the API endpoint level
    before this handler is invoked, so job params never contain force_rebuild
    and resume/retry runs never accidentally re-purge partial progress.
    """
    from api import wiki_generator as wg

    params = job.params_dict()

    # T1: the raw token is NOT in jobs.db params. Load and decrypt it from
    # the secret store (if any was stored at trigger time) and inject into
    # the in-memory params for this run only. The dict is local to this
    # handler invocation — it is never re-persisted.
    if not params.get("token"):
        ct = await store.get_secret_ct(job.repo_key, "token")
        if ct:
            from api import secret_store
            pt = secret_store.decrypt(ct)
            if pt:
                params["token"] = pt

    # Bridge: reuse the PreludeJob's id as the legacy job_id so the legacy
    # /wiki/status endpoint and the legacy `_jobs` dict can be looked up
    # with the same id the new endpoints use.
    params["__legacy_job_id"] = job.job_id

    # Seed resume_context immediately so a RateLimitError raised before
    # the mirror's first tick still has a non-empty row to persist.
    # transition(RATE_LIMITED) requires either a kwarg or a non-null
    # row value — this guarantees the row.
    await store.update_resume_context(
        job.job_id,
        {"current_module": None, "current_step": "starting",
         "pages_done": [], "pages_pending": []},
    )

    # Spawn a mirror task to stream progress into the store while the
    # pipeline runs.
    mirror = asyncio.create_task(
        _mirror_progress_loop(job.job_id, job.job_id, store),
        name=f"mirror:{job.job_id}",
    )

    # Operational telemetry (docs/STATISTICS_SPEC.md §4) — best-effort,
    # never influences the job outcome (analytics.record swallows failures).
    from api import analytics
    import time as _time
    _t0 = _time.monotonic()
    await analytics.record(
        event_type=analytics.E.GENERATION_STARTED, source="worker",
        job_id=job.job_id, repo_key=job.repo_key,
        branch=params.get("branch"), subfolder=params.get("subfolder"),
        detail={"tier": params.get("tier") or "", "trigger": job.trigger.value})

    try:
        await _generate_single_repo(
            params=params,
            progress_cb=None,  # the mirror task handles progress
        )
    except Exception as e:
        from api.job_model import RateLimitError, RetryableError
        # Rate-limit/retryable are PAUSES, not terminal failures — only a
        # genuinely terminal error is a generation.failed fact.
        if not isinstance(e, (RateLimitError, RetryableError)):
            await analytics.record(
                event_type=analytics.E.GENERATION_FAILED, source="worker",
                job_id=job.job_id, repo_key=job.repo_key, outcome="failed",
                duration_ms=int((_time.monotonic() - _t0) * 1000),
                detail={"error": str(e)[:500]})
        raise
    else:
        wj_done = wg._jobs.get(job.job_id)
        pages_done = len(getattr(wj_done, "pages_done", []) or []) \
            if wj_done is not None else 0

        # Completion audit (docs/NO_LOST_PAGES_PLAN.md): planned pages that
        # never landed on disk (page-contained failures) get one automatic
        # backfill generation instead of waiting for a manual re-POST. The
        # successor is returned to the EXECUTOR, which enqueues it after
        # transitioning this job to COMPLETED — creating it here would hit
        # the idempotency check and attach to this still-RUNNING job.
        successor = None
        missing = []
        backfill_attempt = 0
        repaired = []
        try:
            from api import wiki_storage
            repaired = repair_page_hygiene(job.repo_key)
            missing = wiki_storage.audit_missing_pages(job.repo_key)
            backfill_attempt = int(params.get("backfill_attempt") or 0)
        except Exception:
            logger.exception(f"[{job.job_id}] completion audit failed")
        if missing and backfill_attempt >= MAX_BACKFILL_ATTEMPTS:
            logger.error(
                f"[{job.job_id}] {len(missing)} page(s) still missing after "
                f"{backfill_attempt} backfill attempt(s); giving up: "
                f"{missing[:20]}")
        elif missing:
            # T1: params_dict() re-reads the persisted row (never holds the
            # raw token — the in-memory injection above is local); strip
            # defensively anyway. The secret store re-injects at run time.
            clean = {k: v for k, v in job.params_dict().items()
                     if k != "token"}
            clean["backfill_attempt"] = backfill_attempt + 1
            successor = {
                "job_type": JobType.GENERATE_WIKI,
                "repo_key": job.repo_key,
                "provider": job.provider,
                "priority": job.priority,
                "params": clean,
            }
            logger.warning(
                f"[{job.job_id}] completion audit: {len(missing)} page(s) "
                f"missing ({missing[:20]}); queueing backfill attempt "
                f"{backfill_attempt + 1}")

        await analytics.record(
            event_type=analytics.E.GENERATION_COMPLETED, source="worker",
            job_id=job.job_id, repo_key=job.repo_key, outcome="ok",
            count_value=pages_done,
            duration_ms=int((_time.monotonic() - _t0) * 1000),
            # "requested", not "queued": the EXECUTOR enqueues after the
            # COMPLETED transition and may skip on IdempotencyConflict — the
            # actual outcome is its successor_enqueued/skipped log event and
            # the successor job row itself.
            detail={"missing_pages": len(missing),
                    "pages_repaired": len(repaired),
                    "backfill_requested": successor is not None})
        if successor is not None:
            return {"successor": successor}
    finally:
        mirror.cancel()
        try:
            await mirror
        except (asyncio.CancelledError, Exception):
            pass

        # Final progress snapshot from the legacy WikiJob, in case the
        # mirror was cancelled before its last poll.
        wj = wg._jobs.get(job.job_id)
        if wj is not None:
            try:
                await store.update_progress(
                    job.job_id, _wiki_job_to_progress(wj),
                )
            except Exception:
                logger.exception(f"[{job.job_id}] final progress flush failed")


def _scan_fences(lines):
    """CommonMark-ish stateful fence scan: an opener/closer has <=3 leading
    spaces and >=3 backticks; a closer must be at least as long as its
    opener. Indented ``` (4+ spaces) is literal code, not a fence.
    Returns (open_idx, info_string, open_len) for a fence left open at
    EOF, else (None, None, 0) — the closer must repeat at least open_len
    backticks (CommonMark)."""
    import re as _re
    open_idx, open_len, info = None, 0, None
    for i, ln in enumerate(lines):
        m = _re.match(r"^( {0,3})(`{3,})(.*)$", ln)
        if not m:
            continue
        ticks = len(m.group(2))
        if open_idx is None:
            # CommonMark: a backtick-fence info string may not contain
            # backticks — such a line is inline code, not an opener.
            if "`" in m.group(3):
                continue
            open_idx, open_len, info = i, ticks, m.group(3).strip()
        elif ticks >= open_len and not m.group(3).strip():
            open_idx, open_len, info = None, 0, None
    return open_idx, info, open_len


# Fence info-strings whose bodies cannot contain column-0 `# ` lines, so a
# markdown heading after the opener safely marks where the block ended.
# Code languages (python etc.) CAN contain col-0 `# comment` lines — for
# those — and for untyped ``` fences, whose content is arbitrary — an
# unclosed fence is closed at EOF instead of guessing mid-block.
_DIAGRAM_INFOS = ("mermaid", "plantuml", "dot", "graphviz")


# Mermaid diagram-type keywords the LLM sometimes writes AS the fence info
# string (```sequenceDiagram) instead of ```mermaid with the type inside.
# The renderer (src/components/Markdown.tsx) only fires the Mermaid component
# for info == "mermaid", so mistyped blocks display as raw text. Word-bounded
# so ```graphql etc. never match.
_MERMAID_TYPE_RE = __import__("re").compile(
    # A mermaid diagram type is either bare ("sequenceDiagram") or followed
    # by a space + args ("graph TD"). Require whitespace-or-end after the
    # keyword — NOT \b, which also matches a hyphen and would mis-retag
    # real fence languages like ```graph-tool / ```pie-chart-lib.
    r"^(sequenceDiagram|flowchart|graph|stateDiagram(?:-v2)?|erDiagram"
    r"|classDiagram|gantt|pie|journey|mindmap|timeline)(?=\s|$)",
    __import__("re").I)


def _retag_mermaid_fences(lines):
    """Rewrite ```<mermaidType> fences to ```mermaid with the type moved to
    the block's first line. Returns (lines, changed). Same CommonMark-ish
    pairing rules as _scan_fences."""
    import re as _re
    out = list(lines)
    changed = False
    open_idx, open_len = None, 0
    i = 0
    while i < len(out):
        m = _re.match(r"^( {0,3})(`{3,})(.*)$", out[i])
        if m:
            ticks = len(m.group(2))
            if open_idx is None:
                if "`" not in m.group(3):
                    info = m.group(3).strip()
                    if _MERMAID_TYPE_RE.match(info):
                        out[i] = m.group(1) + m.group(2) + "mermaid"
                        out.insert(i + 1, info)
                        changed = True
                        i += 1              # skip the inserted line
                    open_idx, open_len = i, ticks
            elif ticks >= open_len and not m.group(3).strip():
                open_idx, open_len = None, 0
        i += 1
    return out, changed


_CATALOG_ECHO_RE = __import__("re").compile(
    r"^(#{1,6})\s*All Context Pages\s*(?:\((?:for cross-linking|for "
    r"cross-referencing)\))?\s*#*\s*$", __import__("re").I)


def _strip_catalog_echo(lines):
    """Remove echoed '## All Context Pages (…)' sections — the {page_catalog}
    INPUT block from the compose/revise prompts that the LLM sometimes copies
    into its output (78 pages on the first deployed wiki). Fence-aware; the
    section body must LOOK like the catalog (first non-blank line is a
    '- [' link item) or it is left alone; deletion runs to the next heading
    of the same or higher level outside fences, else EOF.
    Returns (lines, changed)."""
    import re as _re
    out = []
    changed = False
    i = 0
    in_fence = False
    fence_len = 0
    fence_ch = "`"
    n = len(lines)
    while i < n:
        ln = lines[i]
        m_f = _re.match(r"^( {0,3})(`{3,}|~{3,})(.*)$", ln)
        if m_f:
            ch, t = m_f.group(2)[0], len(m_f.group(2))
            if not in_fence:
                if not (ch == "`" and "`" in m_f.group(3)):
                    in_fence, fence_len, fence_ch = True, t, ch
            elif ch == fence_ch and t >= fence_len \
                    and not m_f.group(3).strip():
                in_fence = False
        m = None if in_fence else _CATALOG_ECHO_RE.match(ln)
        if m:
            level = len(m.group(1))
            j = i + 1
            while j < n and not lines[j].strip():
                j += 1
            if j < n and lines[j].lstrip().startswith("- ["):
                # walk to the section end (fence-aware within the section)
                k = j
                sec_fence, sec_len, sec_ch = False, 0, "`"
                while k < n:
                    mf = _re.match(r"^( {0,3})(`{3,}|~{3,})(.*)$", lines[k])
                    if mf:
                        ch2, t = mf.group(2)[0], len(mf.group(2))
                        if not sec_fence:
                            if not (ch2 == "`" and "`" in mf.group(3)):
                                sec_fence, sec_len, sec_ch = True, t, ch2
                        elif ch2 == sec_ch and t >= sec_len \
                                and not mf.group(3).strip():
                            sec_fence = False
                    elif not sec_fence:
                        mh = _re.match(r"^(#{1,6})\s+\S", lines[k])
                        if mh and len(mh.group(1)) <= level:
                            break
                    k += 1
                while out and not out[-1].strip():
                    out.pop()                     # collapse blanks before it
                out.append("")
                changed = True
                i = k
                continue
        out.append(ln)
        i += 1
    return out, changed


def repair_page_hygiene(repo_key: str) -> list:
    """Deterministic content-hygiene repair for every page of a wiki —
    runs at the audit stage (completion audit + startup sweep), zero LLM.

    Fixes the two shipped-dirty classes found live 2026-07-03:
    1. Head contamination — whole-page ```markdown wrapper fences and
       narration preambles ("Here is the generated…") via
       wiki_generator._strip_llm_preamble (safe-by-default).
    2. Unclosed code fences — a fence left open at EOF swallows the rest
       of the page when rendered (live case: unclosed ```mermaid ate
       100-300 lines). For diagram-ish fences the closer is inserted
       before the first col-0 markdown heading after the opener (backing
       over blanks); for code-language fences it is appended at EOF
       (their bodies may legitimately contain col-0 `# ` lines).

    Writes are atomic (tmp + os.replace). Returns repo-relative paths of
    repaired files. Best-effort per file, idempotent, never removes
    content, never raises.
    """
    import glob
    import os
    import re as _re
    from api import wiki_storage
    from api.wiki_generator import _strip_llm_preamble

    repaired: list = []
    try:
        root = wiki_storage.get_storage_dir_by_key(repo_key)
        if not os.path.isdir(root):
            return []
        candidates = (glob.glob(os.path.join(root, "pages", "*.md"))
                      + glob.glob(os.path.join(root, "modules", "*", "pages",
                                               "*.md")))
        # Reserved synthetic modules are owned by their subsystem — hygiene
        # must not rewrite FAQ pages (FAQ_DESIGN §3.5, codex A8).
        sep = os.sep
        candidates = [
            c for c in candidates
            if not any(f"{sep}modules{sep}{m}{sep}" in c
                       for m in wiki_storage.RESERVED_SYNTHETIC_MODULES)]
        for path in candidates:
            try:
                with open(path, encoding="utf-8") as f:
                    original = f.read()
                content = _strip_llm_preamble(original)

                lines = content.split("\n")
                lines, echoed = _strip_catalog_echo(lines)
                lines, retagged = _retag_mermaid_fences(lines)
                if echoed or retagged:
                    content = "\n".join(lines)
                open_idx, info, open_len = _scan_fences(lines)
                if open_idx is not None:
                    closer = "`" * max(3, open_len)
                    close_at = None
                    lang = (info or "").split(None, 1)[0].lower() if info else ""
                    if lang in _DIAGRAM_INFOS:
                        for j in range(open_idx + 1, len(lines)):
                            if _re.match(r"^#{1,6}\s+\S", lines[j]):
                                close_at = j
                                break
                    if close_at is None:
                        lines.append(closer)
                    else:
                        while close_at > open_idx + 1 and \
                                not lines[close_at - 1].strip():
                            close_at -= 1
                        lines.insert(close_at, closer)
                    content = "\n".join(lines)

                if content != original:
                    tmp = path + ".hygiene.tmp"
                    with open(tmp, "w", encoding="utf-8") as f:
                        f.write(content)
                    os.replace(tmp, path)            # atomic
                    rel = os.path.relpath(path, root)
                    repaired.append(rel)
                    logger.warning(json.dumps({
                        "event": "page_hygiene_repaired",
                        "repo_key": repo_key, "page": rel}))
            except Exception:
                logger.exception(f"hygiene repair failed for {path}")
    except Exception:
        logger.exception(f"repair_page_hygiene({repo_key}) failed")
    return repaired


async def audit_backfill_sweep(store) -> int:
    """Startup safety net (codex chaos-review finding): a crash between a
    parent job's COMPLETED transition and its backfill-successor enqueue
    leaves audit-visible holes with NOTHING scheduled to retry them — the
    audit only runs at job completion. Re-run it here for every repo_key
    whose LATEST generate job is COMPLETED and enqueue the missing backfill.
    Idempotent (create_job attaches/conflicts on active jobs; clean wikis
    are a no-op). Returns the number of backfills enqueued."""
    from api import wiki_storage
    from api.job_model import JobStatus, Priority, TriggerType
    from api.job_store import IdempotencyConflict

    # Hygiene repair walks wikis ON DISK — a wiki with no job history
    # (generated before the job store, or restored from backup) still gets
    # repaired (live gap: the fortincm wiki had no GENERATE_WIKI rows and
    # the sweep skipped it entirely). Backfill enqueueing below still keys
    # off job rows, because a successor needs the original job's params.
    def _disk_keys() -> list:
        import os
        root = os.path.join(wiki_storage.get_prelude_root(), "wikicache")
        try:
            return [d for d in os.listdir(root)
                    if os.path.isdir(os.path.join(root, d))
                    and d.count("__") >= 3]
        except OSError:
            return []

    # Skip any wiki with an ACTIVE job: the executor may have already
    # restarted a rescued generation at boot, and repairing its pages
    # concurrently would race the generator's own writes (codex regression
    # review C2). Repair only quiescent wikis; an active job's OWN
    # completion audit repairs it when it finishes.
    # Unbounded distinct-key query (no LIMIT) so no active wiki is ever
    # missed by a paginated list (codex regression review C2 follow-up).
    active_keys = await store.active_repo_keys()
    for key in await asyncio.to_thread(_disk_keys):
        if key in active_keys:
            logger.info(f"hygiene sweep: skipping {key} (active job)")
            continue
        try:
            await asyncio.to_thread(repair_page_hygiene, key)
        except Exception:
            logger.exception(f"hygiene sweep failed for {key}")

    jobs = await store.list_jobs(job_type=JobType.GENERATE_WIKI, limit=500)
    latest: dict = {}
    for j in jobs:                       # newest-first per store ordering
        latest.setdefault(j.repo_key, j)
    enqueued = 0
    for key, j in latest.items():
        if j.status != JobStatus.COMPLETED:
            continue                     # active/failed have their own paths
        try:
            missing = await asyncio.to_thread(
                wiki_storage.audit_missing_pages, key)
        except Exception:
            continue
        if not missing:
            continue
        params = j.params_dict() or {}
        attempt = int(params.get("backfill_attempt") or 0)
        if attempt >= MAX_BACKFILL_ATTEMPTS:
            logger.error(
                f"startup audit: {key} has {len(missing)} missing page(s) "
                f"after {attempt} backfill attempt(s); NOT requeueing: "
                f"{missing[:10]}")
            continue
        clean = {k: v for k, v in params.items() if k != "token"}
        clean["backfill_attempt"] = attempt + 1
        try:
            s = await store.create_job(
                job_type=JobType.GENERATE_WIKI, repo_key=key,
                trigger=TriggerType.RETRY, priority=j.priority,
                provider=j.provider, params=clean)
            enqueued += 1
            logger.warning(json.dumps({
                "event": "startup_audit_backfill",
                "repo_key": key, "missing": len(missing),
                "successor_job_id": s.job_id}))
        except IdempotencyConflict:
            pass                         # an active job covers the scope
        except Exception:
            logger.exception(f"startup audit backfill failed for {key}")
    return enqueued


# Side-effect: register on import.
register(JobType.GENERATE_WIKI, handle_generate_wiki)
