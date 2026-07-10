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
import os
import subprocess
from dataclasses import dataclass
from enum import Enum
from typing import Optional


logger = logging.getLogger(__name__)


class GitError(RuntimeError):
    """Raised when `git` exits non-zero or isn't on PATH."""


class PullStatus(str, Enum):
    """Outcome of a best-effort `pull`.

    The caller needs to distinguish "remote contacted, local HEAD is
    authoritative" from "couldn't reach the remote at all" — otherwise a
    network failure that leaves HEAD frozen is indistinguishable from a
    genuine "no new commits" and gets silently reported as up-to-date.
    """

    OK = "ok"            # remote contacted; ff'd or already current → HEAD authoritative
    SKIPPED = "skipped"  # no remote / diverged / dirty tree — not a transport failure
    FAILED = "failed"    # network / timeout — remote NOT contacted; HEAD may be stale
    AUTH_OR_PERMISSION = "auth_or_permission"  # credential rejected / access denied —
                         # the stored token is likely expired, revoked, or
                         # under-scoped. Same staleness caveat as FAILED
                         # (danger zone D1: every FAILED consumer must treat
                         # this the same way for the false-up-to-date guard).


# Substrings (lowercased stderr) that mean "couldn't fast-forward, but the
# remote was reachable and this is an expected local condition" → SKIPPED.
# Anything not matched here is treated as FAILED so transport/auth problems
# surface rather than being swallowed.
_BENIGN_PULL_MARKERS = (
    "no such remote",
    "does not appear to be a git repository",
    "couldn't find remote ref",
    "no remote repository specified",
    "not possible to fast-forward",   # diverged
    "have diverged",
    "would be overwritten",           # dirty working tree
    "local changes",
    "unstaged changes",
    "unmerged files",
    "there is no tracking information",
    "no candidates for merging",
)


# Contextually-unambiguous credential-failure markers (token-expiry design
# section 2 / codex: NO bare status codes — a 401/403 substring can come from a
# proxy, SSO page, or rate limiter).
_AUTH_PULL_MARKERS = (
    "authentication failed",
    "http basic: access denied",
    "invalid username or password",
    "could not read username",
    "support for password authentication was removed",
    # GitLab: authenticated principal lacking repository permission (a PAT
    # below read_repository scope, or project membership revoked).
    # Unambiguous permission phrasing — safe unconditionally.
    "not allowed to download code",
)
# Providers mask private repos as 404 for a rejected credential; only treat
# it as an auth signal when we actually SUPPLIED a token (a public clone
# with no token hitting a truly-missing repo must stay SKIPPED via the
# benign list). GitHub's shape is "repository not found"; GitLab's masked
# shape is "The project you were looking for could not be found or you
# don't have permission to view it." — the fatal line puts the URL between
# "repository" and "not found", so the GitHub marker never matches it
# (provider-diff review A3, confirmed by three independent reviews; this is
# the primary self-hosted-GitLab reminder path).
_AUTH_IF_TOKEN_MARKERS = (
    "repository not found",
    "could not be found or you don't have permission",
)


def _classify_pull_failure(stderr: str, *, had_token: bool = False) -> "PullStatus":
    s = (stderr or "").lower()
    if any(m in s for m in _AUTH_PULL_MARKERS):
        return PullStatus.AUTH_OR_PERMISSION
    if had_token and any(m in s for m in _AUTH_IF_TOKEN_MARKERS):
        return PullStatus.AUTH_OR_PERMISSION
    if any(m in s for m in _BENIGN_PULL_MARKERS):
        return PullStatus.SKIPPED
    return PullStatus.FAILED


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


def repo_toplevel(repo_path: str) -> str:
    """Return the git checkout root (where `.git` lives), resolved from any
    subdirectory of the work tree.

    Subfolder-scoped wikis run analysis at `scope_root = clone_root/subfolder`
    but git-metadata operations (pull, HEAD, branch-drift) must run at the
    `clone_root`. `repo_path` (params.local_path) is AMBIGUOUS — it is the
    clone root for a local onboard but the scope root for a remote one
    (`_enrich_scheduled_params` fills it from `init.repo_path = scope_root`).
    `git rev-parse --show-toplevel` resolves the clone root unambiguously
    regardless of which one we were handed. For a whole-repo wiki repo_path is
    already the clone root, so this is a byte-identical no-op."""
    return _run_git(repo_path, "rev-parse", "--show-toplevel").strip()


