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

import asyncio
import json
import logging
import os
import re
from typing import Any

from api import wiki_storage
from api.git_log import (
    GitError,
    PullStatus,
    changed_files_since,
    commits_since,
    diff_for_files,
    head_sha,
    is_git_repo,
    pull as _git_pull,
    repo_toplevel as git_log_repo_toplevel,
)
from api.job_model import (
    JobProgress,
    JobType,
    PreludeJob,
    RateLimitError,
    RetryableError,
    now_aware,
    parse_repo_key,
)
from api.jobs import register
from api.wiki_markdown import EditError, apply_edits


logger = logging.getLogger(__name__)


DEFAULT_MAX_PAGES = 30
DEFAULT_MAX_CROSS_MODULE_PAGES = 5
COMMIT_LOG_MAX_CHARS = 100_000     # char backstop on the formatted commit log
DIFF_MAX_CHARS_PER_PAGE = 50_000   # cap diff per updater call
SHRINK_GUARD_RATIO = 0.5           # reject updates that halve a page


def _shrink_guard(job_id: str, page_id: str, existing_md: str, new_md: str) -> str:
    """Reject an update that shrinks a page below SHRINK_GUARD_RATIO of its
    previous size — keep the original and warn.

    Live finding (job 630616b6): the cross-module updater full_rewrote the
    repo index down to ONLY the new module's section (41.7KB → 2.3KB, all 7
    existing module sections destroyed). Legitimate deletions (an obsolete
    API section) never halve a page; a >50% shrink is near-certainly the
    LLM emitting a fragment instead of the page. Mirrors the Phase 6
    revise_page guard (which keeps the original on >20% shrink).
    """
    if len(new_md) < SHRINK_GUARD_RATIO * len(existing_md):
        logger.warning(
            f"[{job_id}] page {page_id}: update shrank page "
            f"{len(existing_md)} → {len(new_md)} bytes (>"
            f"{int((1 - SHRINK_GUARD_RATIO) * 100)}% loss); rejecting — "
            "keeping existing content"
        )
        return existing_md
    return new_md


def _page_diff_with_fallback(
    repo_path: str, since_sha: str, page_id: str,
    page_sources: list, changed: list,
) -> tuple:
    """Return (page_diff, diff_scope) for the updater.

    Primary: diff restricted to the page's manifest filePaths. When that
    yields nothing (103/115 pages in the live case have EMPTY filePaths — the
    selector can pick them but a sources-only diff starves the updater of
    evidence), fall back to the diff of all changed files under the page's
    MODULE, so the updater sees real evidence instead of silently emitting
    "no edits". `__repo__` pages have no module — they get no fallback diff
    and rely on the selection reason + agentic investigation.
    """
    page_diff = diff_for_files(
        repo_path, since=since_sha, files=page_sources,
        max_chars=DIFF_MAX_CHARS_PER_PAGE,
    ) if page_sources else ""
    if page_diff.strip():
        return page_diff, "this page's source files"
    if page_id.startswith("__repo__") or "__" not in page_id:
        return "", "no per-file diff available — investigate with tools"
    mod = page_id.split("__", 1)[0]
    mod_files = [f for f in changed if f.startswith(f"{mod}/")]
    if not mod_files:
        return "", "no per-file diff available — investigate with tools"
    mod_diff = diff_for_files(
        repo_path, since=since_sha, files=mod_files,
        max_chars=DIFF_MAX_CHARS_PER_PAGE,
    )
    return mod_diff, (
        f"MODULE-scoped fallback: all {len(mod_files)} changed files under "
        f"`{mod}/` (this page's own source list matched nothing — only part "
        "of this diff may concern this page)"
    )


def _sources_to_repo_relative(page_id: str, sources: list) -> list:
    """Map a page's stored source paths to repo-root-relative paths.

    Multi-module generation records each page's `filePaths` relative to its
    MODULE root (the module subdir == module name, per
    wiki_modules.discover_modules where ``path == child dir name``). But
    git diffs are repo-root-relative, so a module page's sources never
    intersect the changed-file set without the module prefix — which made
    every per-page diff empty and the updater emit "no edits" on
    multi-module wikis. Repo-level (``__repo__…``) pages already carry
    repo-relative paths and are left untouched.

    KNOWN GAP (pre-existing, NOT introduced by subfolder/P6): a single
    SYNTHETIC-ROOT module (`wiki_modules` append-synthetic-root, ``path == "."``,
    name == repo slug) records its `filePaths` relative to the analysis root
    itself, so the slug prefix here (e.g. ``acme/gui/x.py``) does NOT intersect
    the root-relative changed files → the per-page diff is empty and the updater
    falls back to agentic investigation. This affects whole-repo AND scoped
    synthetic-root wikis identically. A precise fix needs PERSISTED module
    `path`/`synthetic_root` metadata the handler can read (generation does not
    persist it where this code can see it), so it is out of P6's subfolder scope
    and tracked separately; it is LLM-compensated today. The scoped MULTI-MODULE
    case (real module dirs, e.g. ``subrepo/gui``) is correct via this slug
    prefix combined with `--relative` at scope_root.
    """
    if page_id.startswith("__repo__"):
        return list(sources)
    mod = page_id.split("__", 1)[0]
    if not mod or mod == page_id:   # un-namespaced (flat wiki) — leave as-is
        return list(sources)
    return [f"{mod}/{s}" for s in sources]


