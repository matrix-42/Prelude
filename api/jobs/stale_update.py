"""STALE_UPDATE handler.

Reads commits since the last stale-update run, asks the LLM which pages
need refreshing (informed by the mechanical source-file index), and
runs the LLM in-place updater on each. See `docs/SCHEDULER_UI.md` §10
Phase B and the prompts at `wiki_prompts/stale_update_*.md`.

Per-job state: stored in `generation.yaml` under `stale_update_state`
(both single-module and multi-module wikis). Legacy single-module wikis
without a `generation.yaml` fall back to `manifest.json` on read;
`save_wiki_state` creates `generation.yaml` on first write.

    stale_update_state:
      last_run_commit: "<sha>"
      last_run_at: "<iso>"

When unset, the baseline is the original generation commit captured
in `generation.yaml` (or `manifest.git.commit` for legacy wikis).
"""
from __future__ import annotations

import json
import logging
import os
import re
from typing import Any

from api import wiki_storage
from api.git_log import (
    GitError,
    changed_files_since,
    commits_since,
    diff_for_files,
    head_sha,
    is_git_repo,
    pull as _git_pull,
)
from api.job_model import (
    JobProgress,
    JobType,
    PreludeJob,
    now_aware,
    parse_repo_key,
)
from api.jobs import register
from api.wiki_markdown import EditError, apply_edits


logger = logging.getLogger(__name__)


DEFAULT_MAX_PAGES = 10
DEFAULT_MAX_CROSS_MODULE_PAGES = 5
SELECTOR_COMMIT_LIMIT = 50         # cap commit list shown to selector
DIFF_MAX_CHARS_PER_PAGE = 50_000   # cap diff per updater call


# ---------------------------------------------------------------------------
# Manifest-side state helpers
# ---------------------------------------------------------------------------

def _read_manifest_raw(repo_type, owner, repo, language) -> dict:
    """Return manifest.json contents as a dict, or {} if missing/corrupt."""
    path = wiki_storage.get_manifest_path(owner, repo, repo_type, language)
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        logger.warning(f"stale_update: failed to read manifest {path}: {e}")
        return {}


def _write_manifest_raw(repo_type, owner, repo, language, manifest: dict) -> None:
    path = wiki_storage.get_manifest_path(owner, repo, repo_type, language)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2)


def _baseline_commit(repo_type, owner, repo, language, branch=None) -> str | None:
    """Return the commit SHA the wiki was last brought up-to-date against.

    Falls back to the original generation commit if no stale_update_state
    has been recorded yet. None if no baseline at all.

    Phase 3/4: branch-aware — looks at the (repo, branch) storage dir.
    """
    storage_dir = wiki_storage.get_storage_dir(owner, repo, repo_type, language, branch)
    state = wiki_storage.load_wiki_state(storage_dir)
    if state.get("last_run_commit"):
        return state["last_run_commit"]
    # Fall back to original generation commit from generation.yaml or manifest.json
    import yaml as _yaml
    gen_path = os.path.join(storage_dir, "generation.yaml")
    if os.path.isfile(gen_path):
        try:
            with open(gen_path, encoding="utf-8") as f:
                gen = _yaml.safe_load(f) or {}
            git_info = gen.get("git") or {}
            commit = git_info.get("commit_sha") or git_info.get("commit")
            if commit:
                return commit
        except Exception:
            pass
    m = _read_manifest_raw(repo_type, owner, repo, language)
    git_m = m.get("git") or {}
    sha = git_m.get("commit_sha") or git_m.get("commit")
    if sha:
        return sha
    # Last resort: read HEAD from the repo path stored in generation.yaml.
    # Handles github repos where git info wasn't captured during generation.
    try:
        import yaml as _yaml
        gen_path = os.path.join(storage_dir, "generation.yaml")
        with open(gen_path, encoding="utf-8") as f:
            gen = _yaml.safe_load(f) or {}
        repo_path = (gen.get("init") or {}).get("repo_path")
        if repo_path:
            return head_sha(repo_path)
    except Exception:
        pass
    return None


def _record_stale_run(repo_type, owner, repo, language, head: str, branch=None) -> None:
    """Phase 3/4: branch-aware — records baseline in the (repo, branch) dir."""
    storage_dir = wiki_storage.get_storage_dir(owner, repo, repo_type, language, branch)
    wiki_storage.save_wiki_state(storage_dir, {
        "last_run_commit": head,
        "last_run_at": now_aware().isoformat(),
    })


