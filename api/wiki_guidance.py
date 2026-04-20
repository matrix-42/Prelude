"""
wiki_guidance.py — User-authored guidance for wiki generation.

One markdown file per repo identity, stored *outside* the source tree at
`~/.prelude/guidance/<repo_type>__<owner>__<repo>.md`. The entire file is
appended to every LLM prompt during generation so every phase sees the same
repo-specific hints.

Why outside the source tree:
- Source repos stay clean (no .prelude/ dir to commit by accident).
- Guidance is about the *repo identity*, not any particular on-disk clone,
  so it travels with `owner/repo/type` rather than a local path.
- Lives next to `~/.prelude/wikicache/` and survives repo deletions/moves.

Precedence:
    effective_guidance = request.custom_guidance              # UI override
                     ?? read_guidance_file(type, owner, repo)  # stored baseline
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
    return Path(os.path.expanduser("~/.prelude/guidance"))


def guidance_file_path(repo_type: str, owner: str, repo: str) -> Path:
    key = f"{_sanitize(repo_type)}__{_sanitize(owner)}__{_sanitize(repo)}.md"
    return guidance_root() / key


def read_guidance_file(repo_type: str, owner: str, repo: str) -> str:
    """Return the stored guidance for this repo identity, or '' if absent."""
    if not (repo_type and owner and repo):
        return ""
    path = guidance_file_path(repo_type, owner, repo)
    try:
        if not path.is_file():
            return ""
        text = path.read_text(encoding="utf-8")
        if len(text.encode("utf-8")) > MAX_GUIDANCE_BYTES:
            logger.warning(
                f"Guidance file {path} exceeds {MAX_GUIDANCE_BYTES} bytes; truncating"
            )
            text = text.encode("utf-8")[:MAX_GUIDANCE_BYTES].decode("utf-8", errors="ignore")
        return text
    except Exception as e:
        logger.warning(f"Failed to read guidance file {path}: {e}")
        return ""


def write_guidance_file(repo_type: str, owner: str, repo: str, text: str) -> Path:
    """Write guidance text to the canonical location. Creates the dir."""
    if len(text.encode("utf-8")) > MAX_GUIDANCE_BYTES:
        raise ValueError(f"Guidance exceeds {MAX_GUIDANCE_BYTES} bytes")
    path = guidance_file_path(repo_type, owner, repo)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def resolve_guidance(
    custom_guidance: Optional[str],
    repo_type: Optional[str],
    owner: Optional[str],
    repo: Optional[str],
) -> str:
    """Apply precedence: UI override wins, else stored file, else empty."""
    if custom_guidance is not None and custom_guidance.strip():
        return custom_guidance
    if repo_type and owner and repo:
        return read_guidance_file(repo_type, owner, repo)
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
