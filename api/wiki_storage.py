"""
File-based wiki storage.

Layout:

  ~/.prelude/wikicache/
  └── {repo_type}__{owner}__{repo}__{language}/
      ├── manifest.json          # wiki structure metadata + repo info + provider/model
      └── pages/
          ├── {page_id}.md       # one markdown file per page
          └── ...

Why this format:
- Markdown files are human-readable: cat/grep/less work directly
- Per-page atomic writes: a crash mid-page only affects one file
- Resume detection: ls pages/ tells you what's done
- Production lookup: serve files via HTTP with zero parsing
- Diff-friendly: weekly regeneration produces clean per-page diffs
"""

import json
import logging
import os
import re
from datetime import datetime, timezone
from typing import Dict, List, Optional, Any

logger = logging.getLogger(__name__)


def get_prelude_root() -> str:
    return os.path.expanduser(os.path.join("~", ".prelude"))


# Per-key storage-path overrides. The multi-module orchestrator sets
# an entry here to redirect a module's wiki output into its parent
# repo's `modules/<name>/` sub-folder, so the generator writes straight
# to the nested location — no copy/move dance.
#
# Key format: "{repo_type}__{owner}__{repo}__{language}" (same shape as
# the default key computed below). Value: absolute directory path.
_STORAGE_DIR_OVERRIDES: Dict[str, str] = {}


def set_storage_dir_override(key: str, path: str) -> None:
    """Register an absolute path for a given wiki key. Callers of
    get_storage_dir(owner, repo, repo_type, language) whose computed
    key matches `key` will get `path` back instead of the default
    `~/.prelude/wikicache/<key>/`."""
    _STORAGE_DIR_OVERRIDES[key] = path


def clear_storage_dir_override(key: str) -> None:
    _STORAGE_DIR_OVERRIDES.pop(key, None)


def make_wiki_key(
    repo_type: str, owner: str, repo: str, language: str,
    branch: Optional[str] = None,
) -> str:
    """Canonical encoder for the wiki storage key. Branch-aware when
    `branch` is provided (5-part: `type__owner__repo__branchId__lang`),
    falling back to the legacy 4-part shape for unmigrated callers.

    Two wikis of the same repo on different branches get DISTINCT keys
    (and therefore distinct storage directories) so they coexist
    without overwriting each other (Phase 3 / branch-as-identity)."""
    from api.job_model import make_repo_key as _make
    return _make(repo_type, owner, repo, language, branch)


def make_module_key(parent_repo_type: str, owner: str, parent_repo: str,
                    module_name: str, language: str) -> str:
    """Key for a module sub-wiki. Modules are always generated as local repos."""
    return make_wiki_key("local", owner, f"{parent_repo}_{module_name}", language)


def get_storage_dir(
    owner: str, repo: str, repo_type: str, language: str,
    branch: Optional[str] = None,
) -> str:
    """Return the directory path for a wiki's storage.

    Phase 3: when `branch` is provided, the directory is keyed by the
    branch-aware 5-part key — main and 7.6 of the same repo coexist as
    separate dirs. Pre-Phase-3 callers (no branch) get the legacy
    4-part path; Phase 5 migrates them.
    """
    key = make_wiki_key(repo_type, owner, repo, language, branch)
    return get_storage_dir_by_key(key)


def get_storage_dir_by_key(key: str) -> str:
    """Return the storage dir for an already-constructed wiki key.

    Used by callers that hold the full 5-part key but cannot recover the
    raw branch name (e.g. the lookup endpoints whose URL embeds the
    repo_key directly, including the hashed `b-<hex>` segment)."""
    override = _STORAGE_DIR_OVERRIDES.get(key)
    if override is not None:
        return override
    root = get_prelude_root()
    cache_root = os.path.join(root, "wikicache")
    return os.path.join(cache_root, key)


class BranchMetadataError(RuntimeError):
    """Raised by `branch_for_key` when a 5-part key's branch metadata is
    unreadable due to a transient/operational error (e.g. permission
    denied, unreadable directory) as opposed to a definitive
    missing/malformed metadata file. Lookup endpoints map this to 5xx
    instead of 404 so users don't see transient FS issues as
    'wiki not found'."""


def branch_for_key(key: str) -> Optional[str]:
    """Recover the human-readable branch name for a 5-part wiki key by
    reading the on-disk `generation.yaml`.

    Returns:
      - The branch name for a 5-part key whose generation.yaml is
        present, parses, and carries `init.branch` or `git.branch`.
      - None for a legacy 4-part key (encodes no branch).
      - None for a 5-part key whose storage dir is missing, whose
        `generation.yaml` is absent, malformed (YAMLError), or has
        no branch field. These are *definitive* "this wiki was never
        created here / is not branch-aware" signals — callers should
        map them to 404 for 5-part keys.

    Raises:
      - `BranchMetadataError` for an OS-level error reading the file
        (PermissionError, OSError other than ENOENT). These are
        transient/operational failures — callers should map to 5xx.

    Used by lookup endpoints: the key segment is a HASH of the branch,
    so we cannot reverse it, but `init.branch` (or `git.branch`) in
    the storage dir's generation.yaml is the authoritative source.
    """
    from api.job_model import _try_split_5part, branch_id as _bid
    split = _try_split_5part(key)
    if split is None:
        return None
    _key_branch_id = split[3]  # the b-<hex> segment from the key itself
    storage_dir = get_storage_dir_by_key(key)
    gen_path = os.path.join(storage_dir, "generation.yaml")
    # NOTE: deliberately do NOT pre-check with os.path.isfile(). Its
    # underlying stat(2) returns False on BOTH "file doesn't exist"
    # and "I couldn't stat it" (PermissionError on parent dir, etc.),
    # which would collapse a transient FS fault into a definitive
    # miss (404) instead of surfacing as BranchMetadataError (503).
    # Open the file directly and let the kernel tell us which it is.
    import yaml as _yaml
    try:
        with open(gen_path, encoding="utf-8") as _f:
            raw = _f.read()
    except FileNotFoundError:
        return None  # definitive: file truly absent
    except IsADirectoryError:
        return None  # definitive: name occupied by a directory
    except NotADirectoryError:
        return None  # definitive: a parent component is not a dir
    except OSError as e:
        # PermissionError and other operational OSErrors — bubble up.
        # Callers should map to 5xx, not 404. We do NOT want the
        # silent alias OR a misleading "wiki not found".
        raise BranchMetadataError(
            f"could not read generation.yaml for key {key!r}: {e}"
        ) from e
    try:
        gen = _yaml.safe_load(raw) or {}
    except _yaml.YAMLError:
        # Definitive: file is unparseable — treat as missing branch.
        # Suppress the parser detail so we don't leak file contents.
        return None
    if not isinstance(gen, dict):
        return None
    branch = (
        (gen.get("init") or {}).get("branch")
        or (gen.get("git") or {}).get("branch")
        or None
    )
    if branch is None:
        return None
    # Defensive: ensure we return a real non-empty string
    if not isinstance(branch, str) or not branch.strip():
        return None
    # CRITICAL: cross-check that the recovered branch actually hashes
    # back to the 5-part key's branch-id segment. Without this, a
    # corrupted or maliciously-swapped generation.yaml could claim
    # `branch: B` inside the `branch_id(A)` directory and silently
    # redirect lookups for A → B. The 5-part key is the authoritative
    # branch-identity contract; the on-disk metadata only RECOVERS
    # the human-readable name. Mismatch is a definitive miss.
    try:
        if _bid(branch) != _key_branch_id:
            return None
    except ValueError:
        # branch_id() rejects empty input; we already filtered above
        return None
    return branch


