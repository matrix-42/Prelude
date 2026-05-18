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


def make_wiki_key(repo_type: str, owner: str, repo: str, language: str) -> str:
    """Single canonical encoder for the {type}__{owner}__{repo}__{language} key."""
    return f"{repo_type}__{owner}__{repo}__{language}"


def make_module_key(parent_repo_type: str, owner: str, parent_repo: str,
                    module_name: str, language: str) -> str:
    """Key for a module sub-wiki. Modules are always generated as local repos."""
    return make_wiki_key("local", owner, f"{parent_repo}_{module_name}", language)


def get_storage_dir(owner: str, repo: str, repo_type: str, language: str) -> str:
    """Return the directory path for a wiki's storage."""
    key = make_wiki_key(repo_type, owner, repo, language)
    override = _STORAGE_DIR_OVERRIDES.get(key)
    if override is not None:
        return override
    root = get_prelude_root()
    cache_root = os.path.join(root, "wikicache")
    return os.path.join(cache_root, key)


def get_manifest_path(owner: str, repo: str, repo_type: str, language: str) -> str:
    return os.path.join(get_storage_dir(owner, repo, repo_type, language), "manifest.json")


def get_pages_dir(owner: str, repo: str, repo_type: str, language: str) -> str:
    return os.path.join(get_storage_dir(owner, repo, repo_type, language), "pages")


def get_page_path(owner: str, repo: str, repo_type: str, language: str, page_id: str) -> str:
    safe_id = _safe_filename(page_id)
    return os.path.join(get_pages_dir(owner, repo, repo_type, language), f"{safe_id}.md")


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
) -> None:
    """Persist file_filters to generation.yaml immediately (pre-completion).

    Written as soon as the user clicks Generate so the values survive a page
    refresh during a long-running job.  generation.yaml is the single
    authoritative store for generation config; manifest.json is output
    metadata and is only updated at job completion.

    Creates the wiki directory and a minimal generation.yaml if neither exists.
    """
    storage_dir = get_storage_dir(owner, repo, repo_type, language)
    update_generation_yaml_safe(storage_dir, {"file_filters": file_filters})
    logger.debug(f"Saved file_filters to {os.path.join(storage_dir, 'generation.yaml')}")


def load_file_filters(
    owner: str, repo: str, repo_type: str, language: str,
) -> Optional[Dict[str, Any]]:
    """Read file_filters from generation.yaml."""
    try:
        import yaml as _yaml
    except ImportError:
        return None

    storage_dir = get_storage_dir(owner, repo, repo_type, language)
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


def read_manifest(owner: str, repo: str, repo_type: str, language: str) -> Optional[Dict[str, Any]]:
    """Return a manifest suitable for /api/wiki/lookup/list and wiki_status.

    Synthesises a manifest enumerating every page ID (including module index
    pages) so sync.sh can pull them all. Page IDs follow the convention:
      __repo__<stem>  →  repo-level pages/  directory
      <module>__<stem>  →  modules/<module>/pages/  directory

    For each module, prefers the authoritative page list from the module's
    manifest.json (which carries filePaths, importance, relatedPages metadata).
    Falls back to a file-scan when no manifest.json exists yet.
    """
    storage_dir = get_storage_dir(owner, repo, repo_type, language)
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
    return {
        "wiki_structure": {"id": repo_name, "title": repo_name, "pages": pages},
        "multi_module": True,
    }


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


def read_page(owner: str, repo: str, repo_type: str, language: str, page_id: str) -> Optional[str]:
    """Read a single page's markdown content. Returns None if not found."""
    storage_dir = get_storage_dir(owner, repo, repo_type, language)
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
) -> Dict[str, List[str]]:
    """Map `page_id → [source_file, ...]` for every page recorded on disk.

    Reads per-module manifest.json files (namespaced as `<mod>__<page_id>`)
    and the optional repo-level manifest.json (namespaced as `__repo__<page_id>`).
    Source paths are returned verbatim from the manifest.
    """
    storage_dir = get_storage_dir(owner, repo, repo_type, language)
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


