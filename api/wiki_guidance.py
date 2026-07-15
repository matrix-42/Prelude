"""
wiki_guidance.py — User-authored guidance for wiki generation.

One markdown file per **wiki identity**, stored *outside* the source tree at
`~/.prelude/guidance/<repo_type>__<owner>__<repo>__<scope_id>.md`, where
`scope_id = scope_id(branch, subfolder)` (api.job_model). The entire file is
appended to every LLM prompt during generation so every phase sees the same
repo-specific hints.

Why identity-keyed (per repo + branch + subfolder), not repo-level:
- Guidance is entered when you onboard *a wiki*, so it belongs to the full wiki
  identity — not the repo, not the branch (docs/SUBFOLDER_WIKI_DESIGN.md §8).
- Repo-level keying (`{type}__{owner}__{repo}.md`) silently bled guidance across
  branches AND would bleed across subfolders. Identity-keying fixes both.

Backward compatibility (lazy migration):
- The OLD repo-level path `{type}__{owner}__{repo}.md` is the LEGACY layout.
- Callers that do NOT pass `branch` (un-threaded paths) keep using the legacy
  path verbatim → byte-identical to pre-change behavior.
- When `branch` IS passed for a WHOLE-REPO wiki (subfolder=="") and no identity
  file exists yet, `read_guidance_file` FALLS BACK to the legacy file — so
  existing repo-level guidance keeps showing for the whole-repo wiki until it is
  re-saved (which writes the identity file and shadows the legacy one). A
  subfolder wiki (subfolder!="") never inherits the legacy file.

Why outside the source tree:
- Source repos stay clean (no .prelude/ dir to commit by accident).
- Guidance travels with the identity, not any particular on-disk clone.
- Lives next to `~/.prelude/wikicache/` and survives repo deletions/moves.

Precedence:
    effective_guidance = request.custom_guidance                          # UI override
                     ?? read_guidance_file(type, owner, repo, branch, sub)  # stored
                     ?? ""
"""
from __future__ import annotations

import logging
import os
import re
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

MAX_GUIDANCE_BYTES = 32 * 1024  # 32 KB hard cap


def _sanitize(s: str) -> str:
    return re.sub(r"[^a-zA-Z0-9._-]", "_", s or "")


def guidance_root() -> Path:
    # Honour the configurable/isolated prelude root (prod == ~/.prelude); a
    # hardcoded ~/.prelude/guidance would be shared across xdist test workers.
    from api.wiki_storage import get_prelude_root
    return Path(get_prelude_root()) / "guidance"


def guidance_file_path(
    repo_type: str, owner: str, repo: str,
    branch: Optional[str] = None, subfolder: str = "",
) -> Path:
    """Path to the guidance file for a wiki identity.

    - `branch` truthy → IDENTITY path
      `{type}__{owner}__{repo}__{scope_id(branch, subfolder)}.md`. With
      subfolder=="" the scope_id is `branch_id(branch)`, so this is a *new*
      branch-keyed path (distinct from the legacy repo-level file).
    - `branch` None/"" → LEGACY repo-level path `{type}__{owner}__{repo}.md`
      (backward compat for un-threaded callers; byte-identical to pre-change).
    """
    base = f"{_sanitize(repo_type)}__{_sanitize(owner)}__{_sanitize(repo)}"
    if branch:
        # Import here to avoid a module-load cycle (job_model imports nothing
        # from us, but keep the dependency lazy and explicit).
        from api.job_model import scope_id
        key = f"{base}__{_sanitize(scope_id(branch, subfolder))}.md"
    else:
        # A subfolder-scoped wiki's identity is (branch + subfolder); it cannot
        # be keyed by subfolder alone. Reject subfolder-without-branch loudly so
        # it can never silently OVERWRITE the whole-repo legacy file.
        from api.job_model import normalize_subfolder
        if normalize_subfolder(subfolder):
            raise ValueError(
                "subfolder requires a branch: cannot key guidance by subfolder "
                f"without a branch (subfolder={subfolder!r})"
            )
        key = f"{base}.md"
    return guidance_root() / key


def _read_capped(path: Path) -> Optional[str]:
    """Read a guidance file, applying MAX_GUIDANCE_BYTES truncation.

    Returns the (possibly truncated) text, or None if the file is absent or
    unreadable. None lets the caller distinguish "no file" from "empty file".
    """
    try:
        if not path.is_file():
            return None
        text = path.read_text(encoding="utf-8")
        if len(text.encode("utf-8")) > MAX_GUIDANCE_BYTES:
            logger.warning(
                f"Guidance file {path} exceeds {MAX_GUIDANCE_BYTES} bytes; truncating"
            )
            text = text.encode("utf-8")[:MAX_GUIDANCE_BYTES].decode("utf-8", errors="ignore")
        return text
    except Exception as e:
        logger.warning(f"Failed to read guidance file {path}: {e}")
        return None