# ---------------------------------------------------------------------------
# LLM JSON parsing — defensive
# ---------------------------------------------------------------------------

_JSON_FENCE_RE = re.compile(r"^```(?:json)?\s*\n(.*)\n```\s*$", re.DOTALL)


def _strip_json_fence(text: str) -> str:
    """LLMs sometimes wrap JSON in ```json ... ``` despite instructions.
    Strip the fence if present; return text unchanged otherwise."""
    text = text.strip()
    m = _JSON_FENCE_RE.match(text)
    return m.group(1).strip() if m else text


def _parse_llm_json(text: str) -> dict:
    """Parse the LLM's JSON output, tolerating common output noise."""
    text = _strip_json_fence(text)
    # Some models prepend a sentence then the JSON. Find the first `{`
    # and last matching `}` if direct parsing fails.
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        first = text.find("{")
        last = text.rfind("}")
        if first == -1 or last == -1 or last <= first:
            raise
        return json.loads(text[first:last + 1])


# ---------------------------------------------------------------------------
# Selector LLM call
# ---------------------------------------------------------------------------

def _format_commit_log(commits) -> str:
    """One-line-per-commit format suitable for prompt context."""
    if not commits:
        return "(no commits)"
    return "\n".join(
        f"- {c.short_sha} {c.author}: {c.subject}" for c in commits
    )


def _format_changed_files(files: list[str], cap: int = 200) -> str:
    if not files:
        return "(no changed files)"
    truncated = files[:cap]
    out = "\n".join(f"- {f}" for f in truncated)
    if len(files) > cap:
        out += f"\n... and {len(files) - cap} more"
    return out


def _format_candidate_block(candidates: dict[str, list[str]]) -> str:
    if not candidates:
        return "(no candidate pages — the changed files don't appear in any page's source list)"
    lines = []
    for page_id in sorted(candidates):
        sources = candidates[page_id][:8]
        suffix = "..." if len(candidates[page_id]) > 8 else ""
        lines.append(f"- `{page_id}` — sources: {', '.join(sources)}{suffix}")
    return "\n".join(lines)


async def _select_pages_to_update(
    *,
    job: PreludeJob,
    repo_path: str,
    storage_dir: str,
    candidate_pages: dict[str, list[str]],
    commits: list,
    changed_files: list[str],
    since_sha: str,
    head: str,
    max_pages: int = DEFAULT_MAX_PAGES,
) -> list[dict]:
    """Call the selector LLM. Returns sorted list of {page_id, priority, reason}."""
    from api.wiki_llm import call_llm
    from api import wiki_prompts

    params = job.params_dict()
    repo_display = params.get("repo", "<repo>")

    tmpl = wiki_prompts.load("stale_update_selector")
    prompt = tmpl.format(
        repo_display_name=repo_display,
        repo_root=repo_path,
        wiki_root=storage_dir,
        manifest_path=os.path.join(storage_dir, "manifest.json"),
        commit_count=len(commits),
        since_short=(since_sha[:8] if since_sha else "?"),
        head_short=(head[:8] if head else "?"),
        commit_log=_format_commit_log(commits),
        changed_files=_format_changed_files(changed_files),
        candidate_block=_format_candidate_block(candidate_pages),
        max_pages=max_pages,
    )

    raw = await call_llm(
        provider=job.provider, model=params.get("model"),
        prompt=prompt, cwd=repo_path, effort="medium",
    )
    parsed = _parse_llm_json(raw)
    to_update = parsed.get("to_update") or []
    if not isinstance(to_update, list):
        raise RuntimeError(f"selector returned malformed to_update: {to_update!r}")

    # Normalize, sort by priority ascending (1 highest), de-dup on page_id.
    seen: set[str] = set()
    out: list[dict] = []
    for entry in to_update:
        if not isinstance(entry, dict):
            continue
        pid = entry.get("page_id")
        if not isinstance(pid, str) or pid in seen:
            continue
        seen.add(pid)
        try:
            priority = int(entry.get("priority", 3))
        except (TypeError, ValueError):
            priority = 3
        out.append({
            "page_id": pid,
            "priority": max(1, min(5, priority)),
            "reason": entry.get("reason", "") or "",
        })
    out.sort(key=lambda e: (e["priority"], e["page_id"]))
    logger.info(
        f"[{job.job_id}] selector: {len(out)} pages selected "
        f"(summary: {parsed.get('summary', '')!r})"
    )
    return out