def _require_scope_root(subfolder: str, scope_root: str, clone_root: str,
                        *, after_pull: bool = False) -> None:
    """Raise a clear RuntimeError if a scoped wiki's analysis root is missing.

    Called twice for a scoped run: BEFORE the pull (the subfolder may already be
    gone in the checkout) and AFTER it (a pull can delete the subfolder). Without
    this, a missing scope_root would diff to an empty change set and silently
    advance the baseline against a wiki whose source root no longer exists.
    """
    if os.path.isdir(scope_root):
        return
    when = "after the pull" if after_pull else "in the checkout"
    raise RuntimeError(
        f"STALE_UPDATE scope root does not exist {when}: subfolder "
        f"{subfolder!r} resolves to {scope_root!r}, which is not a directory "
        f"under the checkout at {clone_root!r}. The subfolder may have been "
        f"moved or deleted upstream — re-onboard the wiki."
    )


# ---------------------------------------------------------------------------
# Manifest-side state helpers
# ---------------------------------------------------------------------------

def _read_manifest_raw(repo_type, owner, repo, language, branch=None, subfolder="") -> dict:
    """Return manifest.json contents as a dict, or {} if missing/corrupt.

    Branch+scope-aware: reads from the 5-part (repo, branch, subfolder)
    storage dir. `subfolder` (default '') is a no-op for whole-repo wikis."""
    path = wiki_storage.get_manifest_path(owner, repo, repo_type, language, branch, subfolder)
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        logger.warning(f"stale_update: failed to read manifest {path}: {e}")
        return {}


def _write_manifest_raw(repo_type, owner, repo, language, manifest: dict, branch=None, subfolder="") -> None:
    path = wiki_storage.get_manifest_path(owner, repo, repo_type, language, branch, subfolder)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2)


def _baseline_commit(repo_type, owner, repo, language, branch=None, subfolder="") -> str | None:
    """Return the commit SHA the wiki was last brought up-to-date against.

    Falls back to the original generation commit if no stale_update_state
    has been recorded yet. None if no baseline at all.

    Phase 3/4: branch-aware — looks at the (repo, branch) storage dir.
    P6: `subfolder` (default '') scopes to the subfolder wiki's dir; '' is a
    byte-identical no-op (whole-repo). conflict_reconcile imports this; the new
    trailing param is optional so existing callers are unaffected.
    """
    storage_dir = wiki_storage.get_storage_dir(owner, repo, repo_type, language, branch, subfolder)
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
    m = _read_manifest_raw(repo_type, owner, repo, language, branch, subfolder)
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


def _record_stale_run(
    repo_type, owner, repo, language, head: str, branch=None,
    subfolder="", repo_path: str | None = None,
) -> None:
    """Phase 3/4: branch-aware — records baseline in the (repo, branch) dir.

    Also refreshes the `git:` block (commit sha/subject/author/date +
    generated_at) when `repo_path` is given: after a stale run the wiki
    content covers HEAD, so the displayed commit info (home page card)
    and the `generated_at` sync signature (skill clients re-pull on
    change) must advance with the baseline. Live finding: without this,
    the home page kept showing the May-18 commit after a run that
    absorbed 3 weeks of commits.

    P6: `subfolder` (default '', after branch / before repo_path) records the
    baseline into the SCOPED dir so a subfolder stale-update never advances the
    whole-repo wiki's baseline. `repo_path` passed by the caller is the
    CLONE_ROOT (capture_git_info documents the whole repo); '' is a no-op.
    """
    storage_dir = wiki_storage.get_storage_dir(owner, repo, repo_type, language, branch, subfolder)
    wiki_storage.save_wiki_state(storage_dir, {
        "last_run_commit": head,
        "last_run_at": now_aware().isoformat(),
    })
    if repo_path:
        try:
            from api.git_info import capture_git_info
            gi = capture_git_info(repo_path)
            if gi:
                wiki_storage.update_generation_yaml_safe(storage_dir, {"git": gi})
        except Exception as e:
            logger.warning(
                f"_record_stale_run: git-info refresh failed (non-fatal): {e}"
            )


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
    """Parse the LLM's JSON output, tolerating common output noise.

    Handles: code fences, a leading sentence before the JSON, AND trailing
    prose after the JSON object (or a second object) — the latter two are
    why a naive `json.loads` raises "Extra data". We decode the FIRST JSON
    value starting at the first `{` and ignore anything after it.
    """
    text = _strip_json_fence(text)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        first = text.find("{")
        if first == -1:
            raise
        # raw_decode parses one JSON value and returns where it ended,
        # tolerating trailing prose / a second object / braces in prose.
        obj, _end = json.JSONDecoder().raw_decode(text[first:])
        if not isinstance(obj, dict):
            raise ValueError("LLM JSON root is not an object")
        return obj


# ---------------------------------------------------------------------------
# Selector LLM call
# ---------------------------------------------------------------------------

