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
