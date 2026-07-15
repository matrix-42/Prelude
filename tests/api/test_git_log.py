"""Tests for api.git_log.

Each test creates a tmp git repo (via subprocess) and exercises the
helper against it. Slow-ish (~50ms per test for the init + commits)
but deterministic.
"""
from __future__ import annotations

import os
import subprocess

import pytest

from api.git_log import (
    CommitRecord,
    GitError,
    changed_files_since,
    commits_since,
    diff_for_files,
    head_sha,
    is_git_repo,
)


pytestmark = pytest.mark.api


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

def _git(repo, *args):
    """Convenience wrapper. Asserts non-zero exit."""
    return subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, check=True,
    )


@pytest.fixture
def repo(tmp_path):
    """Initialised tmp git repo with deterministic author/committer."""
    p = tmp_path / "repo"
    p.mkdir()
    _git(p, "init", "-q", "-b", "main")
    _git(p, "config", "user.email", "test@example.com")
    _git(p, "config", "user.name", "Tester")
    _git(p, "config", "commit.gpgsign", "false")
    return p


def _write_and_commit(repo, files: dict[str, str], message: str) -> str:
    """Write `files` (path → content) into `repo` and commit them.
    Returns the commit SHA."""
    for rel, content in files.items():
        full = repo / rel
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_text(content, encoding="utf-8")
    _git(repo, "add", *files.keys())
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


# ---------------------------------------------------------------------------
# is_git_repo / head_sha
# ---------------------------------------------------------------------------

def test_is_git_repo_true_inside_repo(repo):
    assert is_git_repo(str(repo)) is True


def test_is_git_repo_false_outside_repo(tmp_path):
    plain = tmp_path / "not_a_repo"
    plain.mkdir()
    assert is_git_repo(str(plain)) is False


def test_head_sha_returns_40_chars(repo):
    _write_and_commit(repo, {"a.txt": "hi"}, "first")
    sha = head_sha(str(repo))
    assert len(sha) == 40
    assert all(c in "0123456789abcdef" for c in sha)


# ---------------------------------------------------------------------------
# changed_files_since
# ---------------------------------------------------------------------------

def test_changed_files_since_lists_added_and_modified(repo):
    base = _write_and_commit(repo, {
        "src/auth.py": "old\n", "src/db.py": "x\n",
    }, "base")
    _write_and_commit(repo, {
        "src/auth.py": "new\n", "src/added.py": "z\n",
    }, "second")
    out = changed_files_since(str(repo), since=base)
    assert set(out) == {"src/auth.py", "src/added.py"}


def test_changed_files_since_excludes_unchanged(repo):
    base = _write_and_commit(repo, {"a.py": "x\n", "b.py": "y\n"}, "base")
    _write_and_commit(repo, {"a.py": "z\n"}, "modify a only")
    out = changed_files_since(str(repo), since=base)
    assert out == ["a.py"]


def test_changed_files_since_empty_when_at_head(repo):
    sha = _write_and_commit(repo, {"a.py": "x\n"}, "only")
    assert changed_files_since(str(repo), since=sha) == []


def test_changed_files_since_excludes_added_when_filtered(repo):
    base = _write_and_commit(repo, {"a.py": "x\n"}, "base")
    _write_and_commit(repo, {"a.py": "y\n", "b.py": "new\n"}, "second")
    out = changed_files_since(str(repo), since=base, include_added=False)
    assert out == ["a.py"]


def test_changed_files_since_raises_on_empty_since(repo):
    with pytest.raises(ValueError):
        changed_files_since(str(repo), since="")


# ---------------------------------------------------------------------------
# commits_since
# ---------------------------------------------------------------------------

def test_commits_since_oldest_first(repo):
    base = _write_and_commit(repo, {"a": "1"}, "base")
    _write_and_commit(repo, {"a": "2"}, "second commit")
    _write_and_commit(repo, {"a": "3"}, "third commit")
    out = commits_since(str(repo), since=base)
    assert [c.subject for c in out] == ["second commit", "third commit"]