def read_full_wiki_multi(owner: str, repo: str, repo_type: str, language: str) -> Optional[Dict[str, Any]]:
    """
    Assemble a multi-module wiki into the WikiCacheData shape.

    Navigation structure (2 levels):
      Level 1 — module sections (one per module)
      Level 2 — pages within each module

    Page ID namespace: "{module_name}__{page_id}" to avoid collisions.
    Repo-level pages use prefix "__repo__".
    """
    try:
        import yaml
    except ImportError:
        return None

    storage_dir = get_storage_dir(owner, repo, repo_type, language)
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
        "file_filters": load_file_filters(owner, repo, repo_type, language),
    }


def read_full_wiki(owner: str, repo: str, repo_type: str, language: str) -> Optional[Dict[str, Any]]:
    """Assemble the full wiki into the WikiCacheData shape."""
    return read_full_wiki_multi(owner, repo, repo_type, language)


def delete_wiki(owner: str, repo: str, repo_type: str, language: str) -> bool:
    """Delete the entire wiki storage directory."""
    import shutil
    storage_dir = get_storage_dir(owner, repo, repo_type, language)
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
) -> List[Dict[str, Any]]:
    """Simple grep search across all page .md files. Returns matching pages with snippets."""
    pages_dir = get_pages_dir(owner, repo, repo_type, language)
    if not os.path.isdir(pages_dir):
        return []

    manifest = read_manifest(owner, repo, repo_type, language) or {}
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


def list_all_wikis() -> List[Dict[str, str]]:
    """List all wiki storage directories on disk."""
    cache_root = os.path.join(get_prelude_root(), "wikicache")
    if not os.path.isdir(cache_root):
        return []
    wikis = []
    for entry in os.listdir(cache_root):
        full = os.path.join(cache_root, entry)
        if not os.path.isdir(full):
            continue
        has_manifest = os.path.exists(os.path.join(full, "manifest.json"))
        has_generation = os.path.exists(os.path.join(full, "generation.yaml"))
        if not (has_manifest or has_generation):
            continue
        # Parse the directory name: {repo_type}__{owner}__{repo}__{language}
        parts = entry.split("__", 3)
        if len(parts) >= 4:
            lang = parts[3]
            # Skip archive/backup directories (e.g. "en.archive-20260417-032851")
            if "." in lang:
                continue
            wikis.append({
                "key": entry,
                "repo_type": parts[0],
                "owner": parts[1],
                "repo": parts[2],
                "language": lang,
                "multi_module": True,
            })
    return wikis


def migrate_legacy_json(
    legacy_path: str,
    owner: str,
    repo: str,
    repo_type: str,
    language: str,
) -> Optional[Dict[str, Any]]:
    """
    Migrate an old-format JSON cache file to the new directory layout.
    Caller provides the identity (owner/repo/type/language) since filenames
    can't be unambiguously parsed when the repo name contains underscores.
    Returns the parsed legacy data if migration succeeded, else None.
    """
    if not os.path.exists(legacy_path):
        return None
    try:
        with open(legacy_path, 'r', encoding='utf-8') as f:
            data = json.load(f)
    except Exception as e:
        logger.error(f"Failed to read legacy cache {legacy_path}: {e}")
        return None

    structure = data.get("wiki_structure", {})
    generated = data.get("generated_pages", {})

    save_manifest(
        owner, repo, repo_type, language,
        wiki_structure=structure,
        repo_info=data.get("repo"),
        provider=data.get("provider"),
        model=data.get("model"),
    )

    for page_id, page_data in generated.items():
        content = page_data.get("content", "") if isinstance(page_data, dict) else ""
        if content:
            save_page(owner, repo, repo_type, language, page_id, content)

    logger.info(f"Migrated {len(generated)} pages from {os.path.basename(legacy_path)}")
    return data
