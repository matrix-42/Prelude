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


# Synthetic modules OWNED BY SUBSYSTEMS, not generated from source. Every
# scanner that treats modules/* as wiki content must skip these; the serving
# layer (read_manifest / page endpoints / zips) deliberately does NOT — they
# ship to skills like any other module. (docs/FAQ_DESIGN.md §3.5, codex O1.)
RESERVED_SYNTHETIC_MODULES = frozenset({"prelude-faq"})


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
    branch: Optional[str] = None, subfolder: str = "",
) -> str:
    """Canonical encoder for the wiki storage key. ALWAYS the 5-part
    branch-aware form `type__owner__repo__scopeId__lang`; a missing/empty
    `branch` raises `ValueError` (delegated to `make_repo_key`) — there is
    no legacy 4-part fallback.

    `subfolder` (default '') folds a subfolder scope into the identity hash
    (docs/SUBFOLDER_WIKI_DESIGN.md). Empty ⇒ byte-identical to the whole-repo
    key. Two wikis of the same repo+branch but different subfolders get
    DISTINCT keys/dirs and coexist (branch+scope-as-identity)."""
    from api.job_model import make_repo_key as _make
    return _make(repo_type, owner, repo, language, branch, subfolder)


def module_scope_tag(branch: Optional[str], parent_subfolder: str = "") -> str:
    """Short tag folded into a module sub-wiki's synthetic repo name to keep
    same-named modules of DIFFERENT scopes (same repo+branch) from colliding.

    **No-op when the parent is whole-repo** (`parent_subfolder == ""`): returns
    "" so the module repo name is byte-identical to today. When the parent is a
    subfolder wiki, returns the parent's FULL `scope_id` + "_" (e.g.
    `b-<16hex>_`), so e.g. root-acme's `common` module and acme/subrepo's
    `common` module get DISTINCT override keys + nested dirs (no cross-write).

    We embed the full 64-bit scope_id (not a truncated 8-hex tag) with its
    `b-` prefix: collision-resistant, and the `b-<16hex>` middle component is
    not a plausible real module/dir name, so concatenation is unambiguous in
    practice (a whole-repo module would have to be literally named
    `b-<16hex>_<name>` to collide)."""
    from api.job_model import normalize_subfolder, scope_id
    if not normalize_subfolder(parent_subfolder):
        return ""
    # scope_id requires a non-empty branch; module sub-wikis always carry the
    # parent's resolved branch.
    return scope_id(branch, parent_subfolder) + "_"


def module_repo_name(parent_repo: str, module_name: str,
                     branch: Optional[str] = None, parent_subfolder: str = "") -> str:
    """Synthetic local-repo name for a module sub-wiki. Whole-repo parent
    (parent_subfolder=="") → `f"{parent_repo}_{module_name}"` (byte-identical to
    today); scoped parent → `f"{parent_repo}_{scope_tag}{module_name}"`."""
    return f"{parent_repo}_{module_scope_tag(branch, parent_subfolder)}{module_name}"


def make_module_key(parent_repo_type: str, owner: str, parent_repo: str,
                    module_name: str, language: str,
                    branch: Optional[str] = None, parent_subfolder: str = "") -> str:
    """Key for a module sub-wiki. Modules are always generated as local repos.

    Branch-aware: carries the PARENT wiki's resolved branch so the module
    sub-job's storage calls (which thread the same branch) compute an
    identical 5-part key and hit the storage-dir override that redirects
    output into the parent's modules/<name>/ dir. Without the branch the
    key would be a legacy 4-part (branchless) key and the override would
    not match → module output would leak into a top-level 4-part dir.

    `parent_subfolder` (default '') folds the parent's scope into the synthetic
    repo name so two same-named modules of different scopes (same repo+branch)
    get DISTINCT keys. Whole-repo parent ⇒ byte-identical to today."""
    return make_wiki_key(
        "local", owner,
        module_repo_name(parent_repo, module_name, branch, parent_subfolder),
        language, branch,
    )


def get_storage_dir(
    owner: str, repo: str, repo_type: str, language: str,
    branch: Optional[str] = None, subfolder: str = "",
) -> str:
    """Return the directory path for a wiki's storage.

    The directory is keyed by the branch+scope-aware 5-part key — main and 7.6,
    and whole-repo vs subfolder-scoped, of the same repo coexist as separate
    dirs. `branch` is required; `subfolder` (default '') scopes the identity.
    For module sub-jobs the resulting key is redirected into the parent's
    modules/<name>/ dir via a storage-dir override.
    """
    key = make_wiki_key(repo_type, owner, repo, language, branch, subfolder)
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
    # CRITICAL: cross-check that the recovered (branch, subfolder) actually
    # hashes back to the 5-part key's identity segment. Without this, a
    # corrupted/swapped generation.yaml could redirect lookups. The 5-part key
    # is the authoritative identity contract; the on-disk metadata only RECOVERS
    # the human-readable names. Mismatch is a definitive miss. Subfolder-aware:
    # a scoped wiki's segment is scope_id(branch, subfolder), not branch_id.
    _sub = (gen.get("init") or {}).get("subfolder") or ""
    try:
        from api.job_model import scope_id as _sid
        if _sid(branch, _sub) != _key_branch_id:
            return None
    except ValueError:
        return None
    return branch