def _format_commit_log(commits, max_chars: int = COMMIT_LOG_MAX_CHARS) -> str:
    """One-line-per-commit format suitable for prompt context.

    Char backstop (not a count cap): if the formatted log exceeds
    `max_chars`, the OLDEST lines are dropped and the omission is stated
    explicitly — never silent — so the selector knows its view is partial.
    """
    if not commits:
        return "(no commits)"
    lines = [f"- {c.short_sha} {c.author}: {c.subject}" for c in commits]
    text = "\n".join(lines)
    if len(text) <= max_chars:
        return text
    kept: list[str] = []
    size = 0
    for line in reversed(lines):          # keep the newest commits
        size += len(line) + 1
        if size > max_chars:
            break
        kept.append(line)
    kept.reverse()
    omitted = len(lines) - len(kept)
    return f"(… {omitted} earlier commits omitted for size …)\n" + "\n".join(kept)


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
    # Reserved synthetic modules (e.g. prelude-faq) are NOT evidence of a
    # multi-module wiki and are never stale-update targets (FAQ_DESIGN §3.5).
    from api.wiki_storage import RESERVED_SYNTHETIC_MODULES
    modules_dir = os.path.join(storage_dir, "modules")
    real_modules = [m for m in (os.listdir(modules_dir)
                                if os.path.isdir(modules_dir) else [])
                    if m not in RESERVED_SYNTHETIC_MODULES]
    if not real_modules:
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
    selection_reason: str = "",
    diff_scope: str = "this page's source files",
) -> str:
    """Call the updater LLM and return the new markdown. Raises on
    unrecoverable LLM output.

    `selection_reason` is the selector's per-page justification — forwarded
    so the updater can investigate agentically when the file-scoped diff is
    empty (manifest filePaths are incomplete on many pages). `diff_scope`
    tells the LLM what the supplied diff covers (page sources vs module
    fallback vs nothing).
    """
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
        page_diff=page_diff or "(no diff content — investigate with tools)",
        selection_reason=selection_reason or "(no reason recorded)",
        diff_scope=diff_scope,
    )

    # Up to 2 attempts: when apply_edits rejects the first attempt's
    # heading_path (LLM referenced a heading that doesn't exist), retry
    # ONCE with the error + the page's actual heading list appended.
    # Live finding (job 0dbec164): one mis-addressed edit on page 19/21
    # raised straight through and failed the whole job terminally.
    last_edit_error: EditError | None = None
    for attempt in (1, 2):
        attempt_prompt = prompt
        if last_edit_error is not None:
            headings = re.findall(r"^#{1,6} .+$", existing_md, flags=re.M)
            attempt_prompt = (
                f"{prompt}\n\n# PREVIOUS ATTEMPT FAILED\n\n"
                f"Your previous edits did not apply: {last_edit_error}\n\n"
                "The page's ACTUAL headings are:\n"
                + "\n".join(f"- {h}" for h in headings)
                + "\n\nRe-emit the corrected JSON (same output contract). "
                "Every heading_path entry must match the actual headings "
                "above EXACTLY (without the leading #s)."
            )
        raw = await call_llm(
            provider=job.provider, model=params.get("model"),
            prompt=attempt_prompt, cwd=repo_path, effort="medium",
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
                last_edit_error = e
                if attempt == 1:
                    logger.warning(
                        f"[{job.job_id}] page {page_id}: edits failed to apply "
                        f"({e}); retrying with heading list"
                    )
                    continue
                raise RuntimeError(
                    f"edit application failed after retry: {e}"
                ) from e

        raise RuntimeError(f"unknown updater mode: {mode!r}")

    raise RuntimeError("unreachable")  # loop always returns or raises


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

async def _flag_faq_citing(job, changed) -> None:
    """FAQ refresh hook (FAQ_DESIGN §11, source-only rule): served FAQ
    clusters whose gate-validated SOURCE citations intersect this update's
    changed files get flagged for regeneration by the next FAQ_MAINTENANCE
    run. Best-effort by contract: never creates faq.db, never fails
    STALE_UPDATE. Called on EVERY baseline-advance path that has changed
    files — six-point P3 found the empty-selection return skipped it, so a
    commit touching only FAQ-cited files (no wiki page selected) advanced
    the baseline and permanently lost the flag window."""
    try:
        from api.faq_store import FAQStore, faq_db_exists
        if changed and faq_db_exists():
            # Store construction opens sqlite + runs the schema (10s busy
            # timeout) — keep it OFF the event loop (S4R #7).
            _fstore = await asyncio.to_thread(FAQStore)
            _n_flagged = await _fstore.flag_citing_clusters(
                job.repo_key, list(changed), "stale")
            if _n_flagged:
                logger.info(f"[{job.job_id}] flagged {_n_flagged} FAQ "
                            f"cluster(s) for regen (changed source files)")
    except Exception as _faq_e:  # noqa: BLE001 — advisory channel only
        logger.warning(f"[{job.job_id}] FAQ flag hook failed (ignored): {_faq_e}")


async def _emit_baseline_advanced(store, job, since_sha, head, pages_updated):
    """One audit row per run when the baseline advances (see
    docs/AUDIT_LOG_DESIGN.md §4.3). actor from the job's trigger."""
    from api.job_model import TriggerType
    from api import audit
    await audit.record(
        store, action=audit.A.STALE_UPDATE_BASELINE,
        actor_kind=("scheduler" if job.trigger == TriggerType.SCHEDULED
                    else "api"),
        repo_key=job.repo_key,
        detail={"from": since_sha, "to": head, "pages_updated": pages_updated},
        job_id=job.job_id,
    )


async def _probe_and_record_token_expiry(store, job, clone_root: str,
                                         repo_type: str, token: str,
                                         token_version: str | None = None,
                                         ) -> None:
    """Best-effort: probe the token's expiry via its provider and record the
    outcome on the secret row. Success rewrites expires_at/verified_at and
    clears probe_error; failure records probe_error ONLY (a transient probe
    failure must not erase previously-learned expiry). See git_token_probe.

    `token_version` = the secret row's updated_at as read when THIS token
    was loaded (codex final gate #1): the write no-ops if the user has
    replaced the credential mid-job — this probe's outcome describes the
    OLD token and must not stamp the new one."""
    import os
    if os.environ.get("PRELUDE_TOKEN_PROBE_DISABLED") == "1":
        return                      # test hermeticity kill-switch (conftest)
    from api.git_token_probe import probe_expiry
    from api.job_model import now_aware

    def _remote_url() -> str | None:
        try:
            import subprocess
            r = subprocess.run(
                ["git", "-C", clone_root, "config", "--get", "remote.origin.url"],
                capture_output=True, text=True, timeout=5, check=False)
            return r.stdout.strip() or None
        except Exception:  # noqa: BLE001
            return None

    def _work():
        url = _remote_url()
        return probe_expiry(token, repo_type, url)

    # ONE total deadline (codex S3-S5 review #1): git-config lookup and the
    # HTTP probe share a single budget instead of stacking timeouts.
    expires_at, probe_error = await asyncio.wait_for(
        asyncio.to_thread(_work), timeout=6)
    now_iso = now_aware().isoformat()
    if probe_error is None:
        await store.set_secret_probe_meta(
            job.repo_key, "token",
            expires_at=expires_at, verified_at=now_iso, probe_error=None,
            expected_updated_at=token_version)
        logger.info(f"[{job.job_id}] token expiry probe: "
                    f"expires_at={expires_at or 'none reported'}")
    else:
        meta = await store.get_secret_meta(job.repo_key, "token") or {}
        await store.set_secret_probe_meta(
            job.repo_key, "token",
            expires_at=meta.get("expires_at"),
            verified_at=meta.get("verified_at"),
            probe_error=probe_error,
            expected_updated_at=token_version)
        logger.debug(f"[{job.job_id}] token expiry probe inconclusive: {probe_error}")


async def handle_stale_update(job: PreludeJob, store) -> None:
    """Executor entrypoint — wraps the implementation with the terminal
    stale_update.failed analytics fact (rate-limit/retryable = pauses, not
    failures; telemetry never changes the job outcome)."""
    from api import analytics
    try:
        await _handle_stale_update_impl(job, store)
    except Exception as e:
        if not isinstance(e, (RateLimitError, RetryableError)):
            await analytics.record(
                event_type=analytics.E.STALE_FAILED, source="worker",
                job_id=job.job_id, repo_key=job.repo_key, outcome="failed",
                detail={"error": str(e)[:500]})
        raise


async def _handle_stale_update_impl(job: PreludeJob, store) -> None:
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
    # Use the stored subfolder VERBATIM (no .strip()): it is already the
    # canonical normalized value that built the 5-part key. Stripping could alter
    # a name with significant whitespace → a different scope_id hash → wrong dir.
    # get_storage_dir/scope_id re-normalize it to match the key.
    subfolder = params.get("subfolder") or ""

    # Authoritative scope guard (fail-CLOSED). The job's repo_key segment encodes
    # the identity scope_id(branch, subfolder). Verify the RESOLVED
    # (expected_branch, subfolder) actually reconstructs it — this is the single
    # source of truth, independent of however params/scheduler/_enrich produced
    # the values. It catches: (a) a scoped key whose subfolder is empty/unset
    # (a recovery that failed validation upstream) — which would otherwise read+
    # write the WHOLE-REPO wiki; and (b) a wrong/corrupt subfolder (e.g. a stale
    # schedule's non-empty value that bypassed _enrich). Mirrors the P4 status /
    # conflict cross-check. Whole-repo keys: scope_id(branch,"")==branch_id==
    # segment → passes. Only enforced when the branch is known (5-part identity).
    from api.job_model import (
        _try_split_5part as _ts5, scope_id as _scope_id,
    )
    _p5 = _ts5(job.repo_key)
    if _p5 is not None and expected_branch:
        try:
            _ok = _scope_id(expected_branch, subfolder) == _p5[3]
        except Exception:
            _ok = False
        if not _ok:
            raise RuntimeError(
                f"STALE_UPDATE scope mismatch for {job.repo_key!r}: resolved "
                f"(branch={expected_branch!r}, subfolder={subfolder!r}) does not "
                f"reconstruct the key's identity segment {_p5[3]!r}. The wiki's "
                "subfolder scope is unrecoverable or inconsistent — re-onboard "
                "the repo so generation.yaml records init.subfolder."
            )

    if not repo_path or not os.path.isdir(repo_path):
        raise RuntimeError(
            f"STALE_UPDATE requires `local_path` to be a directory, got {repo_path!r}"
        )
    if not is_git_repo(repo_path):
        raise RuntimeError(f"STALE_UPDATE requires a git repo at {repo_path!r}")

    # P6 — two roots for a subfolder-scoped wiki:
    #   clone_root = the git checkout (where .git lives; the WHOLE repo)
    #   scope_root = clone_root/<subfolder> (the analysis root for this wiki)
    # repo_path (params.local_path) is AMBIGUOUS for a scoped wiki — clone_root
    # for a local onboard but scope_root for a remote one
    # (_enrich_scheduled_params fills it from init.repo_path = scope_root), so we
    # resolve the clone_root unambiguously with `git rev-parse --show-toplevel`.
    # GIT-METADATA ops (pull / HEAD / branch-drift / git-info) use clone_root
    # (whole repo); ANALYSIS ops (diff / selector / updater LLM cwd) use
    # scope_root.
    #
    # WHOLE-REPO (subfolder=='') is a true no-op: clone_root == scope_root ==
    # repo_path, and we DELIBERATELY skip the toplevel git call so the path is
    # byte-identical to pre-P6 (no extra subprocess, and callers that stub git
    # for the whole-repo flow are unaffected).
    if subfolder:
        try:
            clone_root = git_log_repo_toplevel(repo_path)
        except GitError as e:
            raise RuntimeError(
                f"STALE_UPDATE could not resolve the git toplevel of "
                f"{repo_path!r} for subfolder scope {subfolder!r}: {e}"
            ) from e
        scope_root = os.path.join(clone_root, subfolder)
        # PRE-pull scope check: a scoped wiki MUST have a real analysis root. Fail
        # with a clear error rather than diffing a non-existent dir (which would
        # yield empty changes and silently advance the baseline against a wiki
        # whose source root is gone). Re-checked AFTER the pull below, since a
        # pull can delete the subfolder.
        _require_scope_root(subfolder, scope_root, clone_root)
    else:
        clone_root = repo_path
        scope_root = repo_path

    # Phase 3/4: branch-drift guard. We will not update the wiki for branch X
    # using commits from branch Y. For local repos and clones we inspect HEAD;
    # detached HEAD or any inability to read it is treated as a mismatch.
    if expected_branch:
        from api.branch_resolve import _local_head_branch
        # Branch is a property of the whole checkout → resolve at clone_root.
        actual = _local_head_branch(clone_root)
        if actual is None:
            raise RuntimeError(
                f"STALE_UPDATE branch drift: expected branch {expected_branch!r} "
                f"but local checkout at {clone_root!r} has no resolvable HEAD "
                f"(detached or not a git repo). Re-clone the repo on "
                f"{expected_branch!r} before re-running."
            )
        if actual != expected_branch:
            raise RuntimeError(
                f"STALE_UPDATE branch drift: expected branch {expected_branch!r} "
                f"but local checkout at {clone_root!r} is on branch {actual!r}. "
                f"Check out {expected_branch!r} (or regenerate the wiki for "
                f"{actual!r}) before re-running."
            )

    # Best-effort pull — non-fatal; all failure modes return False.
    # T1+T2: tokens are not in jobs.db params; load from the encrypted
    # secret store (if present) and inject ephemerally into git via
    # credential helper (token never written to .git/config).
    token = params.get("token") or None
    # `token_version` = the secret row's updated_at at the moment THIS run
    # loaded the credential. Every metadata write below (probe outcome,
    # auth_fail_count) is guarded on it, so a token replaced mid-job never
    # inherits the old credential's health record (codex final gate #1).
    token_version: str | None = None
    if not token:
        ct = await store.get_secret_ct(job.repo_key, "token")
        if ct:
            from api import secret_store
            token = secret_store.decrypt(ct)
            meta_now = await store.get_secret_meta(job.repo_key, "token")
            token_version = (meta_now or {}).get("updated_at")
    # Git-metadata ops run at clone_root (the whole checkout). The shared clone
    # is serialized against sibling-scope STALE_UPDATE/CONFLICT_RECONCILE jobs by
    # the executor's per-provider LLM lock (job_executor._run_with_provider_lock
    # + jobs.LLM_JOB_TYPES) — there is a single provider, so two LLM jobs never
    # run concurrently and no two scoped jobs can `git pull` clone_root at once.
    # Hence no separate per-clone_root lock is needed here.
    try:
        head_before_pull = head_sha(clone_root)
    except GitError:
        head_before_pull = None
    pull_status = _git_pull(clone_root, token=token, repo_type=repo_type)
    try:
        head_after_pull = head_sha(clone_root)
    except GitError:
        head_after_pull = None
    moved = (
        f"{(head_before_pull or '?')[:8]} -> {(head_after_pull or '?')[:8]}"
        if head_before_pull != head_after_pull
        else f"{(head_after_pull or '?')[:8]} (unchanged)"
    )
    # INFO-level so every run is observable: this is the line whose absence let
    # a failing pull masquerade as "up to date" for 6 days. Token presence is
    # logged as a bool only — never the token itself.
    logger.info(
        f"[{job.job_id}] git pull {pull_status.value} | repo_type={repo_type} | "
        f"token={'yes' if token else 'no'} | HEAD {moved}"
    )
    if pull_status in (PullStatus.FAILED, PullStatus.AUTH_OR_PERMISSION):
        kind = ("credential rejected (token likely expired/revoked)"
                if pull_status == PullStatus.AUTH_OR_PERMISSION
                else "network/timeout")
        logger.warning(
            f"[{job.job_id}] git pull failed [{kind}] — local HEAD "
            f"may be stale; will not report a clean up-to-date if nothing changed"
        )

    # Consecutive-auth-failure counter (design section 4 ruling): expiry can
    # be unknowable (old GitLab, classic GitHub tokens), but repeated AUTH
    # failures still light the "token needs update" banner. Counter lives on
    # the secret row (metadata-only UPDATE; no row -> no-op). AUTH bumps it,
    # a successful pull resets it, network failures leave it alone.
    # Fail-open: bookkeeping must never affect the job (danger zone D4 rule).
    if pull_status in (PullStatus.OK, PullStatus.AUTH_OR_PERMISSION):
        try:
            await store.record_secret_auth_result(
                job.repo_key, "token",
                failed=(pull_status == PullStatus.AUTH_OR_PERMISSION),
                expected_updated_at=token_version)
        except Exception as e:  # noqa: BLE001
            logger.debug(f"[{job.job_id}] auth-failure bookkeeping skipped: {e}")

    # Opportunistic token-expiry probe (token-expiry design section 2, problem 2;
    # danger zone D4): rides the pull we just did, HARD fail-open — any probe
    # outcome, including an exception, must leave this job untouched.
    if token:
        try:
            await _probe_and_record_token_expiry(
                store, job, clone_root, repo_type, token,
                token_version=token_version)
        except Exception as e:  # noqa: BLE001 — D4 rule
            logger.debug(f"[{job.job_id}] token expiry probe skipped: {e}")

    # POST-pull scope check: the pull may have removed the subfolder upstream.
    # Re-validate so a pulled-away scope fails with the clear diagnostic instead
    # of diffing a missing dir and advancing the baseline. (No-op for whole-repo:
    # scope_root == clone_root which we already confirmed is a git work tree.)
    if subfolder:
        _require_scope_root(subfolder, scope_root, clone_root, after_pull=True)

    storage_dir = wiki_storage.get_storage_dir(owner, repo, repo_type, language, expected_branch, subfolder)

    # Resume context: progress baseline.
    resume = _read_resume(job)
    pages_completed: list[str] = list(resume.get("pages_completed") or [])
    # Explicit per-page outcome accounting (codex cp1 #4 / spec §4):
    # "processed" (pages_completed, resume marker) no longer masquerades as
    # "updated" — analytics carries updated/unchanged/rejected/failed counts.
    _n_updated = _n_unchanged = _n_rejected = _n_failed = 0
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

    # Determine baseline → HEAD. Baseline lives in the SCOPED dir; HEAD is a
    # whole-repo fact → clone_root.
    since_sha = _baseline_commit(repo_type, owner, repo, language, expected_branch, subfolder)
    if not since_sha:
        raise RuntimeError(
            "No baseline commit recorded — was this repo generated under "
            "a version that captured git info?"
        )
    try:
        head = head_sha(clone_root)
    except GitError as e:
        raise RuntimeError(f"failed to resolve HEAD: {e}") from e

    from api import analytics
    await analytics.record(
        event_type=analytics.E.STALE_STARTED, source="worker",
        job_id=job.job_id, repo_key=job.repo_key, branch=expected_branch,
        subfolder=subfolder, commit_sha=head,
        detail={"since": since_sha, "pull": pull_status.value
                if hasattr(pull_status, "value") else str(pull_status)})

    if since_sha == head:
        if pull_status in (PullStatus.FAILED, PullStatus.AUTH_OR_PERMISSION):
            # The remote was never contacted, so HEAD == baseline does NOT prove
            # "no new commits" — it may just be a stale local clone (live finding:
            # a backend that couldn't reach the git host silently reported
            # up-to-date for 6 days while real commits piled up on the branch).
            # Surface as retryable so the scheduler retries and ultimately FAILs
            # visibly instead of swallowing the whole change window. AUTH gets
            # its own actionable wording (danger zone D1: same guard, clearer
            # cause) — this line surfaces on the jobs page and stats issues.
            if pull_status == PullStatus.AUTH_OR_PERMISSION:
                # Honest wording (provider-diff review C2): "could not read
                # username" also fires when NO credential was available at
                # all (token row deleted / secret store fail-closed) — do
                # not blame a stored token that does not exist.
                if token:
                    msg = (
                        f"git authentication/permission failed — the stored "
                        f"token is likely expired or revoked. Update the "
                        f"token on the repo page (baseline still "
                        f"{since_sha[:8]}; refusing to report a false "
                        f"up-to-date)."
                    )
                else:
                    msg = (
                        f"git authentication failed and NO token is stored "
                        f"for this repo — store a token on the repo page "
                        f"(baseline still {since_sha[:8]}; refusing to "
                        f"report a false up-to-date)."
                    )
            else:
                msg = (
                    f"git pull failed and HEAD is still at baseline {since_sha[:8]} — "
                    f"cannot confirm the repo is up to date (likely network). "
                    f"Refusing to report a false up-to-date; will retry."
                )
            logger.warning(f"[{job.job_id}] {msg}")
            raise RetryableError(msg)
        logger.info(f"[{job.job_id}] up to date (HEAD == baseline {since_sha[:8]})")
        await analytics.record(
            event_type=analytics.E.STALE_COMPLETED, source="worker",
            job_id=job.job_id, repo_key=job.repo_key, outcome="no_change",
            detail={"reason": "head_at_baseline"})
        await store.update_progress(job.job_id, JobProgress(
            steps_total=1, steps_done=1,
            current_step="up to date — no commits since last run",
            pages_total=0, pages_completed=0, pages_done=[],
        ))
        return

    # Compute change set + candidate pages. The diff runs at scope_root with
    # `--relative` → for a scoped wiki it yields only files changed under the
    # subfolder, scope-relative (matching the scope-rooted manifest sources);
    # for whole-repo it is root-relative / all files (unchanged).
    try:
        changed = changed_files_since(scope_root, since=since_sha)
    except GitError as e:
        raise RuntimeError(f"git diff failed: {e}") from e

    # Commit window (moved above the no-change branch so commits.observed
    # fires whenever new commits exist, even with zero in-scope file changes).
    # `git log A..HEAD` (no pathspec) is cwd-independent; first_parent keeps
    # the list meaningful on merge-based repos.
    commits = commits_since(
        clone_root, since=since_sha, first_parent=True,
    )
    # observation_key dedups RETRIED runs over the same range: aggregates
    # count each (repo, from, to) window once (docs/STATISTICS_SPEC.md §5.8).
    _obs_key = f"{job.repo_key}:{since_sha}:{head}"
    await analytics.record(
        event_type=analytics.E.COMMITS_OBSERVED, source="worker",
        job_id=job.job_id, repo_key=job.repo_key, commit_sha=head,
        count_value=len(commits),
        detail={"from_sha": since_sha, "to_sha": head,
                "observation_key": _obs_key})
    await analytics.record(
        event_type=analytics.E.SOURCE_CHANGES_OBSERVED, source="worker",
        job_id=job.job_id, repo_key=job.repo_key,
        count_value=len(changed))

    if not changed:
        logger.info(f"[{job.job_id}] no file diff between {since_sha[:8]}..{head[:8]}")
        _record_stale_run(repo_type, owner, repo, language, head, expected_branch,
                          subfolder, repo_path=clone_root)
        await _emit_baseline_advanced(store, job, since_sha, head, 0)
        # The baseline ADVANCED — these commits are incorporated (they simply
        # required no page work in this scope).
        await analytics.record(
            event_type=analytics.E.COMMITS_INCORPORATED, source="worker",
            job_id=job.job_id, repo_key=job.repo_key, commit_sha=head,
            count_value=len(commits),
            detail={"from_sha": since_sha, "to_sha": head,
                    "observation_key": _obs_key})
        await analytics.record(
            event_type=analytics.E.STALE_COMPLETED, source="worker",
            job_id=job.job_id, repo_key=job.repo_key, outcome="no_change",
            detail={"reason": "no_in_scope_changes"})
        return

    page_sources_index = wiki_storage.read_page_sources(
        owner, repo, repo_type, language, expected_branch, subfolder,
    )
    # Stored source paths are MODULE-relative; the changed-file set is
    # SCOPE-relative (clone_root-relative for whole-repo, subfolder-relative for
    # a scoped wiki — `--relative` at scope_root). Reconcile so per-page diffs
    # (and candidate matching below) actually intersect the change set on real
    # multi-module wikis: prefixing the module name yields `<mod>/<src>` which
    # matches the diff paths. (Synthetic-root precision gap is pre-existing and
    # LLM-compensated — see _sources_to_repo_relative.)
    page_sources_index = {
        pid: _sources_to_repo_relative(pid, srcs)
        for pid, srcs in page_sources_index.items()
    }
    candidate_pages = {
        pid: srcs for pid, srcs in page_sources_index.items()
        if any(s in changed for s in srcs)
    }

    # ----- Selector phase (LLM) -----
    if selected_cached is None:
        await store.update_progress(job.job_id, JobProgress(
            steps_total=4, steps_done=1, current_step="selecting pages",
        ))
        selected = await _select_pages_to_update(
            job=job, repo_path=scope_root, storage_dir=storage_dir,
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

    await analytics.record(
        event_type=analytics.E.STALE_PAGES_SELECTED, source="worker",
        job_id=job.job_id, repo_key=job.repo_key, count_value=len(selected),
        detail={"candidates": len(candidate_pages)})

    if not selected:
        logger.info(f"[{job.job_id}] selector returned 0 pages; nothing to update")
        _record_stale_run(repo_type, owner, repo, language, head, expected_branch,
                          subfolder, repo_path=clone_root)
        await _emit_baseline_advanced(store, job, since_sha, head, 0)
        # Six-point P3: FAQ-cited files may have changed even when no WIKI
        # page needs work — the flag hook must fire on this path too.
        await _flag_faq_citing(job, changed)
        await analytics.record(
            event_type=analytics.E.COMMITS_INCORPORATED, source="worker",
            job_id=job.job_id, repo_key=job.repo_key, commit_sha=head,
            count_value=len(commits),
            detail={"from_sha": since_sha, "to_sha": head,
                    "observation_key": _obs_key})
        await analytics.record(
            event_type=analytics.E.STALE_COMPLETED, source="worker",
            job_id=job.job_id, repo_key=job.repo_key, outcome="no_change",
            detail={"reason": "selector_selected_zero"})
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
        existing_md = wiki_storage.read_page(owner, repo, repo_type, language, page_id, expected_branch, subfolder)
        if not existing_md:
            logger.warning(
                f"[{job.job_id}] page {page_id} no longer exists on disk; skipping"
            )
            _n_failed += 1
            await analytics.record(event_type=analytics.E.STALE_PAGE_FAILED,
                                   source="worker", job_id=job.job_id,
                                   repo_key=job.repo_key, page_id=page_id,
                                   detail={"error": "page_missing"})
            pages_completed.append(page_id)
            continue

        page_sources = page_sources_index.get(page_id, [])
        page_diff, diff_scope = _page_diff_with_fallback(
            scope_root, since_sha, page_id, page_sources, changed,
        )

        page_path = wiki_storage._resolve_multi_page_path(storage_dir, page_id)

        await store.update_progress(job.job_id, JobProgress(
            steps_total=4, steps_done=2,
            current_step=f"updating {page_id} ({idx}/{total})",
            pages_total=total, pages_completed=len(pages_completed),
            pages_done=list(pages_completed),
        ))

        try:
            raw_md = await _update_page_in_place(
                job=job, page_id=page_id, page_path=str(page_path),
                existing_md=existing_md, page_sources=page_sources,
                page_diff=page_diff, commits=commits, repo_path=scope_root,
                wiki_root=storage_dir, since_sha=since_sha, head=head,
                selection_reason=str(entry.get("reason") or ""),
                diff_scope=diff_scope,
            )
            new_md = _shrink_guard(job.job_id, page_id, existing_md, raw_md)
            # Write directly to the resolved path so read_page/save_page stay in sync.
            os.makedirs(os.path.dirname(str(page_path)), exist_ok=True)
            with open(str(page_path), "w", encoding="utf-8") as _f:
                _f.write(new_md)
            if raw_md == existing_md:
                _n_unchanged += 1
                _ev = analytics.E.STALE_PAGE_UNCHANGED
            elif new_md == existing_md:
                _n_rejected += 1      # shrink-guard kept the original
                _ev = analytics.E.STALE_PAGE_REJECTED
            else:
                _n_updated += 1
                _ev = analytics.E.STALE_PAGE_UPDATED
            await analytics.record(event_type=_ev, source="worker",
                                   job_id=job.job_id, repo_key=job.repo_key,
                                   page_id=page_id)
        except (RateLimitError, RetryableError):
            raise  # job-level: pause/back off the whole run
        except Exception as e:
            # Page-scoped containment: a content error on ONE page (bad
            # heading_path, malformed JSON, …) must cost that page, not
            # the job. Live finding: job 0dbec164 died terminally at page
            # 19/21 on a single mis-addressed edit.
            logger.warning(
                f"[{job.job_id}] page {page_id} update failed; leaving "
                f"unchanged and continuing: {e}"
            )
            _n_failed += 1
            await analytics.record(event_type=analytics.E.STALE_PAGE_FAILED,
                                   source="worker", job_id=job.job_id,
                                   repo_key=job.repo_key, page_id=page_id,
                                   detail={"error": str(e)[:300]})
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
            job=job, repo_path=scope_root, storage_dir=storage_dir,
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

        existing_md = wiki_storage.read_page(owner, repo, repo_type, language, page_id, expected_branch, subfolder)
        if not existing_md:
            logger.warning(f"[{job.job_id}] cross-module page {page_id} missing; skipping")
            _n_failed += 1
            await analytics.record(event_type=analytics.E.STALE_PAGE_FAILED,
                                   source="worker", job_id=job.job_id,
                                   repo_key=job.repo_key, page_id=page_id,
                                   detail={"error": "page_missing"})
            cross_completed.append(page_id)
            continue

        page_path = wiki_storage._resolve_multi_page_path(storage_dir, page_id)
        page_sources = page_sources_index.get(page_id, [])
        page_diff, diff_scope = _page_diff_with_fallback(
            scope_root, since_sha, page_id, page_sources, changed,
        )

        await store.update_progress(job.job_id, JobProgress(
            steps_total=5, steps_done=4,
            current_step=f"updating cross-module {page_id} ({idx}/{cross_total})",
            pages_total=total + cross_total,
            pages_completed=len(pages_completed) + len(cross_completed),
            pages_done=list(pages_completed) + cross_completed,
        ))

        try:
            raw_md = await _update_page_in_place(
                job=job, page_id=page_id, page_path=str(page_path),
                existing_md=existing_md, page_sources=page_sources,
                page_diff=page_diff, commits=commits, repo_path=scope_root,
                wiki_root=storage_dir, since_sha=since_sha, head=head,
                selection_reason=str(entry.get("reason") or ""),
                diff_scope=diff_scope,
            )
            new_md = _shrink_guard(job.job_id, page_id, existing_md, raw_md)
            os.makedirs(os.path.dirname(str(page_path)), exist_ok=True)
            with open(str(page_path), "w", encoding="utf-8") as _f:
                _f.write(new_md)
            if raw_md == existing_md:
                _n_unchanged += 1
                _ev = analytics.E.STALE_PAGE_UNCHANGED
            elif new_md == existing_md:
                _n_rejected += 1
                _ev = analytics.E.STALE_PAGE_REJECTED
            else:
                _n_updated += 1
                _ev = analytics.E.STALE_PAGE_UPDATED
            await analytics.record(event_type=_ev, source="worker",
                                   job_id=job.job_id, repo_key=job.repo_key,
                                   page_id=page_id)
        except (RateLimitError, RetryableError):
            raise  # job-level: pause/back off the whole run
        except Exception as e:
            # Page-scoped containment — same rationale as the module loop.
            logger.warning(
                f"[{job.job_id}] cross-module page {page_id} update failed; "
                f"leaving unchanged and continuing: {e}"
            )
            _n_failed += 1
            await analytics.record(event_type=analytics.E.STALE_PAGE_FAILED,
                                   source="worker", job_id=job.job_id,
                                   repo_key=job.repo_key, page_id=page_id,
                                   detail={"error": str(e)[:300]})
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
    _record_stale_run(repo_type, owner, repo, language, head, expected_branch,
                      subfolder, repo_path=clone_root)
    await _emit_baseline_advanced(store, job, since_sha, head, all_completed)
    await _flag_faq_citing(job, changed)
    # Incorporated ONLY here — after the baseline durably advanced.
    await analytics.record(
        event_type=analytics.E.COMMITS_INCORPORATED, source="worker",
        job_id=job.job_id, repo_key=job.repo_key, commit_sha=head,
        count_value=len(commits),
        detail={"from_sha": since_sha, "to_sha": head,
                "observation_key": _obs_key})
    await analytics.record(
        event_type=analytics.E.STALE_COMPLETED, source="worker",
        job_id=job.job_id, repo_key=job.repo_key,
        outcome=("updated" if _n_updated > 0 else "no_change"),
        count_value=_n_updated,
        detail={"updated": _n_updated, "unchanged": _n_unchanged,
                "rejected": _n_rejected, "failed": _n_failed})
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