def get_manifest_path(
    owner: str, repo: str, repo_type: str, language: str,
    branch: Optional[str] = None,
) -> str:
    return os.path.join(get_storage_dir(owner, repo, repo_type, language, branch), "manifest.json")


def get_pages_dir(
    owner: str, repo: str, repo_type: str, language: str,
    branch: Optional[str] = None,
) -> str:
    return os.path.join(get_storage_dir(owner, repo, repo_type, language, branch), "pages")


def get_page_path(
    owner: str, repo: str, repo_type: str, language: str, page_id: str,
    branch: Optional[str] = None,
) -> str:
    safe_id = _safe_filename(page_id)
    return os.path.join(get_pages_dir(owner, repo, repo_type, language, branch), f"{safe_id}.md")


def _safe_filename(name: str) -> str:
    """Sanitize a page id for use as a filename."""
    return re.sub(r'[^a-zA-Z0-9._-]', '_', name).lower().strip('_')


def _extract_h1(file_path: str) -> Optional[str]:
    """Return the first H1 heading from a markdown file, or None."""
    try:
        with open(file_path, encoding="utf-8", errors="replace") as _f:
            for line in _f:
                if line.startswith("# "):
                    return line[2:].strip()
    except OSError:
        pass
    return None


def ensure_storage_dir(owner: str, repo: str, repo_type: str, language: str) -> None:
    """Create the storage directory and pages/ subdirectory if missing."""
    pages_dir = get_pages_dir(owner, repo, repo_type, language)
    os.makedirs(pages_dir, exist_ok=True)


# ---------------------------------------------------------------------------
# Wiki-type detection and unified runtime state
# ---------------------------------------------------------------------------

def is_multi_module_storage(storage_dir: str) -> bool:
    """All wikis use the multi-module storage layout."""
    return True


def load_wiki_state(storage_dir: str) -> dict:
    """Return stale_update_state dict from generation.yaml. Returns {} if absent."""
    gen_path = os.path.join(storage_dir, "generation.yaml")
    if os.path.isfile(gen_path):
        try:
            import yaml as _yaml
            with open(gen_path, encoding="utf-8") as f:
                gen = _yaml.safe_load(f) or {}
            return gen.get("stale_update_state") or {}
        except Exception as e:
            logger.warning(f"load_wiki_state: failed to read generation.yaml: {e}")
    return {}


