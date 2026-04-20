"""
Capture lightweight git metadata for a local repository, for display on the
generated wiki ("context"). Soft mode: a dirty working tree does not block
generation; it just gets flagged.

All fields are optional — if the path isn't a git repo, or any git call fails,
the corresponding field is None. The caller should treat `git_info is None`
as "not a git repo" and handle all individual fields as nullable.
"""
from __future__ import annotations

import datetime as _dt
import logging
import os
import subprocess
from typing import Optional, Dict, Any

logger = logging.getLogger(__name__)

_GIT_TIMEOUT = 10  # seconds — git calls should be fast; don't block generation on a slow repo


def _git(args: list[str], cwd: str) -> Optional[str]:
    """Run `git <args>` in cwd, return stripped stdout or None on any failure."""
    try:
        r = subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT,
        )
        if r.returncode != 0:
            return None
        return r.stdout.strip()
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError) as e:
        logger.debug(f"git {args[0] if args else '?'} failed in {cwd}: {e}")
        return None


def capture_git_info(local_path: str, generator_version: str = "prelude-1.0.0") -> Optional[Dict[str, Any]]:
    """Return a dict of git metadata for the repo at `local_path`, or None if
    it isn't a git repo. Any individual field may be None if its specific
    git call fails.
    """
    if not local_path or not os.path.isdir(local_path):
        return None

    # Is this a git repo?
    inside = _git(["rev-parse", "--is-inside-work-tree"], local_path)
    if inside != "true":
        return None

    # Parse `git log -1` in one call for atomicity
    pretty = _git(
        ["log", "-1", "--format=%H%n%h%n%an%n%aI%n%s"],
        local_path,
    )
    commit_sha = commit_short = commit_author = commit_date = commit_subject = None
    if pretty:
        lines = pretty.splitlines()
        if len(lines) >= 5:
            commit_sha, commit_short, commit_author, commit_date, commit_subject = (
                lines[0], lines[1], lines[2], lines[3], "\n".join(lines[4:])
            )

    branch = _git(["rev-parse", "--abbrev-ref", "HEAD"], local_path)
    if branch == "HEAD":
        branch = None  # detached

    # Dirty = any staged, unstaged, or untracked changes
    status = _git(["status", "--porcelain"], local_path)
    dirty = bool(status)  # empty = clean, non-empty = dirty

    # Remote URL (first remote, usually `origin`). Optional.
    remote_url = _git(["config", "--get", "remote.origin.url"], local_path)

    return {
        "branch": branch,
        "commit_sha": commit_sha,
        "commit_short": commit_short,
        "commit_subject": commit_subject,
        "commit_author": commit_author,
        "commit_date": commit_date,
        "dirty": dirty,
        "remote_url": remote_url,
        "generated_at": _dt.datetime.now(_dt.timezone.utc).astimezone().isoformat(timespec="seconds"),
        "generator_version": generator_version,
    }