def test_commits_since_records_have_required_fields(repo):
    base = _write_and_commit(repo, {"a": "1"}, "base")
    _write_and_commit(repo, {"a": "2"}, "feat: nice change")
    out = commits_since(str(repo), since=base)
    assert len(out) == 1
    rec = out[0]
    assert isinstance(rec, CommitRecord)
    assert len(rec.sha) == 40
    assert len(rec.short_sha) >= 7
    assert rec.author == "Tester"
    assert "T" in rec.date  # ISO 8601
    assert rec.subject == "feat: nice change"


def test_commits_since_empty_when_at_head(repo):
    sha = _write_and_commit(repo, {"a": "1"}, "only")
    assert commits_since(str(repo), since=sha) == []


def test_commits_since_limit_keeps_most_recent(repo):
    base = _write_and_commit(repo, {"a": "base content"}, "base")
    for i in range(5):
        _write_and_commit(repo, {"a": f"content {i}"}, f"commit {i}")
    out = commits_since(str(repo), since=base, limit=2)
    assert [c.subject for c in out] == ["commit 3", "commit 4"]


# ---------------------------------------------------------------------------
# diff_for_files
# ---------------------------------------------------------------------------

def test_diff_for_files_returns_unified_diff(repo):
    base = _write_and_commit(repo, {"a.py": "old\n"}, "base")
    _write_and_commit(repo, {"a.py": "new\n"}, "change")
    out = diff_for_files(str(repo), since=base, files=["a.py"])
    assert "diff --git" in out
    assert "-old" in out
    assert "+new" in out


def test_diff_for_files_empty_files_returns_empty(repo):
    base = _write_and_commit(repo, {"a.py": "x\n"}, "base")
    _write_and_commit(repo, {"a.py": "y\n"}, "change")
    assert diff_for_files(str(repo), since=base, files=[]) == ""


def test_diff_for_files_truncates_huge_diffs(repo):
    base = _write_and_commit(repo, {"a.py": "x\n"}, "base")
    big = "\n".join(f"line {i}" for i in range(5000))
    _write_and_commit(repo, {"a.py": big + "\n"}, "huge change")
    out = diff_for_files(str(repo), since=base, files=["a.py"], max_chars=500)
    assert len(out) <= 500 + 200   # plus the truncation marker
    assert "truncated" in out


# ---------------------------------------------------------------------------
# Error handling
# ---------------------------------------------------------------------------

def test_head_sha_raises_in_non_repo(tmp_path):
    plain = tmp_path / "not"
    plain.mkdir()
    with pytest.raises(GitError):
        head_sha(str(plain))


def test_changed_files_since_raises_on_unknown_revision(repo):
    _write_and_commit(repo, {"a": "1"}, "init")
    with pytest.raises(GitError):
        changed_files_since(str(repo), since="not-a-sha-or-ref")


# ---------------------------------------------------------------------------
# pull()
# ---------------------------------------------------------------------------

from api.git_log import pull as git_pull  # noqa: E402
from api.git_log import PullStatus  # noqa: E402


pytestmark_unit = pytest.mark.unit


@pytest.fixture
def bare_origin(tmp_path):
    """A bare git repository acting as a remote origin."""
    origin = tmp_path / "origin.git"
    origin.mkdir()
    subprocess.run(
        ["git", "init", "--bare", "-q", "-b", "main"],
        cwd=origin, capture_output=True, text=True, check=True,
    )
    return origin


@pytest.fixture
def cloned_repo(tmp_path, bare_origin):
    """A clone of bare_origin with user config set up."""
    clone = tmp_path / "clone"
    subprocess.run(
        ["git", "clone", "-q", str(bare_origin), str(clone)],
        capture_output=True, text=True, check=True,
    )
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=clone, capture_output=True, text=True, check=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Tester"],
        cwd=clone, capture_output=True, text=True, check=True,
    )
    subprocess.run(
        ["git", "config", "commit.gpgsign", "false"],
        cwd=clone, capture_output=True, text=True, check=True,
    )
    return clone