# ---------------------------------------------------------------------------
# Cross-module selector (Phase C)
# ---------------------------------------------------------------------------

async def _select_cross_module_pages(
    *,
    job: PreludeJob,
    repo_path: str,
    storage_dir: str,
    commits: list,
    changed_files: list[str],
    module_updates: list[str],
    since_sha: str,
    head: str,
    max_cross: int,
) -> list[dict]:
    """Call the cross-module selector. Returns [{page_id, priority, reason}].

    Returns [] immediately when the wiki is not multi-module or has no
    synthesis pages in pages/.
    """
    # Phase C only applies to real multi-module wikis.
    # Single-module (synthetic-root) and legacy flat wikis lack a modules/ dir.
    modules_dir = os.path.join(storage_dir, "modules")
    if not os.path.isdir(modules_dir) or not os.listdir(modules_dir):
        return []

    repo_pages_dir = os.path.join(storage_dir, "pages")
    if not os.path.isdir(repo_pages_dir):
        return []
    # Check for cross-module synthesis pages (any .md in pages/).
    has_synthesis = any(f.endswith(".md") for f in os.listdir(repo_pages_dir))
    if not has_synthesis:
        return []

    from api.wiki_llm import call_llm
    from api import wiki_prompts

    params = job.params_dict()
    tmpl = wiki_prompts.load("stale_update_cross_module_selector")

    module_block = (
        "\n".join(f"- {pid}" for pid in module_updates)
        if module_updates else "(none — all module pages were already current)"
    )

    prompt = tmpl.format(
        repo_display_name=params.get("repo", "<repo>"),
        repo_root=repo_path,
        wiki_root=storage_dir,
        repo_pages_dir=repo_pages_dir,
        commit_count=len(commits),
        since_short=(since_sha[:8] if since_sha else "?"),
        head_short=(head[:8] if head else "?"),
        commit_log=_format_commit_log(commits),
        changed_files=_format_changed_files(changed_files),
        module_updates_block=module_block,
        max_cross_module=max_cross,
    )

    raw = await call_llm(
        provider=job.provider, model=params.get("model"),
        prompt=prompt, cwd=repo_path, effort="medium",
    )
    parsed = _parse_llm_json(raw)
    to_update = parsed.get("to_update") or []
    out: list[dict] = []
    seen: set[str] = set()
    for entry in to_update:
        pid = entry.get("page_id")
        if not isinstance(pid, str) or not pid.startswith("__repo__") or pid in seen:
            continue
        seen.add(pid)
        try:
            priority = max(1, min(5, int(entry.get("priority", 3))))
        except (TypeError, ValueError):
            priority = 3
        out.append({
            "page_id": pid,
            "priority": priority,
            "reason": entry.get("reason", "") or "",
        })
    out.sort(key=lambda e: (e["priority"], e["page_id"]))
    logger.info(
        f"[{job.job_id}] cross-module selector: {len(out)} pages selected "
        f"(summary: {parsed.get('summary', '')!r})"
    )
    return out[:max_cross]


# ---------------------------------------------------------------------------
# Updater LLM call + edit application
# ---------------------------------------------------------------------------

async def _update_page_in_place(
    *,
    job: PreludeJob,
    page_id: str,
    page_path: str,
    existing_md: str,
    page_sources: list[str],
    page_diff: str,
    commits: list,
    repo_path: str,
    wiki_root: str,
    since_sha: str,
    head: str,
) -> str:
    """Call the updater LLM and return the new markdown. Raises on
    unrecoverable LLM output."""
    from api.wiki_llm import call_llm
    from api import wiki_prompts

    params = job.params_dict()
    tmpl = wiki_prompts.load("stale_update_in_place")
    prompt = tmpl.format(
        page_id=page_id,
        page_path=page_path,
        wiki_root=wiki_root,
        page_sources="\n".join(f"- {f}" for f in page_sources) or "(none)",
        commit_count=len(commits),
        since_short=(since_sha[:8] if since_sha else "?"),
        head_short=(head[:8] if head else "?"),
        commit_log=_format_commit_log(commits),
        page_diff=page_diff or "(no diff content for this page's sources)",
    )

    raw = await call_llm(
        provider=job.provider, model=params.get("model"),
        prompt=prompt, cwd=repo_path, effort="medium",
    )
    parsed = _parse_llm_json(raw)
    mode = parsed.get("mode")

    if mode == "full_rewrite":
        content = parsed.get("content")
        if not isinstance(content, str) or not content.strip():
            raise RuntimeError("full_rewrite missing or empty `content`")
        return content

    if mode == "edits":
        edits = parsed.get("edits") or []
        if not isinstance(edits, list):
            raise RuntimeError(f"edits is not a list: {edits!r}")
        if not edits:
            # No-op — page didn't actually need updating per the LLM.
            logger.info(f"[{job.job_id}] page {page_id}: no edits emitted, leaving unchanged")
            return existing_md
        try:
            return apply_edits(existing_md, edits)
        except EditError as e:
            raise RuntimeError(f"edit application failed: {e}") from e

    raise RuntimeError(f"unknown updater mode: {mode!r}")