def subfolder_for_key(key: str) -> str:
    """Recover the human-readable subfolder scope for a 5-part wiki key from
    `generation.yaml` `init.subfolder`. Returns '' for a whole-repo wiki (or
    when the metadata is missing) — the subfolder is hashed into the key's
    identity segment and cannot be reversed, so the on-disk metadata is the
    authoritative source (mirrors `branch_for_key`)."""
    from api.job_model import _try_split_5part
    if _try_split_5part(key) is None:
        return ""
    storage_dir = get_storage_dir_by_key(key)
    gen_path = os.path.join(storage_dir, "generation.yaml")
    try:
        import yaml as _yaml
        with open(gen_path, encoding="utf-8") as _f:
            gen = _yaml.safe_load(_f.read()) or {}
    except (FileNotFoundError, IsADirectoryError, NotADirectoryError):
        return ""
    except OSError as e:
        raise BranchMetadataError(
            f"could not read generation.yaml for key {key!r}: {e}") from e
    except _yaml.YAMLError:
        return ""
    if not isinstance(gen, dict):
        return ""
    return (gen.get("init") or {}).get("subfolder") or ""


def get_manifest_path(
    owner: str, repo: str, repo_type: str, language: str,
    branch: Optional[str] = None, subfolder: str = "",
) -> str:
    return os.path.join(get_storage_dir(owner, repo, repo_type, language, branch, subfolder), "manifest.json")


def get_pages_dir(
    owner: str, repo: str, repo_type: str, language: str,
    branch: Optional[str] = None, subfolder: str = "",
) -> str:
    return os.path.join(get_storage_dir(owner, repo, repo_type, language, branch, subfolder), "pages")


def get_page_path(
    owner: str, repo: str, repo_type: str, language: str, page_id: str,
    branch: Optional[str] = None, subfolder: str = "",
) -> str:
    safe_id = _safe_filename(page_id)
    return os.path.join(get_pages_dir(owner, repo, repo_type, language, branch, subfolder), f"{safe_id}.md")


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


def ensure_storage_dir(
    owner: str, repo: str, repo_type: str, language: str,
    branch: Optional[str] = None, subfolder: str = "",
) -> None:
    """Create the storage directory and pages/ subdirectory if missing."""
    pages_dir = get_pages_dir(owner, repo, repo_type, language, branch, subfolder)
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


def get_rounds_dir(owner: str, repo: str, repo_type: str, language: str, page_id: str,
                   branch: Optional[str] = None, subfolder: str = "") -> str:
    safe_id = _safe_filename(page_id)
    return os.path.join(get_storage_dir(owner, repo, repo_type, language, branch, subfolder), "rounds", safe_id)


def round_cache_path(
    owner: str, repo: str, repo_type: str, language: str,
    page_id: str, round_name: str,
    branch: Optional[str] = None, subfolder: str = "",
) -> str:
    """round_name is a short slug e.g. 'round1_api', 'facts', 'revised.marker'."""
    return os.path.join(get_rounds_dir(owner, repo, repo_type, language, page_id, branch, subfolder), round_name)


def read_round_cache(
    owner: str, repo: str, repo_type: str, language: str,
    page_id: str, round_name: str, min_chars: int = 0,
    branch: Optional[str] = None, subfolder: str = "",
) -> Optional[str]:
    """Read cached round output. Returns None if missing or below min_chars."""
    path = round_cache_path(owner, repo, repo_type, language, page_id, round_name, branch, subfolder)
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
    branch: Optional[str] = None, subfolder: str = "",
) -> None:
    """Write a cache entry. Caller is responsible for size-gating before save."""
    rounds_dir = get_rounds_dir(owner, repo, repo_type, language, page_id, branch, subfolder)
    os.makedirs(rounds_dir, exist_ok=True)
    path = os.path.join(rounds_dir, round_name)
    with open(path, 'w', encoding='utf-8') as f:
        f.write(content)
    logger.debug(f"Saved round cache: {path}")


def has_revised_marker(
    owner: str, repo: str, repo_type: str, language: str, page_id: str,
    branch: Optional[str] = None, subfolder: str = "",
) -> bool:
    return os.path.exists(
        round_cache_path(owner, repo, repo_type, language, page_id, "revised.marker", branch, subfolder)
    )


def touch_revised_marker(
    owner: str, repo: str, repo_type: str, language: str, page_id: str,
    reason: str = "revised",
    branch: Optional[str] = None, subfolder: str = "",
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
    rounds_dir = get_rounds_dir(owner, repo, repo_type, language, page_id, branch, subfolder)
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
    branch: Optional[str] = None,
    subfolder: str = "",
    tier: Optional[str] = None,
) -> None:
    """Write the manifest.json with structure metadata only (no page content).

    Branch-aware: the manifest is co-located in the same 5-part storage dir as
    the pages (or, for module sub-jobs, the parent's modules/ dir via the
    storage override) — never a branchless 4-part dir. `subfolder` (default '')
    scopes the identity dir (whole-repo vs subfolder coexist)."""
    ensure_storage_dir(owner, repo, repo_type, language, branch, subfolder)
    manifest_path = get_manifest_path(owner, repo, repo_type, language, branch, subfolder)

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
        # Generation tier — lets the completion audit apply the same per-tier
        # stub threshold the resume loader uses (None on legacy manifests).
        "tier": tier,
    }
    with open(manifest_path, 'w', encoding='utf-8') as f:
        json.dump(manifest, f, indent=2)
    logger.debug(f"Saved manifest: {manifest_path}")