def _commit_to_origin(origin, clone_dir, files: dict[str, str], message: str) -> str:
    """Commit files through the clone and push to bare origin. Returns SHA."""
    for rel, content in files.items():
        full = clone_dir / rel
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_text(content, encoding="utf-8")
    subprocess.run(
        ["git", "add"] + list(files.keys()),
        cwd=clone_dir, capture_output=True, text=True, check=True,
    )
    subprocess.run(
        ["git", "commit", "-q", "-m", message],
        cwd=clone_dir, capture_output=True, text=True, check=True,
    )
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=clone_dir, capture_output=True, text=True, check=True,
    ).stdout.strip()
    subprocess.run(
        ["git", "push", "-q", "origin", "main"],
        cwd=clone_dir, capture_output=True, text=True, check=True,
    )
    return sha


def test_pull_no_remote_returns_skipped(repo):
    """No remote configured — git pull fails, but it's a local condition, not a
    transport failure, so pull() returns SKIPPED (not FAILED)."""
    _write_and_commit(repo, {"a.txt": "x\n"}, "init")
    result = git_pull(str(repo))
    assert result == PullStatus.SKIPPED


def test_pull_ff_success_returns_ok(tmp_path, bare_origin, cloned_repo):
    """Clone B can fast-forward from origin after a new commit — pull() returns OK."""
    # First commit goes to origin via clone, then we reset clone to simulate being behind.
    _commit_to_origin(bare_origin, cloned_repo, {"a.txt": "first\n"}, "first commit")
    # Now create a *second* clone to push a new commit to origin from.
    pusher = tmp_path / "pusher"
    subprocess.run(
        ["git", "clone", "-q", str(bare_origin), str(pusher)],
        capture_output=True, text=True, check=True,
    )
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=pusher, capture_output=True, text=True, check=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Tester"],
        cwd=pusher, capture_output=True, text=True, check=True,
    )
    subprocess.run(
        ["git", "config", "commit.gpgsign", "false"],
        cwd=pusher, capture_output=True, text=True, check=True,
    )
    (pusher / "b.txt").write_text("new\n", encoding="utf-8")
    subprocess.run(
        ["git", "add", "b.txt"],
        cwd=pusher, capture_output=True, text=True, check=True,
    )
    subprocess.run(
        ["git", "commit", "-q", "-m", "second commit"],
        cwd=pusher, capture_output=True, text=True, check=True,
    )
    subprocess.run(
        ["git", "push", "-q", "origin", "main"],
        cwd=pusher, capture_output=True, text=True, check=True,
    )
    # cloned_repo is behind; fast-forward pull should succeed.
    result = git_pull(str(cloned_repo))
    assert result == PullStatus.OK


def test_pull_dirty_tree_returns_skipped(tmp_path, bare_origin, cloned_repo):
    """Uncommitted local changes prevent fast-forward pull — local condition, so
    pull() returns SKIPPED (not a transport FAILED)."""
    # Push one commit so origin has content.
    _commit_to_origin(bare_origin, cloned_repo, {"a.txt": "first\n"}, "first")
    # Push another commit from a second pusher.
    pusher = tmp_path / "pusher"
    subprocess.run(
        ["git", "clone", "-q", str(bare_origin), str(pusher)],
        capture_output=True, text=True, check=True,
    )
    subprocess.run(["git", "config", "user.email", "t@t.com"], cwd=pusher,
                   capture_output=True, text=True, check=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=pusher,
                   capture_output=True, text=True, check=True)
    subprocess.run(["git", "config", "commit.gpgsign", "false"], cwd=pusher,
                   capture_output=True, text=True, check=True)
    (pusher / "a.txt").write_text("changed\n", encoding="utf-8")
    subprocess.run(["git", "add", "a.txt"], cwd=pusher,
                   capture_output=True, text=True, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "remote change"], cwd=pusher,
                   capture_output=True, text=True, check=True)
    subprocess.run(["git", "push", "-q", "origin", "main"], cwd=pusher,
                   capture_output=True, text=True, check=True)
    # Make the clone dirty (same file, different content).
    (cloned_repo / "a.txt").write_text("local dirty change\n", encoding="utf-8")
    result = git_pull(str(cloned_repo))
    assert result == PullStatus.SKIPPED