# ---------------------------------------------------------------------------
# Resume bookkeeping
# ---------------------------------------------------------------------------

def _read_resume(job: PreludeJob) -> dict:
    raw = job.resume_context or "{}"
    try:
        ctx = json.loads(raw)
    except Exception:
        ctx = {}
    if not isinstance(ctx, dict):
        ctx = {}
    return ctx


# ---------------------------------------------------------------------------
# Handler
# ---------------------------------------------------------------------------

async def handle_stale_update(job: PreludeJob, store) -> None:
    """STALE_UPDATE entry point. Single async function; all I/O routes
    through wiki_storage / git_log / wiki_llm / wiki_markdown.

    Phase 3/4: when `params.branch` is set, the local checkout's actual
    HEAD branch is verified BEFORE pulling. A mismatch fails the job
    fast with a clear error — STALE_UPDATE must never update the wrong
    branch's wiki against another branch's commits.
    """
    params = job.params_dict()
    repo_type, owner, repo, language = parse_repo_key(job.repo_key)
    repo_path = params.get("local_path")
    max_pages = int(params.get("max_pages", DEFAULT_MAX_PAGES))
    expected_branch = (params.get("branch") or "").strip() or None

    if not repo_path or not os.path.isdir(repo_path):
        raise RuntimeError(
            f"STALE_UPDATE requires `local_path` to be a directory, got {repo_path!r}"
        )
    if not is_git_repo(repo_path):
        raise RuntimeError(f"STALE_UPDATE requires a git repo at {repo_path!r}")

    # Phase 3/4: branch-drift guard. We will not update the wiki for branch X
    # using commits from branch Y. For local repos and clones we inspect HEAD;
    # detached HEAD or any inability to read it is treated as a mismatch.
    if expected_branch:
        from api.branch_resolve import _local_head_branch
        actual = _local_head_branch(repo_path)
        if actual is None:
            raise RuntimeError(
                f"STALE_UPDATE branch drift: expected branch {expected_branch!r} "
                f"but local checkout at {repo_path!r} has no resolvable HEAD "
                f"(detached or not a git repo). Re-clone the repo on "
                f"{expected_branch!r} before re-running."
            )
        if actual != expected_branch:
            raise RuntimeError(
                f"STALE_UPDATE branch drift: expected branch {expected_branch!r} "
                f"but local checkout at {repo_path!r} is on branch {actual!r}. "
                f"Check out {expected_branch!r} (or regenerate the wiki for "
                f"{actual!r}) before re-running."
            )

    # Best-effort pull — non-fatal; all failure modes return False.
    # T1+T2: tokens are not in jobs.db params; load from the encrypted
    # secret store (if present) and inject ephemerally into git via
    # credential helper (token never written to .git/config).
    token = params.get("token") or None
    if not token:
        ct = await store.get_secret_ct(job.repo_key, "token")
        if ct:
            from api import secret_store
            token = secret_store.decrypt(ct)
    pulled = _git_pull(repo_path, token=token, repo_type=repo_type)
    if not pulled:
        logger.debug(f"[{job.job_id}] git pull skipped or failed — continuing with local HEAD")

    storage_dir = wiki_storage.get_storage_dir(owner, repo, repo_type, language, expected_branch)

    # Resume context: progress baseline.
    resume = _read_resume(job)
    pages_completed: list[str] = list(resume.get("pages_completed") or [])
    cross_completed: list[str] = list(resume.get("cross_completed") or [])
    selected_cached: list[dict] | None = resume.get("selected") or None
    cross_selected_cached: list[dict] | None = resume.get("cross_selected") or None

    # Initial seed of resume_context so transition(RATE_LIMITED) has
    # something to read. Real progress overwrites this on each step.
    await store.update_resume_context(job.job_id, {
        "phase": "starting",
        "pages_completed": pages_completed,
        "cross_completed": cross_completed,
        "selected": selected_cached,
        "cross_selected": cross_selected_cached,
    })

    # Determine baseline → HEAD.
    since_sha = _baseline_commit(repo_type, owner, repo, language, expected_branch)
    if not since_sha:
        raise RuntimeError(
            "No baseline commit recorded — was this repo generated under "
            "a version that captured git info?"
        )
    try:
        head = head_sha(repo_path)
    except GitError as e:
        raise RuntimeError(f"failed to resolve HEAD: {e}") from e

    if since_sha == head:
        logger.info(f"[{job.job_id}] up to date (HEAD == baseline {since_sha[:8]})")
        await store.update_progress(job.job_id, JobProgress(
            steps_total=1, steps_done=1,
            current_step="up to date — no commits since last run",
            pages_total=0, pages_completed=0, pages_done=[],
        ))
        return

    # Compute change set + candidate pages.
    try:
        changed = changed_files_since(repo_path, since=since_sha)
    except GitError as e:
        raise RuntimeError(f"git diff failed: {e}") from e

    if not changed:
        logger.info(f"[{job.job_id}] no file diff between {since_sha[:8]}..{head[:8]}")
        _record_stale_run(repo_type, owner, repo, language, head, expected_branch)
        return

    page_sources_index = wiki_storage.read_page_sources(
        owner, repo, repo_type, language, expected_branch,
    )
    candidate_pages = {
        pid: srcs for pid, srcs in page_sources_index.items()
        if any(s in changed for s in srcs)
    }

    commits = commits_since(
        repo_path, since=since_sha, limit=SELECTOR_COMMIT_LIMIT,
    )

    # ----- Selector phase (LLM) -----
    if selected_cached is None:
        await store.update_progress(job.job_id, JobProgress(
            steps_total=4, steps_done=1, current_step="selecting pages",
        ))
        selected = await _select_pages_to_update(
            job=job, repo_path=repo_path, storage_dir=storage_dir,
            candidate_pages=candidate_pages, commits=commits,
            changed_files=changed, since_sha=since_sha, head=head,
            max_pages=max_pages,
        )
        # Cap to max_pages (highest priority first).
        selected = selected[:max_pages]
        await store.update_resume_context(job.job_id, {
            "phase": "updating",
            "selected": selected,
            "pages_completed": pages_completed,
            "cross_completed": cross_completed,
            "since": since_sha,
            "head": head,
        })
    else:
        selected = list(selected_cached)
        logger.info(f"[{job.job_id}] resumed with cached selector output ({len(selected)} pages)")

    if not selected:
        logger.info(f"[{job.job_id}] selector returned 0 pages; nothing to update")
        _record_stale_run(repo_type, owner, repo, language, head, expected_branch)
        await store.update_progress(job.job_id, JobProgress(
            steps_total=4, steps_done=4,
            current_step="no pages required updating",
            pages_total=0, pages_completed=0, pages_done=[],
        ))
        return

    # ----- Per-page updater phase (LLM, one call per page) -----
    total = len(selected)
    for idx, entry in enumerate(selected, start=1):
        page_id = entry["page_id"]
        if page_id in pages_completed:
            continue  # resumed past this one
        existing_md = wiki_storage.read_page(owner, repo, repo_type, language, page_id, expected_branch)
        if not existing_md:
            logger.warning(
                f"[{job.job_id}] page {page_id} no longer exists on disk; skipping"
            )
            pages_completed.append(page_id)
            continue

        page_sources = page_sources_index.get(page_id, [])
        page_diff = diff_for_files(
            repo_path, since=since_sha, files=page_sources,
            max_chars=DIFF_MAX_CHARS_PER_PAGE,
        )

        page_path = wiki_storage._resolve_multi_page_path(storage_dir, page_id)

        await store.update_progress(job.job_id, JobProgress(
            steps_total=4, steps_done=2,
            current_step=f"updating {page_id} ({idx}/{total})",
            pages_total=total, pages_completed=len(pages_completed),
            pages_done=list(pages_completed),
        ))

        new_md = await _update_page_in_place(
            job=job, page_id=page_id, page_path=str(page_path),
            existing_md=existing_md, page_sources=page_sources,
            page_diff=page_diff, commits=commits, repo_path=repo_path,
            wiki_root=storage_dir, since_sha=since_sha, head=head,
        )
        # Write directly to the resolved path so read_page/save_page stay in sync.
        os.makedirs(os.path.dirname(str(page_path)), exist_ok=True)
        with open(str(page_path), "w", encoding="utf-8") as _f:
            _f.write(new_md)
        pages_completed.append(page_id)
        await store.update_resume_context(job.job_id, {
            "phase": "updating",
            "selected": selected,
            "pages_completed": pages_completed,
            "cross_completed": cross_completed,
            "since": since_sha,
            "head": head,
        })

    # ----- Phase C: Cross-module update pass -----
    max_cross = int(params.get("max_cross_module_pages", DEFAULT_MAX_CROSS_MODULE_PAGES))
    if cross_selected_cached is None:
        await store.update_progress(job.job_id, JobProgress(
            steps_total=5, steps_done=3,
            current_step="selecting cross-module pages",
            pages_total=total, pages_completed=len(pages_completed),
            pages_done=list(pages_completed),
        ))
        cross_selected = await _select_cross_module_pages(
            job=job, repo_path=repo_path, storage_dir=storage_dir,
            commits=commits, changed_files=changed,
            module_updates=list(pages_completed),
            since_sha=since_sha, head=head, max_cross=max_cross,
        )
        await store.update_resume_context(job.job_id, {
            "phase": "cross_module",
            "selected": selected,
            "pages_completed": pages_completed,
            "cross_selected": cross_selected,
            "cross_completed": cross_completed,
            "since": since_sha,
            "head": head,
        })
    else:
        cross_selected = list(cross_selected_cached)
        logger.info(
            f"[{job.job_id}] resumed cross-module with cached selector ({len(cross_selected)} pages)"
        )

    cross_total = len(cross_selected)
    for idx, entry in enumerate(cross_selected, start=1):
        page_id = entry["page_id"]
        if page_id in cross_completed:
            continue

        existing_md = wiki_storage.read_page(owner, repo, repo_type, language, page_id, expected_branch)
        if not existing_md:
            logger.warning(f"[{job.job_id}] cross-module page {page_id} missing; skipping")
            cross_completed.append(page_id)
            continue

        page_path = wiki_storage._resolve_multi_page_path(storage_dir, page_id)
        page_sources = page_sources_index.get(page_id, [])
        page_diff = diff_for_files(
            repo_path, since=since_sha, files=page_sources,
            max_chars=DIFF_MAX_CHARS_PER_PAGE,
        )

        await store.update_progress(job.job_id, JobProgress(
            steps_total=5, steps_done=4,
            current_step=f"updating cross-module {page_id} ({idx}/{cross_total})",
            pages_total=total + cross_total,
            pages_completed=len(pages_completed) + len(cross_completed),
            pages_done=list(pages_completed) + cross_completed,
        ))

        new_md = await _update_page_in_place(
            job=job, page_id=page_id, page_path=str(page_path),
            existing_md=existing_md, page_sources=page_sources,
            page_diff=page_diff, commits=commits, repo_path=repo_path,
            wiki_root=storage_dir, since_sha=since_sha, head=head,
        )
        os.makedirs(os.path.dirname(str(page_path)), exist_ok=True)
        with open(str(page_path), "w", encoding="utf-8") as _f:
            _f.write(new_md)
        cross_completed.append(page_id)
        await store.update_resume_context(job.job_id, {
            "phase": "cross_module",
            "selected": selected,
            "pages_completed": pages_completed,
            "cross_selected": cross_selected,
            "cross_completed": cross_completed,
            "since": since_sha,
            "head": head,
        })

    # ----- Done. Record new baseline. -----
    all_completed = len(pages_completed) + len(cross_completed)
    _record_stale_run(repo_type, owner, repo, language, head, expected_branch)
    await store.update_progress(job.job_id, JobProgress(
        steps_total=5, steps_done=5,
        current_step=f"updated {all_completed} pages",
        pages_total=total + cross_total,
        pages_completed=all_completed,
        pages_done=list(pages_completed) + cross_completed,
    ))
    logger.info(json.dumps({
        "event": "stale_update_complete",
        "job_id": job.job_id,
        "since": since_sha,
        "head": head,
        "commits_seen": len(commits),
        "files_changed": len(changed),
        "candidates": len(candidate_pages),
        "selected": len(selected),
        "completed": len(pages_completed),
        "cross_selected": cross_total,
        "cross_completed": len(cross_completed),
    }))


# Side-effect: register on import.
register(JobType.STALE_UPDATE, handle_stale_update)