def patch_manifest_file_filters(
    owner: str, repo: str, repo_type: str, language: str,
    file_filters: Dict[str, Any],
    branch: Optional[str] = None, subfolder: str = "",
) -> None:
    """Merge file_filters into an existing manifest.json without overwriting other fields.

    Used for multi-module wikis where the parent manifest is written by the
    orchestrator (via generation.yaml) but does not carry file_filters.
    """
    manifest_path = get_manifest_path(owner, repo, repo_type, language, branch, subfolder)
    manifest: Dict[str, Any] = {}
    if os.path.isfile(manifest_path):
        try:
            with open(manifest_path, encoding="utf-8") as _f:
                manifest = json.load(_f)
        except Exception:
            pass
    manifest["file_filters"] = file_filters
    ensure_storage_dir(owner, repo, repo_type, language, branch, subfolder)
    with open(manifest_path, "w", encoding="utf-8") as _f:
        json.dump(manifest, _f, indent=2)
    logger.debug(f"Patched file_filters into manifest: {manifest_path}")


def save_file_filters(
    owner: str, repo: str, repo_type: str, language: str,
    file_filters: Dict[str, Any],
    branch: Optional[str] = None, subfolder: str = "",
) -> None:
    """Persist file_filters to generation.yaml immediately (pre-completion).

    Written as soon as the user clicks Generate so the values survive a page
    refresh during a long-running job.  generation.yaml is the single
    authoritative store for generation config; manifest.json is output
    metadata and is only updated at job completion.

    Phase 3: branch-aware — filters land in the (repo, branch) wiki dir
    so two branches of the same repo don't share file_filters. `subfolder`
    (default '') scopes further so whole-repo and subfolder wikis don't share.

    Creates the wiki directory and a minimal generation.yaml if neither exists.
    """
    storage_dir = get_storage_dir(owner, repo, repo_type, language, branch, subfolder)
    update_generation_yaml_safe(storage_dir, {"file_filters": file_filters})
    logger.debug(f"Saved file_filters to {os.path.join(storage_dir, 'generation.yaml')}")


def load_file_filters(
    owner: str, repo: str, repo_type: str, language: str,
    branch: Optional[str] = None, subfolder: str = "",
) -> Optional[Dict[str, Any]]:
    """Read file_filters from generation.yaml.

    Phase 4 fix: branch-aware. Without `branch`, this would read from
    the legacy 4-part storage dir and return None for branch-aware
    wikis, leaving the regen modal's file-filter inputs blank.
    `subfolder` (default '') scopes the identity dir.
    """
    try:
        import yaml as _yaml
    except ImportError:
        return None

    storage_dir = get_storage_dir(owner, repo, repo_type, language, branch, subfolder)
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
    branch: Optional[str] = None, subfolder: str = "",
) -> None:
    """Write a single page's markdown content to disk (branch-aware: lands in
    the 5-part storage dir, or — for module sub-jobs — the parent's modules/
    dir via the 5-part storage override). `subfolder` (default '') scopes the
    identity dir."""
    ensure_storage_dir(owner, repo, repo_type, language, branch, subfolder)
    page_path = get_page_path(owner, repo, repo_type, language, page_id, branch, subfolder)
    with open(page_path, 'w', encoding='utf-8') as f:
        f.write(content)
    logger.debug(f"Saved page: {page_path}")


def read_manifest(
    owner: str, repo: str, repo_type: str, language: str,
    branch: Optional[str] = None, subfolder: str = "",
) -> Optional[Dict[str, Any]]:
    """Return a manifest suitable for /api/wiki/lookup/list and wiki_status.

    Synthesises a manifest enumerating every page ID (including module index
    pages) so sync.sh can pull them all. Page IDs follow the convention:
      __repo__<stem>  →  repo-level pages/  directory
      <module>__<stem>  →  modules/<module>/pages/  directory

    For each module, prefers the authoritative page list from the module's
    manifest.json (which carries filePaths, importance, relatedPages metadata).
    Falls back to a file-scan when no manifest.json exists yet.

    Branch-aware: `branch` selects the 5-part storage dir (required —
    a missing branch raises via make_repo_key). `subfolder` (default '')
    scopes the identity dir.

    `include_content=False` (U14e bootstrap): assemble the SAME navigation
    structure but skip reading page bodies — page entries carry content=''
    and `generated_pages` stays empty. One assembly path, no drift.
    """
    storage_dir = get_storage_dir(owner, repo, repo_type, language, branch, subfolder)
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
    # Combined sync signature (FAQ_DESIGN §3.6, codex A9): FAQ-only changes
    # must move the signature or skills never re-sync FAQ artifacts. Kept
    # SEPARATE from generated_at, which drives home-card freshness semantics.
    faq_rev = (gen.get("faq") or {}).get("revision")
    revision = f"{generated_at or ''}+faq:{faq_rev}" if faq_rev else generated_at
    return {
        "wiki_structure": {"id": repo_name, "title": repo_name, "pages": pages},
        "multi_module": True,
        "generated_at": generated_at,
        "revision": revision,
    }


