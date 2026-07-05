"""
wiki_orchestrator.py — multi-module wiki generation.

Called from wiki_generator.run_wiki_generation() for every repo (outer call).
Single-repo wikis produce one synthetic root module; for those, repo-level
cross-module pages (architecture-overview.md, index.md) are skipped.

Storage layout produced:
  ~/.prelude/wikicache/<repo_key>/
    pages/
      index.md                  ← mechanical atlas (multi-module only)
      architecture-overview.md  ← LLM landing page (multi-module only)
    modules/
      <name>/
        manifest.json
        pages/
          index.md              ← module mechanical index
          page-1.md …
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from api.wiki_generator import WikiGenerateRequest, WikiJob

logger = logging.getLogger(__name__)


# ---- helpers ---------------------------------------------------------------


def _page_count_hint(module: dict) -> str | None:
    """Budget string for the structure prompt ("1-2", "6-7", …).
    Large tier returns None — the generator uses its own default formula."""
    if module["tier"] == "large":
        return None
    c = module["content_pages"]
    return f"{c}-{c + 1}"


_BACKLINK_RE = re.compile(r"^\[←[^\]]*\]\([^)]+\)\s*$", re.MULTILINE)
_REL_LINK_RE = re.compile(r"\]\(\.?/([^)/][^)]*)\)")
_MODULE_LINK_RE = re.compile(
    r"\[([^\]]+)\]\(\.?/?modules/([a-zA-Z0-9_-]+)(/[^)]*)?\)"
)


def _inline_module_index(module_name: str, module_index_path: Path) -> str:
    """Read a module's pages/index.md, rewrite its relative links so they
    work when inlined into the repo-level atlas, and strip the back-link."""
    if not module_index_path.is_file():
        return "_(module index missing)_"
    body = module_index_path.read_text(encoding="utf-8")
    body = _BACKLINK_RE.sub("", body).strip()
    if body.startswith("#"):
        lines = body.split("\n", 1)
        body = lines[1].lstrip("\n") if len(lines) > 1 else ""
    body = _REL_LINK_RE.sub(
        rf"](./modules/{module_name}/pages/\1)", body
    )
    body = re.sub(r"^## ", "### ", body, flags=re.MULTILINE)
    return body.strip()


def _write_repo_index(wiki_root: Path, results: list[dict],
                      repo_display_name: str) -> Path:
    """Write <repo_key>/pages/index.md — mechanical atlas inlining every
    module's own index."""
    generated = [r for r in results if r["module"]["tier"] != "skip"
                 and r["status"] == "completed"]
    skipped_names = [r["module"]["display_name"] for r in results
                     if r["module"]["tier"] == "skip"
                     or r["status"] != "completed"]

    lines = [
        f"# {repo_display_name}",
        "",
        "*Mechanical repo index — inlines every module's own index.*",
        "",
        "| Module | Tier | Files | Pages |",
        "|---|---|---:|---:|",
    ]
    for r in generated:
        m = r["module"]
        lines.append(
            f"| [{m['display_name']}](#{m['name']}) | {m['tier']} | "
            f"{m['file_count']} | {r['pages_completed']} |"
        )
    if skipped_names:
        lines += ["", f"_Not generated: {', '.join(skipped_names)}_"]
    lines += ["", "See `architecture-overview.md` for the cross-module narrative."]
    # FAQ-aware atlas (FAQ_DESIGN §3.5, codex A8): the atlas is rewritten from
    # source modules on every generation, so the FAQ link must be emitted HERE
    # (an externally-patched line would be clobbered). Rendered only when the
    # FAQ module exists on disk.
    faq_index = wiki_root / "modules" / "prelude-faq" / "pages" / "index.md"
    if faq_index.is_file():
        lines += ["", "**FAQ**: real questions asked about this repo, with "
                      "source-verified answers — see "
                      "[FAQ Index](../modules/prelude-faq/pages/index.md)."]

    for r in generated:
        m = r["module"]
        idx = wiki_root / "modules" / m["name"] / "pages" / "index.md"
        inlined = _inline_module_index(m["name"], idx)
        lines += ["", "---", "", f"## {m['display_name']}", "", inlined]

    dest = wiki_root / "pages" / "index.md"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text("\n".join(lines) + "\n", encoding="utf-8")
    logger.info(f"Repo mechanical index: {dest} ({dest.stat().st_size} bytes)")
    return dest


