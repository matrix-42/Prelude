"""
wiki_fetch.py — git-repo fetching for non-local repo_types.

Adapted from prelude-backup-20260416/api/data_pipeline.py:download_repo,
trimmed to only the clone path (no per-file API helpers, no RAG plumbing).

Consumers:

    from api.wiki_fetch import ensure_repo_local
    repo_dir = ensure_repo_local(
        repo_url="https://github.com/owner/repo.git",
        repo_type="github",
        owner="owner",
        repo="repo",
        access_token=optional_token,
    )
    # repo_dir is now a checked-out directory ready for fetch_local_repo_structure().

Conventions:
- Clones live under ~/.prelude/clones/<repo_type>__<owner>__<repo>/
- Shallow clone (--depth 1 --single-branch). Resumable runs reuse the
  existing checkout silently; pass refresh=True to re-clone.
- Tokens are URL-encoded into the clone URL per provider convention
  (github / gitlab / bitbucket); never logged.
- Subprocess errors have any token strings scrubbed before re-raising.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
from pathlib import Path
from typing import Optional
from urllib.parse import quote, urlparse, urlunparse

logger = logging.getLogger(__name__)


SUPPORTED_REPO_TYPES = ("github", "gitlab", "bitbucket")


def _clone_root() -> Path:
    return Path.home() / ".prelude" / "clones"


def clone_dir_for(repo_type: str, owner: str, repo: str) -> Path:
    """Deterministic on-disk location for a cloned repo."""
    key = f"{repo_type}__{owner}__{repo}"
    return _clone_root() / key


def _build_authenticated_url(
    repo_url: str, repo_type: str, access_token: str
) -> str:
    """Embed a token into the clone URL per provider's convention.

    These exact patterns are what `git clone` accepts for HTTPS auth on
    each provider. Token is URL-encoded so '@' / '/' / etc. don't break
    the URL parser.
    """
    parsed = urlparse(repo_url)
    encoded = quote(access_token, safe="")
    if repo_type == "github":
        # https://<token>@<host>/owner/repo.git
        netloc = f"{encoded}@{parsed.netloc}"
    elif repo_type == "gitlab":
        # https://oauth2:<token>@<host>/owner/repo.git
        netloc = f"oauth2:{encoded}@{parsed.netloc}"
    elif repo_type == "bitbucket":
        # https://x-token-auth:<token>@<host>/owner/repo.git
        netloc = f"x-token-auth:{encoded}@{parsed.netloc}"
    else:
        # Should never reach here — caller already validated repo_type.
        return repo_url
    return urlunparse((parsed.scheme, netloc, parsed.path, "", "", ""))


def _scrub_token(message: str, access_token: Optional[str]) -> str:
    """Remove any literal or URL-encoded copy of access_token from message
    before logging or re-raising. Defense against token leakage in errors."""
    if not access_token:
        return message
    out = message.replace(access_token, "***TOKEN***")
    out = out.replace(quote(access_token, safe=""), "***TOKEN***")
    return out


def ensure_repo_local(
    repo_url: str,
    repo_type: str,
    owner: str,
    repo: str,
    access_token: Optional[str] = None,
    *,
    branch: Optional[str] = None,
    refresh: bool = False,
) -> Path:
    """Make sure a working checkout exists for (repo_type, owner, repo)
    and return its path. If a non-empty checkout already lives at the
    deterministic clone-dir, reuse it (idempotent — safe for resume).

    Raises ValueError on:
      - unsupported repo_type
      - missing/uninstallable git
      - clone failure (with token-scrubbed stderr)
    """
    if repo_type not in SUPPORTED_REPO_TYPES:
        raise ValueError(
            f"Unsupported repo_type: {repo_type!r}. "
            f"Use one of {SUPPORTED_REPO_TYPES} or pass repo_type='local' "
            "with a local_path."
        )
    if not repo_url:
        raise ValueError("repo_url is required for non-local repo_type")

    dest = clone_dir_for(repo_type, owner, repo)

    # Reuse existing checkout unless explicit refresh.
    if dest.exists() and any(dest.iterdir()):
        if refresh:
            logger.info(f"refresh=True; removing existing checkout at {dest}")
            shutil.rmtree(dest)
        else:
            logger.info(f"reusing existing checkout at {dest}")
            return dest

    # Verify git is on PATH before we make a mess.
    try:
        subprocess.run(
            ["git", "--version"], check=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
    except (subprocess.CalledProcessError, FileNotFoundError) as e:
        raise ValueError(f"git not available on PATH: {e}")

    dest.parent.mkdir(parents=True, exist_ok=True)

    clone_url = (
        _build_authenticated_url(repo_url, repo_type, access_token)
        if access_token else repo_url
    )

    log_url = repo_url  # never log the clone_url — it carries the token
    logger.info(f"cloning {log_url} → {dest}")
    try:
        clone_cmd = ["git", "clone", "--depth=1", "--single-branch"]
        if branch:
            clone_cmd += ["--branch", branch]
        clone_cmd += [clone_url, str(dest)]
        subprocess.run(
            clone_cmd,
            check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
    except subprocess.CalledProcessError as e:
        # Best-effort cleanup; don't propagate cleanup errors.
        if dest.exists():
            try:
                shutil.rmtree(dest)
            except OSError:
                pass
        stderr = e.stderr.decode("utf-8", errors="replace") if e.stderr else ""
        raise ValueError(
            f"git clone failed for {log_url}: "
            f"{_scrub_token(stderr.strip(), access_token)}"
        )

    logger.info(f"clone OK → {dest}")
    return dest
