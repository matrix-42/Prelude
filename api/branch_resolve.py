"""Canonical branch resolution for branch-as-identity (Phase 3 / D3).

Rule: when the user does not specify a branch at onboarding, the backend
resolves the repository's *actual* default branch ONCE and persists it.
Literal "main" is never assumed. If resolution fails, the operation
fails closed with a clear error — production UX never silently picks the
wrong branch.

Resolution sources (in order):
- Remote URL → `git ls-remote --symref <url> HEAD` (works pre-clone for
  HTTPS providers we support: github / gitlab / bitbucket).
- Local path → `git rev-parse --abbrev-ref HEAD` on the working tree.
"""
from __future__ import annotations

import logging
import os
import subprocess
from typing import Optional


logger = logging.getLogger(__name__)


class BranchResolutionError(RuntimeError):
    """Raised when the canonical default branch cannot be determined and
    the caller did not supply one explicitly. Surfaces as a 4xx to the
    user with a clear actionable message."""


def _ls_remote_symref_head(
    repo_url: str,
    token: Optional[str] = None,
    repo_type: str = "github",
    timeout: int = 15,
) -> Optional[str]:
    """`git ls-remote --symref <url> HEAD` parses the remote's HEAD
    symref to find the default branch *without cloning*. Returns the
    bare branch name (e.g. 'main', 'master', '7.6') or None on failure.

    If `token` is given the ephemeral credential-helper path
    (`api.git_auth.credential_env`) is used so the token never lands in
    the URL or .git/config (T2)."""
    if not repo_url:
        return None
    try:
        from api.git_auth import credential_env
        auth_args, auth_env = credential_env(token, repo_type)
        env = {**os.environ, **auth_env} if auth_env else None
        r = subprocess.run(
            ["git", *auth_args, "ls-remote", "--symref", repo_url, "HEAD"],
            capture_output=True, text=True, timeout=timeout, env=env,
        )
        if r.returncode != 0:
            logger.debug(
                f"ls-remote failed for {repo_url}: rc={r.returncode}, "
                f"stderr={r.stderr.strip()[:200]}"
            )
            return None
        # Output shape:
        #   ref: refs/heads/main\tHEAD
        #   <sha>\tHEAD
        for line in r.stdout.splitlines():
            if line.startswith("ref: "):
                parts = line[5:].split("\t", 1)
                ref = parts[0].strip()
                if ref.startswith("refs/heads/"):
                    return ref[len("refs/heads/"):]
        return None
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError) as e:
        logger.debug(f"ls-remote raised: {type(e).__name__}: {e}")
        return None


def _local_head_branch(local_path: str) -> Optional[str]:
    """Read the currently-checked-out branch of a local repo. Returns
    None on detached HEAD or any failure."""
    if not local_path or not os.path.isdir(local_path):
        return None
    try:
        r = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=local_path, capture_output=True, text=True, timeout=10,
        )
        if r.returncode != 0:
            return None
        b = r.stdout.strip()
        return None if (b in ("", "HEAD")) else b
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        return None


def _local_branch_exists(local_path: str, branch: str) -> bool:
    """`git show-ref --verify refs/heads/<branch>` returns 0 iff the
    branch exists locally. Used to fail-closed on explicit-branch
    requests that name a non-existent ref."""
    if not local_path or not os.path.isdir(local_path):
        return False
    try:
        r = subprocess.run(
            ["git", "show-ref", "--verify", "--quiet",
             f"refs/heads/{branch}"],
            cwd=local_path, capture_output=True, text=True, timeout=10,
        )
        return r.returncode == 0
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        return False


def _remote_branch_exists(
    repo_url: str, branch: str,
    token: Optional[str] = None, repo_type: str = "github",
    timeout: int = 15,
) -> bool:
    """`git ls-remote --heads <url> <branch>` returns the ref line if
    the branch exists; empty output means it doesn't. Used to
    fail-closed on explicit-branch requests for nonexistent remote
    branches."""
    if not repo_url or not branch:
        return False
    try:
        from api.git_auth import credential_env
        auth_args, auth_env = credential_env(token, repo_type)
        env = {**os.environ, **auth_env} if auth_env else None
        r = subprocess.run(
            ["git", *auth_args, "ls-remote", "--heads", repo_url, branch],
            capture_output=True, text=True, timeout=timeout, env=env,
        )
        if r.returncode != 0:
            return False
        # Output is "<sha>\trefs/heads/<branch>" when present, empty when not.
        for line in r.stdout.splitlines():
            if line.strip().endswith(f"refs/heads/{branch}"):
                return True
        return False
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        return False