def _scrub_module_links(content: str, valid_modules: set[str]) -> str:
    """Normalise valid module links; drop links to modules not generated."""
    def _replace(m: re.Match) -> str:
        label, name = m.group(1), m.group(2).lower()
        if name in valid_modules:
            return f"[{label}](./modules/{name}/pages/index.md)"
        return label  # unlink — keep label as plain text

    return _MODULE_LINK_RE.sub(_replace, content)


def _collect_module_overviews(results: list[dict], wiki_root: Path,
                               max_chars_per_page: int = 2000,
                               max_pages: int = 3) -> str:
    """Collect overview text for each module.

    Reads architecture-overview.md first; if absent reads up to max_pages
    content pages (page-1.md … page-N.md).  More context lets the LLM
    identify all significant inter-module interactions.
    """
    chunks = []
    for r in results:
        m = r["module"]
        pages_dir = wiki_root / "modules" / m["name"] / "pages"
        parts: list[str] = []

        arch = pages_dir / "architecture-overview.md"
        if arch.is_file():
            parts.append(arch.read_text(encoding="utf-8", errors="replace")[:max_chars_per_page])

        if not parts or m.get("tier") != "large":
            # For small/medium modules, also read numbered pages for extra context
            for i in range(1, max_pages + 1):
                p = pages_dir / f"page-{i}.md"
                if p.is_file():
                    parts.append(p.read_text(encoding="utf-8", errors="replace")[:max_chars_per_page])

        body = "\n\n---\n\n".join(parts) if parts else "(no overview available)"
        chunks.append(f"## {m['display_name']}\n\n{body.strip()}\n")
    return "\n".join(chunks)


# ---- sub-module generation -------------------------------------------------


_LIVE_PROGRESS_POLL_S = 5  # how often the parent's pages_completed is refreshed