def is_git_repo(repo_path: str) -> bool:
    """True if `repo_path` is inside a git work tree."""
    try:
        out = _run_git(repo_path, "rev-parse", "--is-inside-work-tree").strip()
    except GitError:
        return False
    return out == "true"


def _pull_timeout_default() -> int:
    """Env-tunable pull timeout. The old fixed 30s guaranteed failure on
    large catch-up fetches (live finding 2026-07-03: a shallow large-repo
    clone owed a ~982k-object pack at ~6 MiB/s ≈ 3-5 min; every scheduled
    stale-update pull died at 30s and was mislabeled network/auth)."""
    try:
        return int(os.environ.get("PRELUDE_GIT_PULL_TIMEOUT_SECONDS", "300"))
    except ValueError:
        return 300


def pull(
    repo_path: str,
    *,
    token: Optional[str] = None,
    repo_type: str = "github",
    timeout: Optional[int] = None,
) -> PullStatus:
    """Attempt `git pull --ff-only` in repo_path. Best-effort, never raises.

    Returns a `PullStatus`:
      - OK       — pull succeeded (fast-forwarded or already current).
      - SKIPPED  — no remote / diverged / dirty tree (remote was reachable,
                   just nothing to fast-forward). Treat local HEAD as current.
      - FAILED   — network / auth / timeout. The remote was NOT contacted, so
                   the local HEAD may be stale — callers must NOT treat
                   "HEAD == baseline" as proof the wiki is up to date.

    The subprocess runs in its own session (`start_new_session=True`) and is
    killed by process group on timeout. A plain `subprocess.run(timeout=...)`
    only kills the direct `git` child; a hung grandchild (git-remote-https or
    a credential helper) keeps the captured pipe open and `communicate()`
    blocks far past the timeout — observed dragging a 30s cap to ~15 min in a
    live run. Killing the group bounds the wall-clock to `timeout`.

    For private repos pass `token` + `repo_type`. After the T2 fix the
    clone's `.git/config` no longer carries credentials, so the pull injects
    them ephemerally via an inline credential helper that reads creds from the
    subprocess env (never on argv, never persisted). See
    `api.git_auth.credential_env`.
    """
    import os
    import signal
    from api.git_auth import credential_env

    if timeout is None:
        timeout = _pull_timeout_default()
    auth_args, auth_env = credential_env(token, repo_type)
    env = {**os.environ, **auth_env} if auth_env else None
    try:
        proc = subprocess.Popen(
            ["git", *auth_args, "pull", "--ff-only"],
            cwd=repo_path,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
            start_new_session=True,
        )
    except (OSError, ValueError):
        return PullStatus.FAILED

    try:
        _out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass
        try:
            proc.communicate(timeout=5)
        except Exception:
            pass
        return PullStatus.FAILED

    if proc.returncode == 0:
        return PullStatus.OK
    return _classify_pull_failure(err, had_token=bool(token))