def find_key_by_repo_branch(
    repo: str, branch: str, subfolder: Optional[str] = None,
) -> list:
    """Scan wikicache for 5-part keys whose repo name and branch both match.

    `subfolder` disambiguates a whole-repo wiki from a subfolder wiki of the
    SAME repo+branch (both otherwise match → an ambiguous 409):
      None  → match ANY subfolder scope (legacy callers, unchanged behaviour).
      ""    → whole-repo wiki ONLY (generation.yaml init.subfolder empty/absent).
      "<x>" → that subfolder scope ONLY.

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
            gen_sub = (gen.get("init") or {}).get("subfolder") or ""
            if branch_name == branch and (subfolder is None or gen_sub == subfolder):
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
    branch: Optional[str] = None, subfolder: str = "",
) -> Optional[str]:
    """Read a single page's markdown content. Returns None if not found.

    Phase 3/4: branch-aware when `branch` is provided. `subfolder` (default '')
    scopes the identity dir."""
    storage_dir = get_storage_dir(owner, repo, repo_type, language, branch, subfolder)
    path = _resolve_multi_page_path(storage_dir, page_id)

    if path is None or not os.path.exists(path):
        return None
    try:
        with open(path, 'r', encoding='utf-8') as f:
            return f.read()
    except Exception as e:
        logger.error(f"Failed to read page {path}: {e}")
        return None


def list_completed_page_ids(owner: str, repo: str, repo_type: str, language: str,
                            branch: Optional[str] = None, subfolder: str = "") -> List[str]:
    """Return the list of page_ids that have a .md file on disk."""
    pages_dir = get_pages_dir(owner, repo, repo_type, language, branch, subfolder)
    if not os.path.isdir(pages_dir):
        return []
    return [os.path.splitext(f)[0] for f in os.listdir(pages_dir) if f.endswith('.md')]


# ---------------------------------------------------------------------------
# Source-file-per-page index (used by STALE_UPDATE)
# ---------------------------------------------------------------------------

def read_page_sources(
    owner: str, repo: str, repo_type: str, language: str,
    branch: Optional[str] = None, subfolder: str = "",
) -> Dict[str, List[str]]:
    """Map `page_id → [source_file, ...]` for every page recorded on disk.

    Reads per-module manifest.json files (namespaced as `<mod>__<page_id>`)
    and the optional repo-level manifest.json (namespaced as `__repo__<page_id>`).
    Source paths are returned verbatim from the manifest.

    Phase 3/4: branch-aware when `branch` is provided. `subfolder` (default '')
    scopes the identity dir.
    """
    storage_dir = get_storage_dir(owner, repo, repo_type, language, branch, subfolder)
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
            if mod in RESERVED_SYNTHETIC_MODULES:
                continue  # FAQ pages are never source-bearing (FAQ_DESIGN §3.5)
            mod_manifest = os.path.join(modules_dir, mod, "manifest.json")
            if not os.path.isfile(mod_manifest):
                continue
            try:
                with open(mod_manifest, "r", encoding="utf-8") as f:
                    _consume(json.load(f), prefix=f"{mod}__")
            except Exception as e:
                logger.warning(f"read_page_sources: failed to read {mod_manifest}: {e}")

    repo_manifest_path = get_manifest_path(owner, repo, repo_type, language, branch, subfolder)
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
    branch: Optional[str] = None, subfolder: str = "",
) -> set:
    """Page IDs whose source list intersects `changed_files`.

    `changed_files` items must be relative to the repo root (the same
    convention as `manifest.json` `filePaths`). An empty
    `changed_files` returns an empty set without reading the manifest.

    Used by `STALE_UPDATE` to compute the regen target list from
    `git log --name-only`. `subfolder` (default '') scopes the identity dir.
    """
    changed = set(changed_files or ())
    if not changed:
        return set()
    sources = read_page_sources(owner, repo, repo_type, language, branch, subfolder)
    return {
        page_id for page_id, files in sources.items()
        if changed.intersection(files)
    }


def read_full_wiki_multi(
    owner: str, repo: str, repo_type: str, language: str,
    branch: Optional[str] = None, subfolder: str = "",
    include_content: bool = True,
) -> Optional[Dict[str, Any]]:
    """
    Assemble a multi-module wiki into the WikiCacheData shape.

    Navigation structure (2 levels):
      Level 1 — module sections (one per module)
      Level 2 — pages within each module

    Page ID namespace: "{module_name}__{page_id}" to avoid collisions.
    Repo-level pages use prefix "__repo__".

    Branch-aware: `branch` selects the 5-part storage dir (required —
    a missing branch raises via make_repo_key). `subfolder` (default '')
    scopes the identity dir.

    `include_content=False` (U14e bootstrap): assemble the SAME navigation
    structure but skip reading page bodies — page entries carry content=''
    and `generated_pages` stays empty. One assembly path, no drift.
    """
    try:
        import yaml
    except ImportError:
        return None

    storage_dir = get_storage_dir(owner, repo, repo_type, language, branch, subfolder)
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
            content = open(md_path, encoding="utf-8").read() if include_content else ""
            all_pages.append({"id": pid, "title": title, "content": content, "filePaths": [], "importance": "high", "relatedPages": []})
            if include_content:
                generated_pages[pid] = {"id": pid, "title": title, "content": content, "filePaths": [], "importance": "high", "relatedPages": []}
            repo_section_pages.append(pid)
    # FAQ rankings sits ADJACENT, directly below Architecture Overview (user
    # requirement; codex consult: sibling page, not a one-page section). The
    # id keeps the module namespace so conflict routing/page lookup still
    # resolve to modules/prelude-faq/pages/rankings.md.
    _faq_rankings_md = os.path.join(modules_dir, "prelude-faq", "pages",
                                    "rankings.md")
    if os.path.isfile(_faq_rankings_md):
        pid = "prelude-faq__rankings"
        content = open(_faq_rankings_md, encoding="utf-8").read() if include_content else ""
        entry = {"id": pid, "title": "FAQ Rankings", "content": content,
                 "filePaths": [], "importance": "medium", "relatedPages": []}
        all_pages.append(entry)
        if include_content:
            generated_pages[pid] = entry
        repo_section_pages.append(pid)

    if repo_section_pages:
        sections.append({"id": "__repo__", "title": repo_name, "pages": repo_section_pages})
        root_sections.append("__repo__")

    # --- Module sections ---
    # Baseline from generation.yaml (repo/run level) so "In effect" doesn't
    # depend solely on a module manifest carrying guidance_used (Codex
    # fragility fix). A module manifest value still fills in if gen lacks it.
    guidance_used: Optional[str] = gen.get("guidance_used")
    record_modules = {m["name"]: m for m in gen.get("record", {}).get("modules", [])}

    # --- FAQ section (above all module sections; user requirement) ---
    # Placement/OWNERSHIP: content comes from FAQ_MAINTENANCE artifacts; this
    # is display only. index.md hidden (like every module); rankings.md lives
    # under Architecture Overview above. Manifest order = freshness order;
    # titles = canonical question (manifest) with H1 fallback (codex AMEND).
    _faq_dir = os.path.join(modules_dir, "prelude-faq")
    _faq_pages_dir = os.path.join(_faq_dir, "pages")
    if os.path.isdir(_faq_pages_dir):
        import json as _json
        _faq_manifest: Dict[str, Any] = {}
        _mpath = os.path.join(_faq_dir, "manifest.json")
        if os.path.isfile(_mpath):
            try:
                _faq_manifest = _json.load(open(_mpath, encoding="utf-8"))
            except Exception:
                _faq_manifest = {}
        _ordered = [p for p in (_faq_manifest.get("wiki_structure") or {})
                    .get("pages", [])
                    if p.get("id") not in ("index", "rankings")]
        _on_disk = {f[:-3] for f in os.listdir(_faq_pages_dir)
                    if f.endswith(".md")} - {"index", "rankings"}
        # manifest ∩ disk ONLY (codex intent C4): disk leftovers that fell out
        # of the manifest are not published content and must not render.
        _order = [p["id"] for p in _ordered if p.get("id") in _on_disk]
        _titles = {p["id"]: p.get("title") for p in _ordered}
        faq_section_pages: list[str] = []
        for _stem in _order:
            _fp = os.path.join(_faq_pages_dir, f"{_stem}.md")
            try:
                _content = open(_fp, encoding="utf-8").read() if include_content else ""
                if not include_content and not os.path.isfile(_fp):
                    continue
            except OSError:
                continue
            _title = _titles.get(_stem) or _extract_h1(_fp) or \
                _stem.replace("-", " ").title()
            _pid = f"prelude-faq__{_stem}"
            _entry = {"id": _pid, "title": _title, "content": _content,
                      "filePaths": [], "importance": "medium",
                      "relatedPages": []}
            all_pages.append(_entry)
            if include_content:
                generated_pages[_pid] = _entry
            faq_section_pages.append(_pid)
        if faq_section_pages:
            sections.append({"id": "prelude-faq", "title": "FAQ",
                             "pages": faq_section_pages})
            root_sections.append("prelude-faq")

    if os.path.isdir(modules_dir):
        for mod_dir in sorted(os.listdir(modules_dir)):
            if mod_dir in RESERVED_SYNTHETIC_MODULES:
                continue  # FAQ rendered above as its own section (+ rankings under the arch overview); generic module loop skips it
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
                content = open(os.path.join(mod_pages_dir, fname), encoding="utf-8").read() if include_content else ""
                entry = {"id": pid, "title": title, "content": content, "filePaths": [], "importance": importance, "relatedPages": []}
                all_pages.append(entry)
                if include_content:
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
        # localPath must be the CLONE ROOT, not the analysis root: for a
        # subfolder-scoped wiki `init.repo_path` is the scope_root
        # (clone/<subfolder>), and the FE pairs this with `?subfolder=` — using
        # scope_root would double-apply the subfolder on view/regen. Prefer
        # `init.clone_root` (persisted for scoped wikis); fall back to repo_path
        # for whole-repo wikis where clone_root == repo_path (byte-identical).
        "repo": {"owner": owner, "repo": repo, "type": repo_type,
                 "localPath": gen.get("init", {}).get("clone_root") or gen.get("init", {}).get("repo_path"),
                 "repoUrl": None},
        "provider": None,
        "model": None,
        "git": gen.get("git"),
        "guidance_used": guidance_used,
        "multi_module": True,
        "file_filters": load_file_filters(owner, repo, repo_type, language, branch, subfolder),
    }


def read_wiki_bootstrap(
    owner: str, repo: str, repo_type: str, language: str,
    branch: Optional[str] = None, subfolder: str = "",
    initial_page_id: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """U14e structure-first bootstrap: the full navigation model WITHOUT page
    bodies, plus ONE initial page's content, a revision signature and a
    completeness verdict — so the repo page renders in one small round-trip
    instead of downloading every page (9.5MB for a 217-page wiki).

    Completeness: every page id DECLARED by a module manifest exists on disk
    (partial generations declare more than they have). The structure itself
    is disk-derived, so structure pages always exist.
    """
    base = read_full_wiki_multi(owner, repo, repo_type, language, branch,
                                subfolder, include_content=False)
    if not base:
        return None
    storage_dir = get_storage_dir(owner, repo, repo_type, language, branch, subfolder)

    # Revision: generation timestamp + FAQ revision (same synthesis as the
    # skill lookup surface — FAQ-only changes must move the signature).
    revision = None
    gen_path = os.path.join(storage_dir, "generation.yaml")
    if os.path.isfile(gen_path):
        try:
            import yaml
            gen = yaml.safe_load(open(gen_path, encoding="utf-8")) or {}
            generated_at = (gen.get("git") or {}).get("generated_at")
            faq_rev = (gen.get("faq") or {}).get("revision")
            revision = (f"{generated_at or ''}+faq:{faq_rev}"
                        if faq_rev else generated_at)
        except Exception:
            revision = None

    # Completeness: manifest-declared page ids vs disk.
    is_complete = True
    modules_dir = os.path.join(storage_dir, "modules")
    if os.path.isdir(modules_dir):
        import json as _json
        for mod in sorted(os.listdir(modules_dir)):
            mpath = os.path.join(modules_dir, mod, "manifest.json")
            pdir = os.path.join(modules_dir, mod, "pages")
            if not os.path.isfile(mpath):
                continue
            try:
                manifest = _json.load(open(mpath, encoding="utf-8"))
            except Exception:
                continue
            declared = [p.get("id") for p in
                        (manifest.get("wiki_structure") or {}).get("pages", [])
                        if p.get("id")]
            for pid in declared:
                stem = pid[len("__repo__"):] if pid.startswith("__repo__") else pid
                if not os.path.isfile(os.path.join(pdir, f"{stem}.md")):
                    is_complete = False
                    break
            if not is_complete:
                break
    pages = (base.get("wiki_structure") or {}).get("pages", [])
    if not pages:
        is_complete = False

    # Initial page content: the requested id, else the first structure page.
    # The requested id is QUERY-CONTROLLED: honor it only when it exactly
    # matches a structure page id — anything else (unknown ids, ../ traversal
    # attempts) falls back to the first page instead of reaching the resolver.
    initial_page = None
    structure_ids = {p["id"] for p in pages if p.get("id")}
    want = (initial_page_id if initial_page_id in structure_ids
            else (pages[0]["id"] if pages else None))
    if want:
        ppath = _resolve_multi_page_path(storage_dir, want)
        if ppath and os.path.isfile(ppath):
            try:
                initial_page = {"id": want,
                                "content": open(ppath, encoding="utf-8").read()}
            except OSError:
                initial_page = None

    base.pop("generated_pages", None)
    base.update({
        "revision": revision,
        "is_complete": is_complete,
        "completed_page_ids": [p["id"] for p in pages],
        "initial_page": initial_page,
    })
    return base


def read_full_wiki(
    owner: str, repo: str, repo_type: str, language: str,
    branch: Optional[str] = None, subfolder: str = "",
) -> Optional[Dict[str, Any]]:
    """Assemble the full wiki into the WikiCacheData shape. Branch-aware
    when `branch` is provided (Phase 3 / branch-as-identity). `subfolder`
    (default '') scopes the identity dir."""
    return read_full_wiki_multi(owner, repo, repo_type, language, branch, subfolder)


def delete_wiki(
    owner: str, repo: str, repo_type: str, language: str,
    branch: Optional[str] = None, subfolder: str = "",
) -> bool:
    """Delete the entire wiki storage directory.

    Phase 3/4: branch-aware — when `branch` is provided, only the
    5-part branch-keyed dir is deleted; other branches of the same
    repo are untouched. `subfolder` (default '') scopes the identity dir,
    so deleting a scope leaves sibling scopes/whole-repo intact."""
    import shutil
    storage_dir = get_storage_dir(owner, repo, repo_type, language, branch, subfolder)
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


def archive_wiki(owner: str, repo: str, repo_type: str, language: str,
                 branch: Optional[str] = None, subfolder: str = "") -> Optional[str]:
    """Move the current wiki dir aside as an archive; return the archive path.

    The archive name is `<key>.archive-<YYYYMMDD-HHmmss>` next to the original.
    Also prunes older archives, keeping at most ARCHIVE_KEEP most recent.

    Returns the new archive path, or None if there was nothing to archive.
    `subfolder` (default '') scopes the identity dir.
    """
    import shutil
    storage_dir = get_storage_dir(owner, repo, repo_type, language, branch, subfolder)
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
    branch: Optional[str] = None, subfolder: str = "",
) -> List[Dict[str, Any]]:
    """Simple grep search across all page .md files. Returns matching pages with snippets.

    Phase 3/4: branch-aware when `branch` is provided. `subfolder` (default '')
    scopes the identity dir.
    """
    storage_dir = get_storage_dir(owner, repo, repo_type, language, branch, subfolder)

    manifest = read_manifest(owner, repo, repo_type, language, branch, subfolder) or {}
    structure_pages = {p["id"]: p for p in manifest.get("wiki_structure", {}).get("pages", [])}

    # Search targets: repo-level pages/ (bare stems — read_page resolves them
    # via its bare-ID fallback) plus every modules/<m>/pages/ dir (namespaced
    # <module>__<stem> IDs, same convention as read_manifest/read_page).
    # Synthetic modules (e.g. prelude-faq) stay searchable: search belongs to
    # the serving layer, which deliberately ships them to skills.
    scan_dirs = []  # (dir_path, id_prefix)
    pages_dir = os.path.join(storage_dir, "pages")
    if os.path.isdir(pages_dir):
        scan_dirs.append((pages_dir, ""))
    modules_dir = os.path.join(storage_dir, "modules")
    if os.path.isdir(modules_dir):
        for mod in sorted(os.listdir(modules_dir)):
            mod_pages = os.path.join(modules_dir, mod, "pages")
            if os.path.isdir(mod_pages):
                scan_dirs.append((mod_pages, f"{mod}__"))

    query_lower = query.lower()
    results = []

    for dir_path, id_prefix in scan_dirs:
        for fname in sorted(os.listdir(dir_path)):
            if not fname.endswith('.md'):
                continue
            stem = os.path.splitext(fname)[0]
            page_id = f"{id_prefix}{stem}"
            fp = os.path.join(dir_path, fname)
            try:
                with open(fp, 'r', encoding='utf-8') as f:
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
                # The page's own H1 is the authoritative display title —
                # read_manifest synthesizes stem-derived titles for root
                # pages, which would otherwise mask the real heading.
                # (Manifest keys repo-level pages as __repo__<stem>; search
                # emits them bare, so try both key forms.)
                page_info = (structure_pages.get(page_id)
                             or structure_pages.get(f"__repo__{page_id}") or {})
                title = (_extract_h1(fp) or page_info.get("title")
                         or stem.replace("-", " ").title())
                results.append({
                    "page_id": page_id,
                    "title": title,
                    "match_count": count,
                    "snippet": f"...{snippet}...",
                })
            except Exception as e:
                logger.warning(f"Failed to search {fname}: {e}")

    results.sort(key=lambda r: r["match_count"], reverse=True)
    return results[:max_results]


def list_all_wikis() -> List[Dict[str, Any]]:
    """List all wiki storage directories on disk.

    Branch-as-identity: only 5-part branch-aware dirs
    (`{type}__{owner}__{repo}__b-<hex>__{lang}`) are wikis. The
    human-readable `branch` is recovered from `generation.yaml` when
    present, else null. Legacy 4-part (branchless) dirs are NOT wikis and
    are ignored entirely — there is no migration or branchless fallback
    anymore; a stray 4-part dir is dead data the operator can delete.
    Archives (`.archive-*`) are skipped.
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

        # Only 5-part branch-aware keys: {type}__{owner}__{repo}__b-<hex>__{lang}
        p5 = _try_split_5part(entry)
        if p5 is None:
            continue  # branchless 4-part dir — not a wiki, ignore
        rt, ow, rp, bid, lg = p5
        if "." in lg:  # skip archive/backup dirs
            continue
        # Recover the human-readable branch AND the subfolder scope from
        # generation.yaml. subfolder is exposed (generic-skill support) so a
        # local agent can match its working path to the right scope — it is
        # otherwise baked opaquely into branch_id and unrecoverable by the
        # client. Three-valued: '' = confirmed whole-repo (parsed yaml with no
        # subfolder, or a pre-subfolder manifest-only wiki — whole-repo by
        # construction); None = metadata UNREADABLE — clients must never
        # auto-match such an entry (fail-open-as-whole-repo would let a
        # corrupt scoped wiki shadow the real whole-repo one).
        branch_name: Optional[str] = None
        subfolder: Optional[str] = ""
        try:
            import yaml as _yaml
            gen_path = os.path.join(full, "generation.yaml")
            if os.path.isfile(gen_path):
                with open(gen_path, encoding="utf-8") as _f:
                    gen = _yaml.safe_load(_f)
                # Structural validation, not just parseability: a yaml that
                # parses to the wrong SHAPE (top-level list, init as a list,
                # subfolder as 0/list/dict) is corrupt metadata and must land
                # on the None/None path, never fail open as whole-repo.
                if gen is None:
                    gen = {}
                if not isinstance(gen, dict):
                    raise ValueError("generation.yaml is not a mapping")
                _init = gen.get("init")
                if _init is None:
                    _init = {}
                if not isinstance(_init, dict):
                    raise ValueError("init is not a mapping")
                _git = gen.get("git")
                if _git is None:
                    _git = {}
                if not isinstance(_git, dict):
                    raise ValueError("git is not a mapping")
                _b = _init.get("branch") or _git.get("branch")
                branch_name = _b if isinstance(_b, str) and _b else None
                _sf = _init.get("subfolder")
                if _sf in (None, ""):
                    subfolder = ""
                elif isinstance(_sf, str):
                    subfolder = _sf
                else:
                    raise ValueError("subfolder is not a string")
        except Exception:
            branch_name = None
            subfolder = None
        wikis.append({
            "key": entry,
            "repo_type": rt,
            "owner": ow,
            "repo": rp,
            "language": lg,
            "branch_id": bid,
            "branch": branch_name,
            "subfolder": subfolder,
            "multi_module": True,
        })
    return wikis