def update_generation_yaml_safe(
    storage_dir: str,
    updates: dict,
    defaults: Optional[dict] = None,
) -> None:
    """Locked, atomic merge-write of fields into generation.yaml.

    Acquires an exclusive flock on a per-directory lock file, then does
    read-modify-write using a uniquely-named temp file + os.replace().
    Safe across threads (same process) and processes (flock).

    updates:  always overwrite the named keys with the given values.
    defaults: only set these keys when they are absent in the current file
              (setdefault semantics — does not overwrite existing real data).
    """
    import fcntl
    import tempfile
    import yaml as _yaml

    os.makedirs(storage_dir, exist_ok=True)
    gen_path = os.path.join(storage_dir, "generation.yaml")
    lock_path = os.path.join(storage_dir, "generation.yaml.lock")

    with open(lock_path, "a") as lock_file:
        fcntl.flock(lock_file, fcntl.LOCK_EX)
        try:
            gen: dict = {}
            if os.path.isfile(gen_path):
                try:
                    with open(gen_path, encoding="utf-8") as f:
                        gen = _yaml.safe_load(f) or {}
                except Exception as exc:
                    logger.warning(f"update_generation_yaml_safe: bad read {gen_path}: {exc}")
            if defaults:
                for k, v in defaults.items():
                    gen.setdefault(k, v)
            gen.update(updates)
            fd, tmp_path = tempfile.mkstemp(dir=storage_dir, suffix=".yaml.tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    _yaml.safe_dump(gen, f, sort_keys=False, default_flow_style=False)
                os.replace(tmp_path, gen_path)
            except Exception:
                try:
                    os.unlink(tmp_path)
                except Exception:
                    pass
                raise
        finally:
            fcntl.flock(lock_file, fcntl.LOCK_UN)


def save_wiki_state(storage_dir: str, state: dict) -> None:
    """Write stale_update_state into generation.yaml. Uses atomic write."""
    try:
        update_generation_yaml_safe(storage_dir, {"stale_update_state": state})
    except Exception as e:
        logger.error(f"save_wiki_state: failed to write generation.yaml: {e}")


# ---------------------------------------------------------------------------
# Per-round LLM output cache (Phase 4 rounds + Phase 6 facts/revised marker).
#
# Layout:
#   <storage_dir>/rounds/<page_id>/round1_api.md
#   <storage_dir>/rounds/<page_id>/round2_data.md
#   <storage_dir>/rounds/<page_id>/round3_relations.md
#   <storage_dir>/rounds/<page_id>/round4_compose.md
#   <storage_dir>/rounds/<page_id>/round5_enhance.md
#   <storage_dir>/rounds/<page_id>/facts.md
#   <storage_dir>/rounds/<page_id>/revised.marker     (empty touch-file)
#
# Purpose: when a later round / phase fails (stub, CLI error, rate-limit), the
# earlier successful rounds are not redone on resume. If you want a page
# fully regenerated from scratch, `rm -rf <storage_dir>/rounds/<page_id>/`
# alongside `pages/<page_id>.md`.
# ---------------------------------------------------------------------------


def get_rounds_dir(owner: str, repo: str, repo_type: str, language: str, page_id: str) -> str:
    safe_id = _safe_filename(page_id)
    return os.path.join(get_storage_dir(owner, repo, repo_type, language), "rounds", safe_id)


def round_cache_path(
    owner: str, repo: str, repo_type: str, language: str,
    page_id: str, round_name: str,
) -> str:
    """round_name is a short slug e.g. 'round1_api', 'facts', 'revised.marker'."""
    return os.path.join(get_rounds_dir(owner, repo, repo_type, language, page_id), round_name)


def read_round_cache(
    owner: str, repo: str, repo_type: str, language: str,
    page_id: str, round_name: str, min_chars: int = 0,
) -> Optional[str]:
    """Read cached round output. Returns None if missing or below min_chars."""
    path = round_cache_path(owner, repo, repo_type, language, page_id, round_name)
    if not os.path.exists(path):
        return None
    try:
        with open(path, 'r', encoding='utf-8') as f:
            text = f.read()
        if len(text) < min_chars:
            return None
        return text
    except Exception as e:
        logger.warning(f"Failed to read round cache {path}: {e}")
        return None


def save_round_cache(
    owner: str, repo: str, repo_type: str, language: str,
    page_id: str, round_name: str, content: str,
) -> None:
    """Write a cache entry. Caller is responsible for size-gating before save."""
    rounds_dir = get_rounds_dir(owner, repo, repo_type, language, page_id)
    os.makedirs(rounds_dir, exist_ok=True)
    path = os.path.join(rounds_dir, round_name)
    with open(path, 'w', encoding='utf-8') as f:
        f.write(content)
    logger.debug(f"Saved round cache: {path}")


def has_revised_marker(
    owner: str, repo: str, repo_type: str, language: str, page_id: str,
) -> bool:
    return os.path.exists(
        round_cache_path(owner, repo, repo_type, language, page_id, "revised.marker")
    )


def touch_revised_marker(
    owner: str, repo: str, repo_type: str, language: str, page_id: str,
    reason: str = "revised",
) -> None:
    """Mark a page as Phase-6-complete.

    `reason` is written into the marker so callers can distinguish an
    actually-revised page ("revised") from one where revision was
    legitimately a no-op ("skipped:no-neighbors" — no callgraph neighbors,
    e.g. TS/Angular modules the Java callgraph can't model). has_revised_marker
    stays existence-only, so the resume-completeness check is unaffected; a
    future TS-callgraph improvement can grep for "skipped:no-neighbors" to
    reprocess exactly those pages without a force-rebuild.
    """
    rounds_dir = get_rounds_dir(owner, repo, repo_type, language, page_id)
    os.makedirs(rounds_dir, exist_ok=True)
    path = os.path.join(rounds_dir, "revised.marker")
    with open(path, 'w', encoding='utf-8') as f:
        f.write(reason)


def save_manifest(
    owner: str, repo: str, repo_type: str, language: str,
    wiki_structure: Dict[str, Any],
    repo_info: Optional[Dict[str, Any]] = None,
    provider: Optional[str] = None,
    model: Optional[str] = None,
    git: Optional[Dict[str, Any]] = None,
    guidance_used: Optional[str] = None,
    file_filters: Optional[Dict[str, Any]] = None,
) -> None:
    """Write the manifest.json with structure metadata only (no page content)."""
    ensure_storage_dir(owner, repo, repo_type, language)
    manifest_path = get_manifest_path(owner, repo, repo_type, language)

    # Strip page content from the structure (it lives in .md files)
    structure_copy = json.loads(json.dumps(wiki_structure))
    for page in structure_copy.get("pages", []):
        page.pop("content", None)

    manifest = {
        "wiki_structure": structure_copy,
        "repo": repo_info or {
            "owner": owner, "repo": repo, "type": repo_type,
        },
        "provider": provider,
        "model": model,
        "language": language,
        "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z",
        "git": git,
        "guidance_used": guidance_used,
        "file_filters": file_filters,
    }
    with open(manifest_path, 'w', encoding='utf-8') as f:
        json.dump(manifest, f, indent=2)
    logger.debug(f"Saved manifest: {manifest_path}")


def patch_manifest_file_filters(
    owner: str, repo: str, repo_type: str, language: str,
    file_filters: Dict[str, Any],
) -> None:
    """Merge file_filters into an existing manifest.json without overwriting other fields.

    Used for multi-module wikis where the parent manifest is written by the
    orchestrator (via generation.yaml) but does not carry file_filters.
    """
    manifest_path = get_manifest_path(owner, repo, repo_type, language)
    manifest: Dict[str, Any] = {}
    if os.path.isfile(manifest_path):
        try:
            with open(manifest_path, encoding="utf-8") as _f:
                manifest = json.load(_f)
        except Exception:
            pass
    manifest["file_filters"] = file_filters
    ensure_storage_dir(owner, repo, repo_type, language)
    with open(manifest_path, "w", encoding="utf-8") as _f:
        json.dump(manifest, _f, indent=2)
    logger.debug(f"Patched file_filters into manifest: {manifest_path}")


def save_file_filters(
    owner: str, repo: str, repo_type: str, language: str,
    file_filters: Dict[str, Any],
    branch: Optional[str] = None,
) -> None:
    """Persist file_filters to generation.yaml immediately (pre-completion).

    Written as soon as the user clicks Generate so the values survive a page
    refresh during a long-running job.  generation.yaml is the single
    authoritative store for generation config; manifest.json is output
    metadata and is only updated at job completion.

    Phase 3: branch-aware — filters land in the (repo, branch) wiki dir
    so two branches of the same repo don't share file_filters.

    Creates the wiki directory and a minimal generation.yaml if neither exists.
    """
    storage_dir = get_storage_dir(owner, repo, repo_type, language, branch)
    update_generation_yaml_safe(storage_dir, {"file_filters": file_filters})
    logger.debug(f"Saved file_filters to {os.path.join(storage_dir, 'generation.yaml')}")


def load_file_filters(
    owner: str, repo: str, repo_type: str, language: str,
    branch: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Read file_filters from generation.yaml.

    Phase 4 fix: branch-aware. Without `branch`, this would read from
    the legacy 4-part storage dir and return None for branch-aware
    wikis, leaving the regen modal's file-filter inputs blank.
    """
    try:
        import yaml as _yaml
    except ImportError:
        return None

    storage_dir = get_storage_dir(owner, repo, repo_type, language, branch)
    gen_path = os.path.join(storage_dir, "generation.yaml")
    if os.path.isfile(gen_path):
        try:
            with open(gen_path, encoding="utf-8") as _f:
                gen = _yaml.safe_load(_f) or {}
            return gen.get("file_filters")
        except Exception:
            pass

    return None


def save_page(
    owner: str, repo: str, repo_type: str, language: str,
    page_id: str, content: str,
) -> None:
    """Write a single page's markdown content to disk."""
    ensure_storage_dir(owner, repo, repo_type, language)
    page_path = get_page_path(owner, repo, repo_type, language, page_id)
    with open(page_path, 'w', encoding='utf-8') as f:
        f.write(content)
    logger.debug(f"Saved page: {page_path}")


def read_manifest(
    owner: str, repo: str, repo_type: str, language: str,
    branch: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Return a manifest suitable for /api/wiki/lookup/list and wiki_status.

    Synthesises a manifest enumerating every page ID (including module index
    pages) so sync.sh can pull them all. Page IDs follow the convention:
      __repo__<stem>  →  repo-level pages/  directory
      <module>__<stem>  →  modules/<module>/pages/  directory

    For each module, prefers the authoritative page list from the module's
    manifest.json (which carries filePaths, importance, relatedPages metadata).
    Falls back to a file-scan when no manifest.json exists yet.

    Phase 3/4: when `branch` is provided, looks at the 5-part branch-aware
    storage dir; without it, falls back to legacy 4-part.
    """
    storage_dir = get_storage_dir(owner, repo, repo_type, language, branch)
    gen_path = os.path.join(storage_dir, "generation.yaml")
    try:
        import yaml as _yaml
        with open(gen_path, encoding="utf-8") as f:
            gen = _yaml.safe_load(f) or {}
    except Exception as e:
        logger.error(f"Failed to read generation.yaml: {e}")
        return None

    pages = []
    # Repo-level pages (cross-module; absent for single synthetic-root wikis)
    repo_pages_dir = os.path.join(storage_dir, "pages")
    if os.path.isdir(repo_pages_dir):
        for fn in sorted(os.listdir(repo_pages_dir)):
            if fn.endswith(".md"):
                stem = fn[:-3]
                pages.append({"id": f"__repo__{stem}", "title": stem.replace("-", " ").title()})

    # Module pages — read manifest.json for metadata, fall back to file scan
    modules_dir = os.path.join(storage_dir, "modules")
    if os.path.isdir(modules_dir):
        for mod in sorted(os.listdir(modules_dir)):
            mod_manifest_path = os.path.join(modules_dir, mod, "manifest.json")
            mod_pages_dir = os.path.join(modules_dir, mod, "pages")

            if os.path.isfile(mod_manifest_path):
                try:
                    with open(mod_manifest_path, encoding="utf-8") as _f:
                        mod_manifest = json.load(_f)
                    for p in mod_manifest.get("wiki_structure", {}).get("pages", []):
                        pid = p.get("id")
                        if not pid:
                            continue
                        # Strip __repo__ prefix the legacy single-repo manifest
                        # sometimes embeds in page IDs (e.g. "__repo__page-1").
                        bare_pid = pid[len("__repo__"):] if pid.startswith("__repo__") else pid
                        entry: Dict[str, Any] = {"id": f"{mod}__{bare_pid}"}
                        # Prefer the H1 extracted from the actual page file; the
                        # manifest title is often a generic "Page N" fallback when
                        # the LLM structure call omits <title> elements.
                        page_file = os.path.join(mod_pages_dir, f"{bare_pid}.md")
                        title = _extract_h1(page_file) or p.get("title") or bare_pid.replace("-", " ").title()
                        entry["title"] = title
                        for key in ("filePaths", "importance", "relatedPages"):
                            if key in p:
                                entry[key] = p[key]
                        pages.append(entry)
                    continue
                except Exception as e:
                    logger.warning(f"read_manifest: failed to read {mod_manifest_path}: {e}")

            # Fallback: scan pages directory
            if os.path.isdir(mod_pages_dir):
                for fn in sorted(os.listdir(mod_pages_dir)):
                    if fn.endswith(".md"):
                        stem = fn[:-3]
                        fp = os.path.join(mod_pages_dir, fn)
                        title = _extract_h1(fp) or stem.replace("-", " ").title()
                        pages.append({"id": f"{mod}__{stem}", "title": title})

    repo_name = gen.get("init", {}).get("repo", owner)
    generated_at = (gen.get("git") or {}).get("generated_at")
    return {
        "wiki_structure": {"id": repo_name, "title": repo_name, "pages": pages},
        "multi_module": True,
        "generated_at": generated_at,
    }


def find_key_by_repo_branch(repo: str, branch: str) -> list:
    """Scan wikicache for 5-part keys whose repo name and branch both match.

    Returns a list of matching keys — normally 0 or 1. Callers should treat
    len > 1 as an ambiguous result (409) and len == 0 as not found (404).
    """
    import yaml as _yaml
    from api.job_model import _try_split_5part

    cache_root = os.path.join(get_prelude_root(), "wikicache")
    if not os.path.isdir(cache_root):
        return []

    matches = []
    for entry in os.listdir(cache_root):
        full = os.path.join(cache_root, entry)
        if not os.path.isdir(full):
            continue
        p5 = _try_split_5part(entry)
        if p5 is None:
            continue
        _rt, _ow, rp, _bid, _lg = p5
        if rp != repo:
            continue
        gen_path = os.path.join(full, "generation.yaml")
        try:
            with open(gen_path, encoding="utf-8") as f:
                gen = _yaml.safe_load(f) or {}
            branch_name = (
                (gen.get("init") or {}).get("branch")
                or (gen.get("git") or {}).get("branch")
            )
            if branch_name == branch:
                matches.append(entry)
        except Exception:
            continue

    return matches


def _resolve_multi_page_path(storage_dir: str, page_id: str) -> Optional[str]:
    """Resolve a namespaced multi-module page ID to an absolute file path.

    Conventions:
      __repo__<stem>      →  <storage_dir>/pages/<stem>.md
      <module>__<stem>    →  <storage_dir>/modules/<module>/pages/<stem>.md
      index / <bare>      →  <storage_dir>/pages/<stem>.md  (fallback)
    """
    if page_id.startswith("__repo__"):
        stem = page_id[len("__repo__"):]
        return os.path.join(storage_dir, "pages", f"{stem}.md")
    if "__" in page_id:
        mod, stem = page_id.split("__", 1)
        return os.path.join(storage_dir, "modules", mod, "pages", f"{stem}.md")
    # Bare ID (e.g. "index" emitted by legacy sync.sh) — try repo-level pages/
    return os.path.join(storage_dir, "pages", f"{page_id}.md")


def read_page(
    owner: str, repo: str, repo_type: str, language: str, page_id: str,
    branch: Optional[str] = None,
) -> Optional[str]:
    """Read a single page's markdown content. Returns None if not found.

    Phase 3/4: branch-aware when `branch` is provided."""
    storage_dir = get_storage_dir(owner, repo, repo_type, language, branch)
    path = _resolve_multi_page_path(storage_dir, page_id)

    if path is None or not os.path.exists(path):
        return None
    try:
        with open(path, 'r', encoding='utf-8') as f:
            return f.read()
    except Exception as e:
        logger.error(f"Failed to read page {path}: {e}")
        return None


def list_completed_page_ids(owner: str, repo: str, repo_type: str, language: str) -> List[str]:
    """Return the list of page_ids that have a .md file on disk."""
    pages_dir = get_pages_dir(owner, repo, repo_type, language)
    if not os.path.isdir(pages_dir):
        return []
    return [os.path.splitext(f)[0] for f in os.listdir(pages_dir) if f.endswith('.md')]


# ---------------------------------------------------------------------------
# Source-file-per-page index (used by STALE_UPDATE)
# ---------------------------------------------------------------------------

def read_page_sources(
    owner: str, repo: str, repo_type: str, language: str,
    branch: Optional[str] = None,
) -> Dict[str, List[str]]:
    """Map `page_id → [source_file, ...]` for every page recorded on disk.

    Reads per-module manifest.json files (namespaced as `<mod>__<page_id>`)
    and the optional repo-level manifest.json (namespaced as `__repo__<page_id>`).
    Source paths are returned verbatim from the manifest.

    Phase 3/4: branch-aware when `branch` is provided.
    """
    storage_dir = get_storage_dir(owner, repo, repo_type, language, branch)
    out: Dict[str, List[str]] = {}

    def _consume(manifest: Dict[str, Any], prefix: str) -> None:
        for p in manifest.get("wiki_structure", {}).get("pages", []):
            page_id = p.get("id")
            if not page_id:
                continue
            out[f"{prefix}{page_id}"] = list(p.get("filePaths") or [])

    modules_dir = os.path.join(storage_dir, "modules")
    if os.path.isdir(modules_dir):
        for mod in sorted(os.listdir(modules_dir)):
            mod_manifest = os.path.join(modules_dir, mod, "manifest.json")
            if not os.path.isfile(mod_manifest):
                continue
            try:
                with open(mod_manifest, "r", encoding="utf-8") as f:
                    _consume(json.load(f), prefix=f"{mod}__")
            except Exception as e:
                logger.warning(f"read_page_sources: failed to read {mod_manifest}: {e}")

    repo_manifest_path = get_manifest_path(owner, repo, repo_type, language)
    if os.path.isfile(repo_manifest_path):
        try:
            with open(repo_manifest_path, "r", encoding="utf-8") as f:
                _consume(json.load(f), prefix="__repo__")
        except Exception as e:
            logger.warning(f"read_page_sources: failed to read {repo_manifest_path}: {e}")

    return out


def pages_affected_by(
    owner: str, repo: str, repo_type: str, language: str,
    changed_files: List[str] | set,
) -> set:
    """Page IDs whose source list intersects `changed_files`.

    `changed_files` items must be relative to the repo root (the same
    convention as `manifest.json` `filePaths`). An empty
    `changed_files` returns an empty set without reading the manifest.

    Used by `STALE_UPDATE` to compute the regen target list from
    `git log --name-only`.
    """
    changed = set(changed_files or ())
    if not changed:
        return set()
    sources = read_page_sources(owner, repo, repo_type, language)
    return {
        page_id for page_id, files in sources.items()
        if changed.intersection(files)
    }


def read_full_wiki_multi(
    owner: str, repo: str, repo_type: str, language: str,
    branch: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """
    Assemble a multi-module wiki into the WikiCacheData shape.

    Navigation structure (2 levels):
      Level 1 — module sections (one per module)
      Level 2 — pages within each module

    Page ID namespace: "{module_name}__{page_id}" to avoid collisions.
    Repo-level pages use prefix "__repo__".

    Phase 3: when `branch` is provided, looks at the 5-part branch-aware
    storage dir; without it, falls back to legacy 4-part.
    """
    try:
        import yaml
    except ImportError:
        return None

    storage_dir = get_storage_dir(owner, repo, repo_type, language, branch)
    gen_path = os.path.join(storage_dir, "generation.yaml")
    if not os.path.isfile(gen_path):
        return None

    with open(gen_path, encoding="utf-8") as f:
        gen = yaml.safe_load(f) or {}

    repo_name = gen.get("init", {}).get("repo", repo)
    repo_name = repo_name[:1].upper() + repo_name[1:] if repo_name else repo_name
    modules_dir = os.path.join(storage_dir, "modules")
    pages_dir = os.path.join(storage_dir, "pages")

    all_pages: list[Dict[str, Any]] = []
    sections: list[Dict[str, Any]] = []
    root_sections: list[str] = []
    generated_pages: Dict[str, Any] = {}

    # --- Repo-level pages (architecture overview only; index.md is for skill/tool use, not UI) ---
    repo_section_pages: list[str] = []
    for slug, title in [("architecture-overview", "Architecture Overview")]:
        pid = f"__repo__{slug}"
        md_path = os.path.join(pages_dir, f"{slug}.md")
        if os.path.isfile(md_path):
            content = open(md_path, encoding="utf-8").read()
            all_pages.append({"id": pid, "title": title, "content": content, "filePaths": [], "importance": "high", "relatedPages": []})
            generated_pages[pid] = {"id": pid, "title": title, "content": content, "filePaths": [], "importance": "high", "relatedPages": []}
            repo_section_pages.append(pid)

    if repo_section_pages:
        sections.append({"id": "__repo__", "title": repo_name, "pages": repo_section_pages})
        root_sections.append("__repo__")

    # --- Module sections ---
    guidance_used: Optional[str] = None
    record_modules = {m["name"]: m for m in gen.get("record", {}).get("modules", [])}
    if os.path.isdir(modules_dir):
        for mod_dir in sorted(os.listdir(modules_dir)):
            mod_path = os.path.join(modules_dir, mod_dir)
            if not os.path.isdir(mod_path):
                continue
            mod_pages_dir = os.path.join(mod_path, "pages")
            if not os.path.isdir(mod_pages_dir):
                continue

            # Read module manifest for page titles
            manifest_path = os.path.join(mod_path, "manifest.json")
            mod_manifest: Dict[str, Any] = {}
            if os.path.isfile(manifest_path):
                import json as _json
                mod_manifest = _json.load(open(manifest_path, encoding="utf-8"))
                if guidance_used is None and mod_manifest.get("guidance_used") is not None:
                    guidance_used = mod_manifest["guidance_used"]

            ws_pages = (mod_manifest.get("wiki_structure") or {}).get("pages", [])
            # Legacy manifests store page IDs with a "__repo__" prefix; strip it
            # so the lookup by bare stem (e.g. "page-1") works correctly.
            page_meta: Dict[str, Dict[str, Any]] = {
                (p["id"][len("__repo__"):] if p["id"].startswith("__repo__") else p["id"]): p
                for p in ws_pages
            }

            # index.md is a mechanical index for skill/tool use — exclude from UI
            md_files = [f for f in os.listdir(mod_pages_dir) if f.endswith(".md") and f != "index.md"]
            def _sort_key(fn: str) -> tuple:
                stem = fn[:-3]
                if not stem.startswith("page-"): return (0, 0, stem)
                try: return (1, int(stem.split("-")[1]), stem)
                except (IndexError, ValueError): return (1, 9999, stem)
            md_files.sort(key=_sort_key)

            record = record_modules.get(mod_dir, {})
            display_name = record.get("display_name") or mod_dir.capitalize()

            # Build all pages for this module
            for fname in md_files:
                stem = fname[:-3]
                pid = f"{mod_dir}__{stem}"
                meta = page_meta.get(stem, {})
                # H1 from the page file is authoritative; the manifest title is
                # often a generic "Page N" when the LLM structure call omits <title>.
                fp = os.path.join(mod_pages_dir, fname)
                title = _extract_h1(fp) or meta.get("title") or " ".join(w.capitalize() for w in stem.replace("-", " ").split())
                importance = meta.get("importance") or "medium"
                content = open(os.path.join(mod_pages_dir, fname), encoding="utf-8").read()
                entry = {"id": pid, "title": title, "content": content, "filePaths": [], "importance": importance, "relatedPages": []}
                all_pages.append(entry)
                generated_pages[pid] = entry

            # Build sub-sections from module manifest if available
            mod_sections = (mod_manifest.get("wiki_structure") or {}).get("sections") or []
            mod_root_sections = (mod_manifest.get("wiki_structure") or {}).get("rootSections") or []
            claimed_by_subsec: set[str] = set()
            sub_section_ids: list[str] = []

            cross_cutting_page_ids: list[str] = []
            for ms in mod_sections:
                sub_page_ids = [f"{mod_dir}__{orig_id}" for orig_id in (ms.get("pages") or [])]
                # Cross-cutting pages sit directly under the module, not in a sub-group
                if ms["id"] == "section-cross-cutting":
                    cross_cutting_page_ids = sub_page_ids
                    claimed_by_subsec.update(sub_page_ids)
                    continue
                sub_id = f"{mod_dir}__{ms['id']}"
                claimed_by_subsec.update(sub_page_ids)
                sections.append({"id": sub_id, "title": ms["title"], "pages": sub_page_ids})
                if ms["id"] in (mod_root_sections or [ms["id"]]):
                    sub_section_ids.append(sub_id)

            # Pages not covered by any sub-section go directly on the module section;
            # cross-cutting pages are prepended so they appear at the top
            all_mod_page_ids = [f"{mod_dir}__{fname[:-3]}" for fname in md_files]
            orphan_page_ids = cross_cutting_page_ids + [pid for pid in all_mod_page_ids if pid not in claimed_by_subsec]

            if all_mod_page_ids:
                mod_sec: Dict[str, Any] = {"id": mod_dir, "title": display_name, "pages": orphan_page_ids}
                if sub_section_ids:
                    mod_sec["subsections"] = sub_section_ids
                sections.append(mod_sec)
                root_sections.append(mod_dir)

    if not all_pages:
        return None

    # Single synthetic-root wiki: hoist module sub-sections to root level so
    # nav matches the old single-module experience (no extra module wrapper).
    # Small/medium wikis may not emit manifest sections; if flat_roots is empty
    # we keep the module section as the single root — acceptable for those tiers.
    if len(root_sections) == 1 and "__repo__" not in root_sections:
        only_mod_id = root_sections[0]
        only_mod_sec = next((s for s in sections if s["id"] == only_mod_id), None)
        flat_roots = (only_mod_sec.get("subsections") or []) if only_mod_sec else []
        if flat_roots:
            root_sections = flat_roots

    n_mods = len([r for r in root_sections if r != "__repo__"])
    description = (
        f"Multi-module repository — {n_mods} modules" if n_mods > 1 else repo_name
    )

    wiki_structure = {
        "id": repo_name,
        "title": repo_name,
        "description": description,
        "pages": all_pages,
        "sections": sections,
        "rootSections": root_sections,
    }

    return {
        "wiki_structure": wiki_structure,
        "generated_pages": generated_pages,
        "repo": {"owner": owner, "repo": repo, "type": repo_type, "localPath": gen.get("init", {}).get("repo_path"), "repoUrl": None},
        "provider": None,
        "model": None,
        "git": gen.get("git"),
        "guidance_used": guidance_used,
        "multi_module": True,
        "file_filters": load_file_filters(owner, repo, repo_type, language, branch),
    }


def read_full_wiki(
    owner: str, repo: str, repo_type: str, language: str,
    branch: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Assemble the full wiki into the WikiCacheData shape. Branch-aware
    when `branch` is provided (Phase 3 / branch-as-identity)."""
    return read_full_wiki_multi(owner, repo, repo_type, language, branch)


def delete_wiki(
    owner: str, repo: str, repo_type: str, language: str,
    branch: Optional[str] = None,
) -> bool:
    """Delete the entire wiki storage directory.

    Phase 3/4: branch-aware — when `branch` is provided, only the
    5-part branch-keyed dir is deleted; other branches of the same
    repo are untouched."""
    import shutil
    storage_dir = get_storage_dir(owner, repo, repo_type, language, branch)
    if not os.path.exists(storage_dir):
        return False
    try:
        shutil.rmtree(storage_dir)
        logger.info(f"Deleted wiki storage: {storage_dir}")
        return True
    except Exception as e:
        logger.error(f"Failed to delete {storage_dir}: {e}")
        return False


ARCHIVE_KEEP = 10


def archive_wiki(owner: str, repo: str, repo_type: str, language: str) -> Optional[str]:
    """Move the current wiki dir aside as an archive; return the archive path.

    The archive name is `<key>.archive-<YYYYMMDD-HHmmss>` next to the original.
    Also prunes older archives, keeping at most ARCHIVE_KEEP most recent.

    Returns the new archive path, or None if there was nothing to archive.
    """
    import shutil
    storage_dir = get_storage_dir(owner, repo, repo_type, language)
    if not os.path.isdir(storage_dir):
        return None

    parent = os.path.dirname(storage_dir)
    base = os.path.basename(storage_dir)
    ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    archive_path = os.path.join(parent, f"{base}.archive-{ts}")
    try:
        os.rename(storage_dir, archive_path)
        logger.info(f"Archived wiki {storage_dir} -> {archive_path}")
    except Exception as e:
        logger.error(f"Failed to archive {storage_dir}: {e}")
        return None

    # Prune older archives, keep most recent ARCHIVE_KEEP
    try:
        archive_prefix = f"{base}.archive-"
        archives = [
            (d, os.path.join(parent, d))
            for d in os.listdir(parent)
            if d.startswith(archive_prefix)
        ]
        archives.sort(reverse=True)  # newest (largest timestamp) first
        for _, p in archives[ARCHIVE_KEEP:]:
            try:
                shutil.rmtree(p)
                logger.info(f"Pruned old archive: {p}")
            except Exception as e:
                logger.warning(f"Could not prune {p}: {e}")
    except Exception as e:
        logger.warning(f"Archive pruning failed: {e}")

    return archive_path


def search_pages(
    owner: str, repo: str, repo_type: str, language: str,
    query: str, max_results: int = 20,
    branch: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Simple grep search across all page .md files. Returns matching pages with snippets.

    Phase 3/4: branch-aware when `branch` is provided.
    """
    # Branch-aware path resolution. The pages dir lives at storage/pages but
    # multi-module wikis store under storage/modules/<m>/pages; search needs
    # both. We point storage_dir at the branch-aware root and walk from there.
    storage_dir = get_storage_dir(owner, repo, repo_type, language, branch)
    pages_dir = os.path.join(storage_dir, "pages")
    if not os.path.isdir(pages_dir):
        return []

    manifest = read_manifest(owner, repo, repo_type, language, branch) or {}
    structure_pages = {p["id"]: p for p in manifest.get("wiki_structure", {}).get("pages", [])}

    query_lower = query.lower()
    results = []

    for fname in os.listdir(pages_dir):
        if not fname.endswith('.md'):
            continue
        page_id = os.path.splitext(fname)[0]
        try:
            with open(os.path.join(pages_dir, fname), 'r', encoding='utf-8') as f:
                content = f.read()
            content_lower = content.lower()
            count = content_lower.count(query_lower)
            if count == 0:
                continue
            # Find the first occurrence and grab a snippet
            idx = content_lower.find(query_lower)
            start = max(0, idx - 80)
            end = min(len(content), idx + len(query) + 80)
            snippet = content[start:end].replace('\n', ' ')
            page_info = structure_pages.get(page_id, {})
            results.append({
                "page_id": page_id,
                "title": page_info.get("title", page_id),
                "match_count": count,
                "snippet": f"...{snippet}...",
            })
        except Exception as e:
            logger.warning(f"Failed to search {fname}: {e}")

    results.sort(key=lambda r: r["match_count"], reverse=True)
    return results[:max_results]


def list_all_wikis() -> List[Dict[str, Any]]:
    """List all wiki storage directories on disk.

    Phase 4: enumerates BOTH 5-part branch-aware dirs and legacy 4-part
    dirs (one entry per `(repo, branch)` pair). For 5-part dirs the
    human-readable `branch` is recovered from `generation.yaml` when
    present, else null. Legacy 4-part dirs carry `branch=null` — these
    are post-migration orphans (the storage migration renames real
    4-part dirs to 5-part at startup). The FE handles branchless
    entries gracefully: it refuses to call `DELETE /api/wiki_cache`
    without a branch (and surfaces a clear error to the user), and
    navigation falls back to resolving the canonical default for the
    repo. Archives (`.archive-*`) are skipped.
    """
    from api.job_model import _try_split_5part

    cache_root = os.path.join(get_prelude_root(), "wikicache")
    if not os.path.isdir(cache_root):
        return []
    wikis: List[Dict[str, Any]] = []
    for entry in os.listdir(cache_root):
        full = os.path.join(cache_root, entry)
        if not os.path.isdir(full):
            continue
        has_manifest = os.path.exists(os.path.join(full, "manifest.json"))
        has_generation = os.path.exists(os.path.join(full, "generation.yaml"))
        if not (has_manifest or has_generation):
            continue

        # 5-part branch-aware key: {type}__{owner}__{repo}__b-<hex>__{lang}
        p5 = _try_split_5part(entry)
        if p5 is not None:
            rt, ow, rp, bid, lg = p5
            if "." in lg:  # skip archive/backup dirs
                continue
            # Recover the human-readable branch from generation.yaml when present.
            branch_name: Optional[str] = None
            try:
                import yaml as _yaml
                gen_path = os.path.join(full, "generation.yaml")
                if os.path.isfile(gen_path):
                    with open(gen_path, encoding="utf-8") as _f:
                        gen = _yaml.safe_load(_f) or {}
                    branch_name = (
                        (gen.get("init") or {}).get("branch")
                        or (gen.get("git") or {}).get("branch")
                    )
            except Exception:
                pass
            wikis.append({
                "key": entry,
                "repo_type": rt,
                "owner": ow,
                "repo": rp,
                "language": lg,
                "branch_id": bid,
                "branch": branch_name,
                "multi_module": True,
            })
            continue

        # Legacy 4-part: {repo_type}__{owner}__{repo}__{language}.
        # Phase 5 migration renames these to 5-part at startup; any
        # 4-part dir surviving here is an orphan. Surface it with
        # `branch=null` so the FE can refuse delete/navigate gracefully
        # and the operator sees the orphan in the listing.
        parts = entry.split("__", 3)
        if len(parts) >= 4:
            lang = parts[3]
            if "." in lang:
                continue
            wikis.append({
                "key": entry,
                "repo_type": parts[0],
                "owner": parts[1],
                "repo": parts[2],
                "language": lang,
                "branch_id": None,
                "branch": None,
                "multi_module": True,
            })
    return wikis


def migrate_legacy_repo_dirs() -> Dict[str, Any]:
    """Rename legacy 4-part wikicache dirs to the 5-part branch-aware form
    by reading the actual branch from each dir's `generation.yaml`.

    Phase 5 / branch-as-identity. The project is dev-only — we prefer
    migration over runtime backward compat. Procedure per legacy dir:

    1. Skip if the name already parses as the 5-part `b-<hex>` form.
    2. Read `generation.yaml`; extract branch from `init.branch` then
       `git.branch`. If neither is present (or YAML is unreadable),
       log a warning and leave the dir alone — operator must decide.
    3. Compute the new 5-part key and rename. If the target already
       exists (collision), log + skip.
    4. Idempotent: re-running finds zero legacy dirs and returns.

    Returns a structured report: {renamed: int, skipped: int, warned: int,
    details: [...]}.  Safe to call from lifespan startup before the
    scheduler/executor tasks are spawned.
    """
    from api.job_model import _try_split_5part, make_repo_key

    report: Dict[str, Any] = {"renamed": 0, "skipped": 0, "warned": 0, "details": []}
    cache_root = os.path.join(get_prelude_root(), "wikicache")
    if not os.path.isdir(cache_root):
        return report

    try:
        import yaml as _yaml
    except ImportError:
        logger.warning("migrate_legacy_repo_dirs: PyYAML missing; skipping")
        return report

    for entry in list(os.listdir(cache_root)):
        full = os.path.join(cache_root, entry)
        if not os.path.isdir(full):
            continue
        # Skip archives + already-5-part dirs.
        if _try_split_5part(entry) is not None:
            continue
        # Legacy 4-part: {type}__{owner}__{repo}__{lang}
        parts = entry.split("__", 3)
        if len(parts) != 4:
            continue
        rt, ow, rp, lg = parts
        if "." in lg:  # archive dirs like "en.archive-..."
            continue

        gen_path = os.path.join(full, "generation.yaml")
        if not os.path.isfile(gen_path):
            report["warned"] += 1
            report["details"].append({"dir": entry, "reason": "no generation.yaml"})
            logger.warning(
                f"migrate_legacy_repo_dirs: {entry} has no generation.yaml — leaving as-is"
            )
            continue

        try:
            with open(gen_path, encoding="utf-8") as _f:
                gen = _yaml.safe_load(_f) or {}
        except Exception as e:
            report["warned"] += 1
            report["details"].append({"dir": entry, "reason": f"yaml error: {e}"})
            logger.warning(f"migrate_legacy_repo_dirs: bad yaml in {gen_path}: {e}")
            continue

        branch = (
            ((gen.get("init") or {}).get("branch"))
            or ((gen.get("git") or {}).get("branch"))
            or None
        )
        if not branch:
            # Phase 4 migration recovery: pre-Phase-3 wikis predate branch
            # identity, so `generation.yaml` has no `init.branch` /
            # `git.branch`. Try to recover from the on-disk source:
            #   1. For local repos with `init.repo_path` still present
            #      AND a valid `.git` dir, read HEAD via git.
            #   2. Otherwise fall back to "main" — the only sensible
            #      default that lets the wiki surface in the UI. A
            #      wrong default just means the operator re-onboards;
            #      the alternative (leaving it 4-part) hides the wiki
            #      entirely because the FE only queries 5-part keys.
            recovered = None
            init_path = (gen.get("init") or {}).get("repo_path")
            if init_path and os.path.isdir(os.path.join(init_path, ".git")):
                try:
                    import subprocess as _sp
                    r = _sp.run(
                        ["git", "rev-parse", "--abbrev-ref", "HEAD"],
                        cwd=init_path, capture_output=True, text=True,
                        timeout=5,
                    )
                    if r.returncode == 0:
                        cand = r.stdout.strip()
                        if cand and cand != "HEAD":
                            recovered = cand
                except Exception:
                    pass
            branch = recovered or "main"
            # Persist the recovered branch into the existing
            # generation.yaml BEFORE the rename so downstream
            # `branch_for_key` reads it back consistently.
            try:
                update_generation_yaml_safe(
                    full, {"init": {**(gen.get("init") or {}), "branch": branch}},
                )
            except Exception as e:
                logger.warning(
                    f"migrate_legacy_repo_dirs: could not persist recovered "
                    f"branch into {gen_path}: {e}"
                )
            logger.warning(
                f"migrate_legacy_repo_dirs: {entry} had no branch in "
                f"generation.yaml; recovered branch={branch!r} via "
                f"{'local HEAD' if recovered else 'fallback to main'} "
                "and migrating. Re-onboard to set a more accurate branch "
                "if this isn't right."
            )

        new_key = make_repo_key(rt, ow, rp, lg, branch)
        new_full = os.path.join(cache_root, new_key)
        if os.path.exists(new_full):
            report["skipped"] += 1
            report["details"].append({
                "dir": entry, "target": new_key,
                "reason": "target already exists",
            })
            logger.warning(
                f"migrate_legacy_repo_dirs: target {new_key} already exists — "
                f"skipping rename of {entry}"
            )
            continue

        try:
            os.rename(full, new_full)
            report["renamed"] += 1
            report["details"].append({
                "dir": entry, "target": new_key, "branch": branch,
            })
            logger.info(
                f"migrate_legacy_repo_dirs: renamed {entry} -> {new_key} (branch={branch!r})"
            )
        except Exception as e:
            report["warned"] += 1
            report["details"].append({"dir": entry, "reason": f"rename failed: {e}"})
            logger.error(f"migrate_legacy_repo_dirs: rename failed {entry}: {e}")

    return report


# Phase 4: `migrate_legacy_json` (pre-multi-module single-JSON cache
# migration) removed per "no backward compat" — that legacy was for a
# pre-branch storage format that no longer exists on supported
# deployments. `migrate_legacy_repo_dirs` (storage-dir layout) is the
# only remaining migration path; the branch-aware repo-KEY migration was
# removed once legacy 4-part data was purged (the scheduler's fire-time
# guard refuses to fire any branchless 4-part STALE_UPDATE).