def resolve_canonical_branch(
    *,
    requested_branch: Optional[str],
    repo_type: str,
    repo_url: Optional[str],
    local_path: Optional[str],
    token: Optional[str] = None,
) -> str:
    """Return the canonical branch name for the wiki's identity.

    - If `requested_branch` is provided (non-empty), validate that it
      EXISTS on the target git source (fail-closed on typos / drift /
      branch deleted between selection and submission) and return it.
    - Else for `repo_type == 'local'`, use the working tree's HEAD.
    - Else (remote), resolve `origin`'s HEAD via `git ls-remote --symref`.
    - On all-else-failed, raise `BranchResolutionError` (fail-closed —
      never silently default to 'main' / 'master').
    """
    if requested_branch and requested_branch.strip():
        b = requested_branch.strip()
        # Phase 4 (codex round 2): explicit branches are validated against
        # a reachable git source so a typo doesn't silently produce a
        # wiki under a nonexistent ref. Validation is best-effort:
        #   - If the git source is reachable AND the branch is present,
        #     we accept it.
        #   - If the git source is reachable AND the branch is missing,
        #     we fail closed (BranchResolutionError).
        #   - If the git source is unreachable (no local_path / no
        #     repo_url / unreadable dir), we cannot verify — accept the
        #     explicit branch as the caller's authoritative answer.
        # This keeps the security goal (catch typos against real repos)
        # without breaking pipelines that legitimately have no git
        # source in hand at this code path.
        if repo_type == "local":
            if local_path and os.path.isdir(os.path.join(local_path, ".git")):
                if _local_branch_exists(local_path, b):
                    return b
                raise BranchResolutionError(
                    f"Branch {b!r} does not exist in the local repo at "
                    f"{local_path!r}. Check the branch name."
                )
            # Local path missing or not a git repo — trust the caller.
            logger.debug(
                f"resolve_canonical_branch: accepting explicit local "
                f"branch {b!r} without validation (local_path={local_path!r} "
                "is not a git working tree)."
            )
            return b
        if repo_url:
            # Probe the remote first; on transport failure (offline, auth
            # error, timeout) we trust the explicit branch rather than
            # blocking the workflow. `_remote_branch_exists` returns
            # False both for "branch missing" and "could not reach", so
            # we use a dedicated "remote reachable?" pre-check.
            if _ls_remote_symref_head(
                repo_url, token=token, repo_type=repo_type,
            ) is not None:
                # Remote was reachable enough to read HEAD; check branch.
                if _remote_branch_exists(
                    repo_url, b, token=token, repo_type=repo_type,
                ):
                    return b
                raise BranchResolutionError(
                    f"Branch {b!r} does not exist on the remote at "
                    f"{repo_url!r}. Check the branch name (or token if "
                    "the remote is private)."
                )
            logger.debug(
                f"resolve_canonical_branch: accepting explicit remote "
                f"branch {b!r} without validation (remote {repo_url!r} "
                "is unreachable from this server)."
            )
            return b
        # No git source supplied AND an explicit branch — caller is
        # asserting the branch. We've already rejected blank branches
        # above; accept.
        return b

    if repo_type == "local":
        b = _local_head_branch(local_path or "")
        if b:
            return b
        raise BranchResolutionError(
            f"Could not resolve local branch (detached HEAD or not a git "
            f"repo) at {local_path!r}. Specify a branch explicitly."
        )

    if repo_url:
        b = _ls_remote_symref_head(repo_url, token=token, repo_type=repo_type)
        if b:
            return b

    raise BranchResolutionError(
        "Could not resolve the repository's default branch. "
        "Pass `branch` explicitly, or check repo_url / network / auth."
    )