async def _generate_module(
    module: dict,
    request: "WikiGenerateRequest",
    repo_path: str,
    wiki_root: Path,
    parent_guidance: str | None = None,
    parent_job: "WikiJob | None" = None,
    base_pages: int = 0,
) -> dict:
    """Generate wiki for one module and return a result dict.

    Calls api.jobs.generate_wiki._generate_single_repo directly — does
    NOT spawn a sub-job through start_generation(). Reason: under the
    new job system the parent GENERATE_WIKI job holds the per-provider
    LLM lock for its full duration, so a queued sub-job would deadlock
    waiting for that lock. See docs/SCHEDULER.md §"Multi-module
    execution: no sub-jobs".

    If parent_job is given, a background poller keeps
    parent_job.pages_completed live as
    base_pages + <this module's sub-job pages_completed> while the module
    runs (the sub-job advances per page; without this the parent row stays
    frozen until the whole module finishes — a bad progress UX and it
    blinds the poison-pill reset that keys off forward progress).
    """
    import uuid as _uuid
    from api import wiki_storage, wiki_modules as wm
    from api.wiki_generator import _jobs as _legacy_jobs
    from api.jobs.generate_wiki import _generate_single_repo

    module_name = module["name"]
    module_path = str(Path(repo_path) / module["path"])
    # The module sub-wiki inherits the PARENT's resolved branch so its
    # storage key is 5-part (branch-aware) and the override below matches
    # the sub-job's branch-threaded storage calls. The module sub-job does
    # NOT re-resolve a branch (it's a local path), so this is the single
    # source of truth for the module's branch identity.
    parent_branch = getattr(parent_job, "branch", None) or getattr(request, "branch", None)
    # The parent's subfolder scope is folded into the module's synthetic repo
    # name so same-named modules of DIFFERENT scopes (same repo+branch) — e.g.
    # root-acme's `common` AND acme/fortincm's `common` — get DISTINCT override
    # keys + nested dirs (no cross-write). Whole-repo parent ("") ⇒ byte-
    # identical to today. The module sub-job itself keeps subfolder="" and
    # inherits the parent's scoped dir via the override below; the scope is
    # carried purely through this synthetic repo-name string.
    parent_subfolder = getattr(parent_job, "subfolder", "") or getattr(request, "subfolder", "")
    module_repo = wiki_storage.module_repo_name(
        request.repo, module_name, parent_branch, parent_subfolder,
    )
    flat_key = wiki_storage.make_module_key(
        request.repo_type, request.owner, request.repo, module_name,
        request.language, parent_branch, parent_subfolder,
    )
    nested = wiki_root / "modules" / module_name
    nested.mkdir(parents=True, exist_ok=True)
    wiki_storage.set_storage_dir_override(flat_key, str(nested))

    # Build the params dict that _generate_single_repo expects.
    # Use a sentinel job id so we can read the legacy WikiJob's final
    # state after the function returns.
    legacy_id = f"module-{module_name}-{_uuid.uuid4()}"
    params = {
        "owner": request.owner,
        # SAME synthetic repo name as the override key above, so the sub-job's
        # branch-threaded storage calls compute the matching key → hit the
        # override → write into `nested` (under the parent's scoped dir).
        "repo": module_repo,
        "repo_type": "local",
        "local_path": module_path,
        "provider": request.provider,
        "model": request.model,
        "language": request.language,
        # Carry the parent branch so every storage call in the module
        # sub-job threads it → 5-part key → hits the override above.
        "branch": parent_branch,
        "page_count": _page_count_hint(module),
        "__legacy_job_id": legacy_id,
    }
    # Forward the resolved guidance to sub-modules. custom_guidance (explicit UI
    # override) takes priority; parent_guidance is the outer job's resolved text
    # (from file). Without this, sub-modules look up guidance under the synthetic
    # repo name "Prelude_api" which has no file → guidance_used stays null even
    # though the parent repo had a guidance file.
    effective_guidance = request.custom_guidance or parent_guidance or None
    if effective_guidance:
        params["custom_guidance"] = effective_guidance

    # Forward the file-level filters so they apply per-module. Module sub-jobs
    # scan the module subdir, so basename patterns (e.g. '*Secret.py') match
    # anywhere; path-anchored patterns remain repo-relative (best-effort).
    if request.excluded_files:
        params["excluded_files"] = request.excluded_files
    if request.included_files:
        params["included_files"] = request.included_files

    t0 = time.time()
    status = "completed"
    error: str | None = None
    pages_done = 0
    # Multi-module is single-layer by design: a module's sub-dirs are
    # folders/packages, not their own nested wikis. Setting this flag
    # makes run_wiki_generation skip its multi-module branch even if the
    # module's tree happens to have ≥2 qualifying children.
    from api.wiki_generator import INSIDE_MULTI_MODULE
    from api.job_model import RateLimitError, RetryableError
    async def _poll_live_progress() -> None:
        # Mirror the in-flight sub-job's per-page count onto the parent so
        # the DB (via _mirror_progress_loop, which polls this same parent
        # object) shows live progress and the poison-pill reset can see it.
        while True:
            await asyncio.sleep(_LIVE_PROGRESS_POLL_S)
            sj = _legacy_jobs.get(legacy_id)
            if sj is not None:
                parent_job.pages_completed = base_pages + (sj.pages_completed or 0)

    poller = (
        asyncio.create_task(_poll_live_progress())
        if parent_job is not None else None
    )
    _token = INSIDE_MULTI_MODULE.set(True)
    try:
        try:
            await _generate_single_repo(params=params, progress_cb=None)
        except asyncio.CancelledError:
            status = "cancelled"
            raise
        except (RateLimitError, RetryableError):
            # Recoverable failure — propagate so the executor can
            # transition the parent job to RATE_LIMITED / PENDING-with-
            # retry-at and engage the auto-resume infrastructure.
            # Without re-raising here, the broad `except Exception`
            # below would swallow it, the orchestrator would log a
            # per-module failure, then continue trying the rest of the
            # modules — every one would hit the same wall and the
            # parent job would silently mark COMPLETED with partial
            # work. (User-reported, 2026-04-30: monthly-limit hit
            # mid-run, 13/119 pages, no auto-resume engaged.)
            raise
        except Exception as exc:
            status = "failed"
            error = str(exc)
    finally:
        # Stop the poller BEFORE the caller rolls up completed_pages, so it
        # can't overwrite the parent count with a stale base afterwards.
        if poller is not None:
            poller.cancel()
            try:
                await poller
            except (asyncio.CancelledError, Exception):
                pass
        INSIDE_MULTI_MODULE.reset(_token)
        wiki_storage.clear_storage_dir_override(flat_key)

    sub_job = _legacy_jobs.get(legacy_id)
    pages_done = sub_job.pages_completed if sub_job else 0
    if status == "completed" and sub_job is not None and sub_job.error:
        error = sub_job.error

    wall = time.time() - t0

    if status == "completed":
        idx_md = wm.render_mechanical_index(
            module, Path(module_path),
            module_wiki_dir=nested,
            repo_display_name=request.repo,
        )
        idx_path = nested / "pages" / "index.md"
        idx_path.parent.mkdir(parents=True, exist_ok=True)
        idx_path.write_text(idx_md, encoding="utf-8")

    return {
        "module": module,
        "status": status,
        "pages_completed": pages_done,
        "wall_s": wall,
        "error": error if status != "completed" else None,
    }