def read_guidance_file(
    repo_type: str, owner: str, repo: str,
    branch: Optional[str] = None, subfolder: str = "",
) -> str:
    """Return the stored guidance for this wiki identity, or '' if absent.

    - `branch` given → read the IDENTITY path. If it is absent AND the wiki is
      whole-repo (subfolder==""), FALL BACK to the LEGACY repo-level file (lazy
      migration: pre-existing repo-level guidance keeps resolving for the
      whole-repo wiki until it is re-saved). A SUBFOLDER wiki (subfolder!="")
      does NOT inherit the legacy file → returns '' when its identity file is
      absent.
    - `branch` None/"" → read the LEGACY path (un-threaded back-compat).
    """
    if not (repo_type and owner and repo):
        return ""

    if branch:
        identity_path = guidance_file_path(repo_type, owner, repo, branch, subfolder)
        # An EXISTING identity file always wins — even if empty (a user who
        # cleared guidance shadows the legacy file) or unreadable (we must NOT
        # silently fall back to *different* legacy content). The fallback
        # decision keys on file EXISTENCE, not on read success, so a present
        # but unreadable identity file returns "" rather than leaking legacy.
        if identity_path.is_file():
            return _read_capped(identity_path) or ""
        # Identity file absent → only the WHOLE-REPO wiki inherits the legacy
        # repo-level file (lazy migration). A subfolder wiki never inherits it.
        from api.job_model import normalize_subfolder
        if not normalize_subfolder(subfolder):
            legacy_path = guidance_file_path(repo_type, owner, repo)
            if legacy_path.is_file():
                return _read_capped(legacy_path) or ""
        return ""

    # Un-threaded caller (branch=None) → legacy path verbatim (back-compat).
    # Pass subfolder so guidance_file_path raises on subfolder-without-branch
    # rather than silently reading the legacy file.
    return _read_capped(guidance_file_path(repo_type, owner, repo, None, subfolder)) or ""


def guidance_exists(
    repo_type: str, owner: str, repo: str,
    branch: Optional[str] = None, subfolder: str = "",
) -> bool:
    """Whether a guidance file physically backs this identity's read.

    True if the identity file exists, or — for a whole-repo wiki with no
    identity file yet — the legacy repo-level file exists (lazy migration).
    Independent of emptiness: a present-but-empty file counts as existing (the
    user intentionally cleared it). Lets the API report an accurate `exists`
    distinct from "resolved text is empty".
    """
    if not (repo_type and owner and repo):
        return False
    if branch:
        if guidance_file_path(repo_type, owner, repo, branch, subfolder).is_file():
            return True
        from api.job_model import normalize_subfolder
        if not normalize_subfolder(subfolder):
            return guidance_file_path(repo_type, owner, repo).is_file()
        return False
    # branch=None: pass subfolder so a subfolder-without-branch raises (caught
    # by the caller) rather than silently checking the legacy file.
    return guidance_file_path(repo_type, owner, repo, None, subfolder).is_file()


def write_guidance_file(
    repo_type: str, owner: str, repo: str, text: str,
    branch: Optional[str] = None, subfolder: str = "",
) -> Path:
    """Write guidance text to the identity path (when `branch` is given) or the
    LEGACY repo-level path (when not). Creates the dir.

    The new `branch`/`subfolder` params are TRAILING and optional, so existing
    positional callers `write_guidance_file(type, owner, repo, text)` keep
    writing to the legacy path → byte-identical to pre-change behavior.
    """
    if len(text.encode("utf-8")) > MAX_GUIDANCE_BYTES:
        raise ValueError(f"Guidance exceeds {MAX_GUIDANCE_BYTES} bytes")
    path = guidance_file_path(repo_type, owner, repo, branch, subfolder)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def resolve_guidance(
    custom_guidance: Optional[str],
    repo_type: Optional[str],
    owner: Optional[str],
    repo: Optional[str],
    branch: Optional[str] = None,
    subfolder: str = "",
) -> str:
    """Apply precedence: UI override wins, else stored file (identity-keyed when
    `branch` is given, with the whole-repo legacy fallback), else empty."""
    if custom_guidance is not None and custom_guidance.strip():
        return custom_guidance
    if repo_type and owner and repo:
        return read_guidance_file(repo_type, owner, repo, branch, subfolder)
    return ""


def append_guidance(prompt: str, guidance: Optional[str]) -> str:
    """Append guidance as a trailing section to an LLM prompt. No-op if empty."""
    if not guidance or not guidance.strip():
        return prompt
    return (
        f"{prompt}\n\n---\n\n"
        f"## Repository-specific guidance\n\n"
        f"The user maintains the following guidance for this repository. "
        f"Apply the parts relevant to the current task. "
        f"This guidance overrides framing and emphasis, not facts — if source "
        f"code contradicts it, trust the source.\n\n"
        f"{guidance.strip()}\n"
    )
