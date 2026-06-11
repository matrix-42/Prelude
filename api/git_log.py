"""Read-only git helpers used by `STALE_UPDATE`.

All functions shell out to `git` via subprocess. They're synchronous —
the caller is expected to wrap in `asyncio.to_thread` if it needs to
yield to the event loop. None of these write or mutate the repo.

Conventions:
- `repo_path` is the working tree root (absolute or relative).
- `since` is any git revision spec (commit SHA, tag, branch). When
  unset/None, callers default to the wiki's first generation commit
  recorded in the manifest, but that resolution lives in the caller,
  not here.
- File paths in the return values are relative to repo root —
  matches `manifest.json` `filePaths` so `pages_affected_by` can
  intersect the two without normalisation.
"""
from __future__ import annotations

import logging
import subprocess
from dataclasses import dataclass
from typing import Optional


logger = logging.getLogger(__name__)


class GitError(RuntimeError):
    """Raised when `git` exits non-zero or isn't on PATH."""


@dataclass
class CommitRecord:
    sha: str
    short_sha: str
    author: str
    date: str        # ISO 8601
    subject: str     # first line of message


def _run_git(repo_path: str, *args: str, timeout: int = 30) -> str:
    """Run `git <args>` in `repo_path`, return stdout. Raise GitError on non-zero."""
    try:
        result = subprocess.run(
            ["git", *args],
            cwd=repo_path,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError as e:
        raise GitError("`git` binary not found on PATH") from e
    except subprocess.TimeoutExpired as e:
        raise GitError(f"`git {' '.join(args)}` timed out after {timeout}s") from e

    if result.returncode != 0:
        stderr = (result.stderr or "").strip()
        raise GitError(
            f"`git {' '.join(args)}` exited {result.returncode}: {stderr or '<no stderr>'}"
        )
    return result.stdout


def head_sha(repo_path: str) -> str:
    """Current HEAD commit SHA."""
    return _run_git(repo_path, "rev-parse", "HEAD").strip()


def is_git_repo(repo_path: str) -> bool:
    """True if `repo_path` is inside a git work tree."""
    try:
        out = _run_git(repo_path, "rev-parse", "--is-inside-work-tree").strip()
    except GitError:
        return False
    return out == "true"


def pull(
    repo_path: str,
    *,
    token: Optional[str] = None,
    repo_type: str = "github",
) -> bool:
    """Attempt `git pull --ff-only` in repo_path. Returns True on success.

    Best-effort: no remote, dirty tree, diverged branch, or network failure
    all return False without raising.

    For private repos pass `token` + `repo_type`. After the T2 fix the
    clone's `.git/config` no longer carries credentials, so the pull must
    inject them ephemerally for each call — via an inline credential
    helper that reads creds from the subprocess env (never on argv, never
    persisted to disk). See `api.git_auth.credential_env`.
    """
    import os
    from api.git_auth import credential_env
    try:
        auth_args, auth_env = credential_env(token, repo_type)
        env = {**os.environ, **auth_env} if auth_env else None
        result = subprocess.run(
            ["git", *auth_args, "pull", "--ff-only"],
            cwd=repo_path, capture_output=True, text=True, timeout=30,
            env=env,
        )
        return result.returncode == 0
    except Exception:
        return False


def changed_files_since(
    repo_path: str, since: str, *, include_added: bool = True,
) -> list[str]:
    """Return repo-relative paths that differ between `since` and HEAD.

    Uses `git diff --name-only`. When `include_added=True` (default),
    new files are included; when False, only modified or deleted files
    are returned.

    Empty list if `since` equals HEAD (nothing to diff).
    """
    if not since:
        raise ValueError("changed_files_since requires a non-empty `since`")
    args = ["diff", "--name-only"]
    if not include_added:
        args.extend(["--diff-filter=MD"])
    args.extend([f"{since}..HEAD"])
    raw = _run_git(repo_path, *args)
    return [line for line in raw.splitlines() if line.strip()]


def commits_since(
    repo_path: str, since: str, *, limit: Optional[int] = None,
    first_parent: bool = False,
) -> list[CommitRecord]:
    """Commits between `since` (exclusive) and HEAD (inclusive), oldest first.

    Returns an empty list when `since` equals HEAD.

    `limit` caps the result count when set; the list is truncated from
    the *newest* end so callers can still see the most recent commits
    even when a long-tail of history exists.

    `first_parent=True` walks only the mainline (`git log --first-parent`):
    merge commits and direct pushes on the branch, hiding the individual
    commits inside merged feature branches. On merge-based repos this
    collapses the noise to the meaningful changelog (e.g. FortiNAC 7.6:
    73k reachable commits → 202 mainline merges for the same window).
    """
    if not since:
        raise ValueError("commits_since requires a non-empty `since`")
    # Use a custom format with NUL separators between commits and unit
    # separators between fields so embedded newlines in subjects don't
    # break parsing.
    SEP = "\x1f"      # field separator
    REC = "\x1e"      # record separator
    fmt = f"%H{SEP}%h{SEP}%an{SEP}%aI{SEP}%s{REC}"
    args = ["log", "--reverse", f"--format={fmt}"]
    if first_parent:
        args.append("--first-parent")
    args.append(f"{since}..HEAD")
    raw = _run_git(repo_path, *args)
    out: list[CommitRecord] = []
    for chunk in raw.split(REC):
        chunk = chunk.strip("\n")
        if not chunk:
            continue
        parts = chunk.split(SEP)
        if len(parts) != 5:
            continue
        sha, short, author, date, subject = parts
        out.append(CommitRecord(
            sha=sha, short_sha=short, author=author, date=date, subject=subject,
        ))
    if limit is not None and len(out) > limit:
        out = out[-limit:]
    return out


def diff_for_files(
    repo_path: str, since: str, files: list[str], *,
    max_chars: int = 200_000,
) -> str:
    """Unified diff between `since` and HEAD restricted to `files`.

    Uses `git diff --no-color`. Truncated to `max_chars` if the diff is
    huge — the trailing portion is replaced with a `[... truncated]`
    marker so the LLM sees the boundary explicitly.
    """
    if not since:
        raise ValueError("diff_for_files requires a non-empty `since`")
    if not files:
        return ""
    args = ["diff", "--no-color", f"{since}..HEAD", "--", *files]
    raw = _run_git(repo_path, *args)
    if len(raw) > max_chars:
        return (
            raw[:max_chars]
            + f"\n[... truncated; full diff was {len(raw)} chars]\n"
        )
    return raw