# ---- landing page ----------------------------------------------------------


async def _generate_landing(
    request: "WikiGenerateRequest",
    wiki_root: Path,
    results: list[dict],
) -> None:
    from api.wiki_llm import call_llm
    from api import wiki_prompts
    from api.wiki_generator import _strip_llm_preamble

    successful = [r for r in results if r["status"] == "completed"]
    if not successful:
        return
    roster = "\n".join(
        f"- {r['module']['display_name']} ({r['module']['tier']}, "
        f"{r['module']['file_count']} files)"
        for r in successful
    )
    overviews = _collect_module_overviews(successful, wiki_root)
    tmpl = wiki_prompts.load("arch_overview_repo")
    prompt = tmpl.format(
        repo_display_name=request.repo,
        module_roster=roster,
        module_overviews=overviews,
        dependency_edges="(not extracted)",
        language_name="English",
    )
    content = await call_llm(request.provider, request.model, prompt)
    content = _strip_llm_preamble(content)
    valid = {r["module"]["name"] for r in successful}
    content = _scrub_module_links(content, valid)

    dest = wiki_root / "pages" / "architecture-overview.md"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(content, encoding="utf-8")
    logger.info(f"Landing page written: {dest} ({dest.stat().st_size} bytes)")


# ---- main entry point ------------------------------------------------------


