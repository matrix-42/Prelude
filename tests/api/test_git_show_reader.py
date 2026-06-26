"""Tests for the source-reading helpers in api.git_log.

Covers `read_file_at_commit`, `_safe_repo_relpath`, and `citation_path`.
These read source AT a specific commit (for conflict reconciliation) and
validate untrusted reporter-provided paths. The reader is best-effort and
must NEVER raise — it returns None for unsafe paths, missing files/commits,
or any git error.

Each test builds a REAL throwaway git repo in tmp_path via subprocess.
Pure/subprocess — no FastAPI app — so marked `unit`.

Run:
    cd api && PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -m pytest \
        ../tests/api/test_git_show_reader.py -q -p no:cacheprovider
"""
from __future__ import annotations

import subprocess

import pytest

from api.git_log import (
    _safe_repo_relpath,
    citation_path,
    read_file_at_commit,
)


pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# Helpers / fixtures
# ---------------------------------------------------------------------------

def _git(repo, *args):
    """Run `git -C <repo> <args>`, asserting a clean exit."""
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True, text=True, check=True,
    )


def _rev_parse(repo, rev="HEAD"):
    return _git(repo, "rev-parse", rev).stdout.strip()


def _init_repo(tmp_path, name="repo"):
    """Create an initialised git repo with deterministic, gpgsign-free config."""
    repo = tmp_path / name
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "commit.gpgsign", "false")
    return repo


def _write(repo, rel, content):
    """Write `content` to repo/rel, creating parent dirs."""
    f = repo / rel
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(content)
    return f


def _commit(repo, msg):
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", msg)
    return _rev_parse(repo)


# ---------------------------------------------------------------------------
# read_file_at_commit — reads content AT a commit, not HEAD (the whole point)
# ---------------------------------------------------------------------------

def test_reads_content_at_baseline_not_head(tmp_path):
    repo = _init_repo(tmp_path)
    _write(repo, "A.java", "BASELINE CONTENT\n")
    baseline = _commit(repo, "baseline")

    # Change the file in a later commit.
    _write(repo, "A.java", "NEW CONTENT\n")
    head = _commit(repo, "update")

    # At the baseline commit we must see the OLD content.
    assert read_file_at_commit(str(repo), baseline, "A.java") == "BASELINE CONTENT\n"
    # At HEAD we see the new content.
    assert read_file_at_commit(str(repo), head, "A.java") == "NEW CONTENT\n"


def test_nested_paths(tmp_path):
    repo = _init_repo(tmp_path)
    rel = "src/main/java/A.java"
    _write(repo, rel, "class A {}\n")
    sha = _commit(repo, "nested")

    assert read_file_at_commit(str(repo), sha, rel) == "class A {}\n"


# ---------------------------------------------------------------------------
# Unsafe paths -> None for BOTH _safe_repo_relpath and read_file_at_commit
# ---------------------------------------------------------------------------

UNSAFE_PATHS = [
    "../x",
    "/etc/passwd",
    "a/../../x",
    "C:\\x",
    "a\\b",
    "a//b",
    "a/./b",
    "",
    None,
]


@pytest.mark.parametrize("bad", UNSAFE_PATHS)
def test_unsafe_paths_rejected(tmp_path, bad):
    repo = _init_repo(tmp_path)
    _write(repo, "A.java", "x\n")
    sha = _commit(repo, "c")

    assert _safe_repo_relpath(bad) is None
    assert read_file_at_commit(str(repo), sha, bad) is None


def test_safe_relpath_accepts_normal_paths():
    assert _safe_repo_relpath("A.java") == "A.java"
    assert _safe_repo_relpath("src/main/java/A.java") == "src/main/java/A.java"
    # Leading/trailing whitespace is stripped.
    assert _safe_repo_relpath("  src/A.java  ") == "src/A.java"


# ---------------------------------------------------------------------------
# Missing file / missing commit -> None (never raises)
# ---------------------------------------------------------------------------

def test_missing_file_at_commit_returns_none(tmp_path):
    repo = _init_repo(tmp_path)
    _write(repo, "A.java", "x\n")
    sha = _commit(repo, "c")

    # A safe path that simply does not exist at that commit.
    assert read_file_at_commit(str(repo), sha, "does/not/Exist.java") is None


def test_file_added_later_is_absent_at_baseline(tmp_path):
    repo = _init_repo(tmp_path)
    _write(repo, "A.java", "first\n")
    baseline = _commit(repo, "baseline")

    # B.java exists now but did NOT exist at the baseline commit.
    _write(repo, "B.java", "added later\n")
    head = _commit(repo, "add B")

    assert read_file_at_commit(str(repo), baseline, "B.java") is None
    assert read_file_at_commit(str(repo), head, "B.java") == "added later\n"


def test_bad_or_short_commit_returns_none(tmp_path):
    repo = _init_repo(tmp_path)
    _write(repo, "A.java", "x\n")
    _commit(repo, "c")

    assert read_file_at_commit(str(repo), "deadbeef", "A.java") is None
    assert read_file_at_commit(str(repo), "0000000", "A.java") is None
    # Empty commit is rejected before any subprocess runs.
    assert read_file_at_commit(str(repo), "", "A.java") is None


def test_nonexistent_repo_path_returns_none(tmp_path):
    missing = tmp_path / "no_such_repo"
    # Provide a plausible 40-char sha so we exercise the git failure path.
    assert read_file_at_commit(str(missing), "0" * 40, "A.java") is None


# ---------------------------------------------------------------------------
# max_bytes truncation
# ---------------------------------------------------------------------------

def test_max_bytes_truncation(tmp_path):
    repo = _init_repo(tmp_path)
    big = "X" * 5000 + "\n"
    _write(repo, "Big.java", big)
    sha = _commit(repo, "big")

    out = read_file_at_commit(str(repo), sha, "Big.java", max_bytes=100)
    assert out is not None
    assert len(out) > 100          # marker is appended after the cut
    assert "truncated" in out
    assert out.startswith("X" * 100)
    # The original content was longer than what's kept before the marker.
    assert out[:100] == big[:100]


def test_no_truncation_when_under_limit(tmp_path):
    repo = _init_repo(tmp_path)
    _write(repo, "Small.java", "tiny\n")
    sha = _commit(repo, "small")

    out = read_file_at_commit(str(repo), sha, "Small.java", max_bytes=100_000)
    assert out == "tiny\n"
    assert "truncated" not in out


# ---------------------------------------------------------------------------
# citation_path — extracts a safe path from reporter citations
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "ref,expected",
    [
        ("src/A.java:53", "src/A.java"),
        ("src/A.java#L53", "src/A.java"),
        ("src/A.java (line 53)", "src/A.java"),
        ("src/A.java", "src/A.java"),
        ("../evil:1", None),
        (None, None),
        ("", None),
    ],
)
def test_citation_path(ref, expected):
    assert citation_path(ref) == expected


def test_citation_path_colon_not_a_line_locator(tmp_path):
    # A colon that is NOT followed by a digit must NOT be stripped.
    # 'a/b:c.java' has no digit after the colon, so the trailing portion stays.
    # _safe_repo_relpath should still accept it (single segment, no slash issue).
    assert citation_path("a/Foo:Bar") == "a/Foo:Bar"


def test_citation_path_traversal_with_locator(tmp_path):
    # Traversal must be rejected even after a valid-looking line locator strip.
    assert citation_path("a/../../etc/passwd:5") is None
    assert citation_path("/abs/path.java#L10") is None
