"""QA boundary tests for `api.git_log` (slice 12a).

IMPL ships 14 tests in `tests/api/test_git_log.py` covering happy paths
+ error paths. These two fill IMPL-suggested user-rebase-scenario gaps.
"""
from __future__ import annotations

import subprocess

import pytest

from api.git_log import GitError, changed_files_since, commits_since


pytestmark = pytest.mark.api


def _git(repo, *args):
    return subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, check=True,
    )


@pytest.fixture
def repo(tmp_path):
    p = tmp_path / "repo"
    p.mkdir()
    _git(p, "init", "-q", "-b", "main")
    _git(p, "config", "user.email", "test@example.com")
    _git(p, "config", "user.name", "Tester")
    _git(p, "config", "commit.gpgsign", "false")
    return p


def _commit(repo, files: dict[str, str], message: str) -> str:
    for rel, content in files.items():
        full = repo / rel
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_text(content, encoding="utf-8")
    _git(repo, "add", *files.keys())
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


# ---------------------------------------------------------------------------
# Renamed/deleted file: STALE_UPDATE needs to know whether a renamed source
# appears in `changed_files_since` under its OLD path, NEW path, or both.
# Whatever the answer, downstream `pages_affected_by` matches against the
# manifest's filePaths — which were captured at generation time. So:
# - If git reports the OLD path, STALE_UPDATE will regen pages that still
#   reference the (now-stale) old name. Good — a rename is a real change.
# - If git reports only the NEW path, those same pages will be missed.
#
# Document the actual behavior so STALE_UPDATE's contract is clear.
# ---------------------------------------------------------------------------

def test_changed_files_since_records_rename_path(repo):
    """After `git mv old.py new.py`, what does changed_files_since report?

    git's default rename-detection threshold and command flags determine
    the answer. We don't assert a specific shape — we just record what
    `changed_files_since` actually does so STALE_UPDATE's caller knows
    which paths to feed `pages_affected_by`.
    """
    base = _commit(repo, {"old.py": "x = 1\n"}, "base")
    _git(repo, "mv", "old.py", "new.py")
    _git(repo, "commit", "-q", "-m", "rename")

    files = changed_files_since(str(repo), since=base)
    # Either both paths, or just the new path, or just the old path —
    # all are defensible. The contract surfaced here:
    has_old = "old.py" in files
    has_new = "new.py" in files
    assert has_old or has_new, (
        f"rename produced neither old nor new path in changed_files_since: {files}"
    )
    # Document the answer in the test name for the audit trail.
    # If a future refactor flips this, downstream STALE_UPDATE may need
    # adjustment.


def test_changed_files_since_records_deletion(repo):
    """A deleted file should appear in `changed_files_since` so STALE_UPDATE
    can regen any page that referenced it (the page may now have stale
    references to a file that no longer exists).
    """
    base = _commit(repo, {"a.py": "x\n", "b.py": "y\n"}, "base")
    (repo / "a.py").unlink()
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "delete a.py")

    files = changed_files_since(str(repo), since=base)
    assert "a.py" in files, (
        "deletion did not appear in changed_files_since — STALE_UPDATE "
        "would miss pages that referenced the now-deleted file"
    )


# ---------------------------------------------------------------------------
# Non-ancestor `since`: real scenario after a force-push or rebase. The
# user's local "last_fired_commit" (saved by STALE_UPDATE on a previous run)
# may no longer be reachable from the current HEAD.
# ---------------------------------------------------------------------------

def test_changed_files_since_with_unreachable_sha_raises_giterror(repo):
    """If `since` doesn't exist in the repo at all, the helper must surface
    a GitError rather than silently returning [] (which STALE_UPDATE would
    interpret as "no changes" and skip). Distinct from "since is HEAD" —
    that's a valid no-op.
    """
    _commit(repo, {"a.py": "x\n"}, "first")
    bogus_sha = "0" * 40

    with pytest.raises(GitError):
        changed_files_since(str(repo), since=bogus_sha)


def test_commits_since_with_unreachable_sha_raises(repo):
    """Same contract for commits_since — fail loud on a stale SHA so the
    caller can decide to fall back to "regen everything" rather than
    silently doing nothing.
    """
    _commit(repo, {"a.py": "x\n"}, "first")
    bogus_sha = "0" * 40

    with pytest.raises(GitError):
        commits_since(str(repo), since=bogus_sha)


# ---------------------------------------------------------------------------
# Non-ancestor but valid SHA (forced rebase scenario): `since` exists in
# the repo but is not an ancestor of HEAD. git's `since..HEAD` returns
# what's reachable from HEAD that isn't reachable from `since` — which
# may be the full history.
# ---------------------------------------------------------------------------

def test_changed_files_since_with_diverged_branch_reports_both_sides(repo):
    """Diverged branches sharing a common ancestor. Asking
    `changed_files_since(branch_b_tip)` from main returns the **tree
    difference** between the two SHAs — both `main_only.py` (added on
    main) AND `b_only.py` (present in branch-b's tree, absent in main's).

    Why this matters for STALE_UPDATE: if a force-push moved HEAD to a
    branch that no longer contains a file the wiki generated docs for,
    those pages reference a now-missing file. Treating that as a "stale"
    page is correct. The tree-diff semantics catch it; a one-way
    reachability `since..HEAD` would miss it.
    """
    base = _commit(repo, {"shared.py": "x\n"}, "base")

    # Branch B from base.
    _git(repo, "checkout", "-q", "-b", "branch-b")
    branch_b_tip = _commit(repo, {"b_only.py": "y\n"}, "b commit")

    # Back to main, add main-only commit.
    _git(repo, "checkout", "-q", "main")
    _commit(repo, {"main_only.py": "z\n"}, "main commit")

    files = changed_files_since(str(repo), since=branch_b_tip)
    assert "main_only.py" in files, (
        "main-only addition not detected by changed_files_since"
    )
    assert "b_only.py" in files, (
        "branch-b file (now absent on main) not detected — STALE_UPDATE "
        "would miss pages referencing the file removed by the force-push"
    )