@pytest.mark.slow  # ~8.4s: real git pull against an unreachable remote (time-bounded safety wait)
def test_pull_network_error_returns_failed_and_is_time_bounded(tmp_path):
    """A blackhole remote (RFC 5737 TEST-NET) makes the fetch hang. pull() must
    return FAILED *and* honour its timeout — this is the regression guard for
    the live bug where subprocess.run(timeout=30) let a hung grandchild drag
    the wall-clock to ~15 min. We use a short timeout and assert the call
    returns well within it + slack (not minutes)."""
    import time as _time
    repo_dir = tmp_path / "local"
    repo_dir.mkdir()
    subprocess.run(
        ["git", "init", "-q", "-b", "main"],
        cwd=repo_dir, capture_output=True, text=True, check=True,
    )
    subprocess.run(
        ["git", "config", "user.email", "t@t.com"],
        cwd=repo_dir, capture_output=True, text=True, check=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "T"],
        cwd=repo_dir, capture_output=True, text=True, check=True,
    )
    subprocess.run(
        ["git", "config", "commit.gpgsign", "false"],
        cwd=repo_dir, capture_output=True, text=True, check=True,
    )
    (repo_dir / "a.txt").write_text("x\n")
    subprocess.run(["git", "add", "a.txt"], cwd=repo_dir,
                   capture_output=True, text=True, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo_dir,
                   capture_output=True, text=True, check=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "git://192.0.2.1/no-such-repo.git"],
        cwd=repo_dir, capture_output=True, text=True, check=True,
    )
    t0 = _time.monotonic()
    result = git_pull(str(repo_dir), timeout=8)
    elapsed = _time.monotonic() - t0
    assert result == PullStatus.FAILED
    # Bounded by timeout (8s) + kill/reap slack — emphatically NOT 15 minutes.
    assert elapsed < 25, f"pull() took {elapsed:.1f}s — timeout not enforced"


def test_pull_never_raises(tmp_path):
    """Calling pull() on a non-existent path must return FAILED, not raise."""
    nonexistent = str(tmp_path / "does_not_exist")
    result = git_pull(nonexistent)
    assert result == PullStatus.FAILED


# ---------------------------------------------------------------------------
# first_parent (added 2026-06-10 with the stale-update commit-cap removal)
# ---------------------------------------------------------------------------

def test_commits_since_first_parent_excludes_feature_branch_commits(repo):
    """`first_parent=True` walks only the mainline: the merge commit and
    direct pushes, NOT the individual commits inside a --no-ff merged
    feature branch (a large repo: 73k reachable vs 202 mainline)."""
    base = _write_and_commit(repo, {"a.txt": "base\n"}, "base")
    _git(repo, "checkout", "-q", "-b", "feat")
    _write_and_commit(repo, {"f1.txt": "1\n"}, "feat 1")
    _write_and_commit(repo, {"f2.txt": "2\n"}, "feat 2")
    _git(repo, "checkout", "-q", "main")
    _write_and_commit(repo, {"d.txt": "direct\n"}, "direct on main")
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge feat", "feat")

    full = commits_since(str(repo), since=base)
    fp = commits_since(str(repo), since=base, first_parent=True)

    full_subjects = {c.subject for c in full}
    fp_subjects = {c.subject for c in fp}
    # full walk sees everything
    assert {"feat 1", "feat 2", "direct on main", "merge feat"} <= full_subjects
    # first-parent sees mainline only
    assert fp_subjects == {"direct on main", "merge feat"}
    # ordering still oldest-first
    assert [c.subject for c in fp] == ["direct on main", "merge feat"]