def changed_files_since(
    repo_path: str, since: str, *, include_added: bool = True,
) -> list[str]:
    """Return CWD-relative paths that differ between `since` and HEAD.

    Uses `git diff --name-only --relative`. When `include_added=True`
    (default), new files are included; when False, only modified or deleted
    files are returned.

    `--relative` makes the output relative to `repo_path` (the cwd) and
    **filters to files under it**:
      - At the clone root (whole-repo wiki) `--relative` is a no-op — paths
        are already repo-root-relative and all files are returned (byte-
        identical to before this flag).
      - At `scope_root = clone_root/subfolder` (a scoped wiki) it returns
        ONLY files changed under the subfolder, with the subfolder prefix
        stripped — i.e. scope-relative paths, matching the scope-rooted
        manifest's module-relative sources (`_sources_to_repo_relative`)
        and the `f.startswith(f"{mod}/")` module fallback in the handler.

    Empty list if `since` equals HEAD (nothing to diff).
    """
    if not since:
        raise ValueError("changed_files_since requires a non-empty `since`")
    args = ["diff", "--name-only", "--relative"]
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
    collapses the noise to the meaningful changelog (live 7.6 example:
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
    # `--relative`: pathspecs and diff-header paths are CWD-relative. At a
    # scope_root the `files` are scope-relative (from changed_files_since /
    # _sources_to_repo_relative), so they resolve correctly and the headers
    # match. At the clone root it is a no-op (paths already repo-root-relative,
    # all files reachable) — whole-repo diffs are byte-identical.
    args = ["diff", "--no-color", "--relative", f"{since}..HEAD", "--", *files]
    raw = _run_git(repo_path, *args)
    if len(raw) > max_chars:
        return (
            raw[:max_chars]
            + f"\n[... truncated; full diff was {len(raw)} chars]\n"
        )
    return raw


# ---------------------------------------------------------------------------
# Reading source AT a specific commit (for conflict reconciliation).
# Reporter-provided paths are UNTRUSTED — validated to be repo-relative and
# unable to escape the repo. See docs/CONFLICT_FEEDBACK_DESIGN.md.
# ---------------------------------------------------------------------------

def _safe_repo_relpath(path: Optional[str]) -> Optional[str]:
    """Return a normalized repo-relative forward-slash path, or None if the
    path is unsafe: absolute, Windows-drive-qualified, contains a backslash or
    NUL, or has an empty / '.' / '..' segment (so it cannot escape the repo)."""
    if not path or not isinstance(path, str):
        return None
    if "\x00" in path or "\\" in path:
        return None
    # ACCEPT (pre-existing traversal safety, unchanged by P6): .strip() trims the
    # whole path's leading/trailing whitespace before segment validation. A
    # subfolder prefix added by the conflict path (`<subfolder>/<cpath>`) is the
    # stored CANONICAL subfolder (whitespace-leading names are non-canonical and
    # rejected upstream at onboarding by normalize_subfolder), so this does not
    # weaken the escape check for scoped reads.
    p = path.strip()
    if not p or p.startswith("/"):
        return None
    if len(p) >= 2 and p[1] == ":":          # Windows drive (e.g. C:\...)
        return None
    segs = p.split("/")
    if any(s in ("", ".", "..") for s in segs):
        return None
    return p


def citation_path(source_ref: Optional[str]) -> Optional[str]:
    """Extract a safe repo-relative file path from a reporter citation such as
    'src/A.java:53', 'src/A.java#L53', or 'src/A.java (line 53)'. Returns the
    validated path or None. Reporter input is untrusted."""
    if not source_ref:
        return None
    ref = source_ref.strip()
    for sep in (" (", "#"):
        idx = ref.find(sep)
        if idx > 0:
            ref = ref[:idx]
            break
    # Strip a trailing ':<line>' only when it really is a line locator.
    idx = ref.rfind(":")
    if idx > 0 and ref[idx + 1:].strip()[:1].isdigit():
        ref = ref[:idx]
    return _safe_repo_relpath(ref.strip())


def read_file_at_commit(
    repo_path: str, commit: str, rel_path: Optional[str], *,
    max_bytes: int = 200_000,
) -> Optional[str]:
    """Return the content of `rel_path` at `commit` via `git show`, or None.

    Best-effort and NEVER raises — returns None when the path is unsafe, the
    file/commit is absent (shallow/pruned clone, path not present at that
    commit), or git fails. Output is truncated to `max_bytes` with an explicit
    marker. The reporter path is validated repo-relative first.
    """
    safe = _safe_repo_relpath(rel_path)
    if not safe or not commit:
        return None
    try:
        result = subprocess.run(
            ["git", "-C", repo_path, "show", "--textconv", "--no-ext-diff",
             f"{commit}:{safe}"],
            capture_output=True, text=True, timeout=20, check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return None
    if result.returncode != 0:
        return None
    out = result.stdout
    if len(out) > max_bytes:
        out = out[:max_bytes] + f"\n[... truncated; full was {len(out)} bytes]\n"
    return out


def resolve_basenames_at_commit(
    repo_path: str, commit: str, basenames,
) -> dict:
    """Map each bare filename in `basenames` to its UNIQUE repo-relative path
    at `commit`, via one `git ls-tree -r`. A basename with zero or more than
    one match is OMITTED (ambiguous → not safely repairable). Best-effort:
    never raises; returns {} on any git failure.
    """
    wanted = {b for b in basenames if b}
    if not wanted or not commit:
        return {}
    try:
        result = subprocess.run(
            ["git", "-C", repo_path, "ls-tree", "-r", "--name-only", commit],
            capture_output=True, text=True, timeout=20, check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return {}
    if result.returncode != 0:
        return {}
    matches: dict = {}
    ambiguous: set = set()
    for line in result.stdout.splitlines():
        b = line.rsplit("/", 1)[-1]
        if b not in wanted or b in ambiguous:
            continue
        if b in matches:
            del matches[b]          # second sighting → ambiguous, drop
            ambiguous.add(b)
        else:
            matches[b] = line
    return matches