async def run_multi_module_wiki(
    job_id: str,
    job: "WikiJob",
    request: "WikiGenerateRequest",
    repo_path: str,
    modules: list[dict],
    git_info: dict | None = None,
) -> None:
    """Generate a multi-module wiki.  Called from run_wiki_generation() when
    ≥2 modules are detected.  Updates job status in-place; caller marks
    COMPLETED or FAILED."""
    from api import wiki_modules as wm
    from api import wiki_storage
    from api.wiki_generator import JobStatus

    wm.plan_all(modules)

    to_generate = [m for m in modules if m["tier"] != "skip"]
    total_pages = sum(m["pages_total"] for m in to_generate)
    job.pages_total = total_pages
    job.pages_completed = 0

    # The PARENT wiki storage dir is computed WITH the subfolder scope so a
    # subfolder wiki's modules nest under its distinct identity dir (and
    # whole-repo vs subfolder coexist). Modules themselves keep subfolder=""
    # (they inherit this parent dir via set_storage_dir_override). When
    # subfolder=="" this is byte-identical to the whole-repo dir.
    wiki_root = Path(wiki_storage.get_storage_dir(
        request.owner, request.repo, request.repo_type, request.language,
        request.branch,  # Phase 3: branch-aware storage dir
        getattr(request, "subfolder", ""),  # subfolder scope (part of identity)
    ))

    # Seed generation.yaml with discovery plan defaults if not already present.
    from api import wiki_storage as _ws
    _default = wm._default_generation_plan(
        owner=request.owner, repo=request.repo,
        repo_type=request.repo_type,
        repo_path=Path(repo_path), language=request.language,
        branch=(git_info or {}).get("branch") or getattr(request, "branch", None),
    )
    _ws.update_generation_yaml_safe(
        str(wiki_root),
        updates={},
        defaults=_default,
    )

    is_single_root = len(modules) == 1 and bool(modules[0].get("synthetic_root"))

    logger.info(
        f"[{job_id}] Multi-module: {len(to_generate)} modules, "
        f"{total_pages} pages total"
    )

    results: list[dict] = []
    completed_pages = 0

    for m in modules:
        if job.status == JobStatus.CANCELLED:
            break
        if m["tier"] == "skip":
            results.append({"module": m, "status": "skipped",
                            "pages_completed": 0, "wall_s": 0, "error": None})
            continue

        job.current_step = (
            f"Module {m['display_name']} ({m['tier']}, {m['file_count']} files)"
        )
        logger.info(f"[{job_id}] Starting module: {m['display_name']}")

        r = await _generate_module(m, request, repo_path, wiki_root,
                                   parent_guidance=job.guidance or None,
                                   parent_job=job, base_pages=completed_pages)
        results.append(r)
        completed_pages += r["pages_completed"]
        job.pages_completed = completed_pages
        job.progress_pct = min(0.9, completed_pages / total_pages) if total_pages else 0.5

        if r["status"] != "completed":
            logger.warning(
                f"[{job_id}] Module {m['display_name']} failed: {r['error']}"
            )

    # Repo-level cross-module pages — skipped for single synthetic-root wikis
    if not is_single_root:
        job.current_step = "Writing repo index"
        _write_repo_index(wiki_root, results, request.repo)

        job.current_step = "Generating landing page"
        await _generate_landing(request, wiki_root, results)

    # Persist git info into generation.yaml so the home page can show it.
    # stale_update_state is owned by the stale-update job; only seed defaults
    # here if absent (do not clobber real data from a concurrent stale update).
    if git_info:
        from api import wiki_storage as _ws
        _ws.update_generation_yaml_safe(
            str(wiki_root),
            updates={"git": git_info},
            defaults={"stale_update_state": {
                "last_run_commit": None,
                "pending_pages": [],
                "last_run_at": None,
            }},
        )

    # Summary log
    ok = sum(1 for r in results if r["status"] == "completed")
    total_wall = sum(r["wall_s"] for r in results)
    logger.info(
        f"[{job_id}] Multi-module done: {ok}/{len(to_generate)} modules OK, "
        f"{completed_pages} pages, {total_wall:.0f}s"
    )

    # Fail loudly when nothing was actually produced. Without this, an
    # all-modules-fail run (every module raised exceptions or finished
    # with pages_completed=0 — see the Claude CLI quota-wall scenario)
    # would leave run_multi_module_wiki returning normally and the
    # outer handler treating it as success, which transitions the
    # parent PreludeJob to COMPLETED with an empty wiki on disk.
    if to_generate and completed_pages == 0:
        first_err = next(
            (r["error"] for r in results if r.get("error")),
            "all modules produced 0 pages",
        )
        raise RuntimeError(
            f"multi-module generation produced no pages "
            f"({len(to_generate)} non-skip modules attempted): {first_err}"
        )