# ---------------------------------------------------------------------------
# Completion audit — planned pages vs disk (docs/NO_LOST_PAGES_PLAN.md)
# ---------------------------------------------------------------------------

# Per-tier stub thresholds — MUST mirror wiki_generator._MIN_PAGE_CHARS_BY_TIER
# (the resume loader's floors). Manifests written since the no-lost-pages work
# persist their tier; legacy manifests without one fall back to the smallest
# tier's floor (conservative: never false-positives a healthy page).
AUDIT_MIN_CHARS_BY_TIER = {"large": 3000, "medium": 800, "small": 400}
AUDIT_MIN_PAGE_CHARS = 400

# Large-tier wikis owe the UNCONDITIONAL Phase 5 synthesis pages. They are
# appended to the manifest only WHEN generated, so a module that never
# reached Phase 5 would otherwise be invisible to the audit (user-reported
# blind spot). business-flows (gated on a non-empty callgraph) and
# data-aggregation-patterns (best-effort, failure contained) can be
# LEGITIMATELY absent — demanding them would spin futile backfills, so the
# audit only requires the two the pipeline always attempts.
AUDIT_REQUIRED_SYNTHESIS = ("architecture-overview", "api-reference")


def audit_missing_pages(repo_key: str,
                        min_chars: int = AUDIT_MIN_PAGE_CHARS) -> list:
    """List planned pages whose .md is missing or a stub on disk.

    Planned = wiki_structure.pages[].id of every real manifest.json under
    the wiki (root + modules/*) — the same disk-is-truth contract the resume
    loader uses. Returns sorted ["<module|.>:<page_id>", ...]; empty list
    means the wiki is complete. Best-effort: unreadable manifests are
    skipped (never raises).
    """
    missing: list = []
    seen_paths: set = set()
    try:
        root = get_storage_dir_by_key(repo_key)
        if not os.path.isdir(root):
            return []
        manifest_dirs = [(".", root)]
        modules_root = os.path.join(root, "modules")
        if os.path.isdir(modules_root):
            for mod in sorted(os.listdir(modules_root)):
                if mod in RESERVED_SYNTHETIC_MODULES:
                    # FAQ pages are short by design and owned by FAQ_MAINTENANCE;
                    # auditing them here would flag them as stubs and spawn
                    # generate-wiki backfills (FAQ_DESIGN §3.5 Trap A, codex A7).
                    continue
                mdir = os.path.join(modules_root, mod)
                if os.path.isdir(mdir):
                    manifest_dirs.append((mod, mdir))
        for scope, base in manifest_dirs:
            mpath = os.path.join(base, "manifest.json")
            if not os.path.isfile(mpath):
                continue
            try:
                with open(mpath, encoding="utf-8") as f:
                    manifest = json.load(f)
            except Exception:
                continue
            floor = AUDIT_MIN_CHARS_BY_TIER.get(manifest.get("tier"),
                                                min_chars)
            planned = list(
                (manifest.get("wiki_structure") or {}).get("pages", []))
            if manifest.get("tier") == "large":
                have = {p.get("id") for p in planned}
                planned += [{"id": sid} for sid in AUDIT_REQUIRED_SYNTHESIS
                            if sid not in have]
            for page in planned:
                pid = page.get("id")
                if not pid:
                    continue
                # Bare ids resolve relative to their manifest's own dir;
                # legacy namespaced ids (__repo__x / mod__x) resolve from
                # root regardless of which manifest carries them.
                if "__" in pid:
                    ppath = _resolve_multi_page_path(root, pid)
                else:
                    ppath = os.path.join(base, "pages", f"{pid}.md")
                if ppath in seen_paths:
                    continue
                seen_paths.add(ppath)
                # Character length, not byte size — the resume loader
                # compares len(content), and UTF-8 pages differ.
                try:
                    with open(ppath, encoding="utf-8", errors="replace") as pf:
                        ok = len(pf.read()) >= floor
                except OSError:
                    ok = False
                if not ok:
                    missing.append(f"{scope}:{pid}")
    except Exception as e:
        logger.warning(f"audit_missing_pages({repo_key}) failed: {e}")
        return []
    return sorted(missing)
