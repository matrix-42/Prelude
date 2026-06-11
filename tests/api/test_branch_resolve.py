"""Unit tests for `api.branch_resolve.resolve_canonical_branch`.

Contract (D3, fail-closed): the backend MUST determine the repo's real
default branch — it never silently assumes 'main' / 'master'. If
resolution fails, the operation fails with `BranchResolutionError`.

These tests fully stub `subprocess.run` so no real git is invoked.
"""
from __future__ import annotations

import os
import subprocess

import pytest

from api import branch_resolve
from api.branch_resolve import BranchResolutionError, resolve_canonical_branch
from api.job_model import GENERATE_WIKI_RELEVANT


pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# Test helpers
# ---------------------------------------------------------------------------

class _CompletedProc:
    def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = ""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _install_run(monkeypatch, fn):
    """Replace `subprocess.run` on the branch_resolve module."""
    monkeypatch.setattr(branch_resolve.subprocess, "run", fn)


# ---------------------------------------------------------------------------
# Explicit branch short-circuit
# ---------------------------------------------------------------------------

def test_explicit_branch_validates_against_remote_when_reachable(monkeypatch):
    """Phase 4 round 2: when `requested_branch` is supplied AND the
    remote is reachable, the resolver validates the branch exists.
    This catches typos / drift / deleted branches before persisting an
    invalid wiki identity."""
    calls: list[list] = []

    def fake_run(argv, *a, **kw):
        calls.append(list(argv))
        # symref probe → ok (remote reachable)
        if "--symref" in argv:
            return _CompletedProc(
                returncode=0,
                stdout="ref: refs/heads/main\tHEAD\n",
            )
        # ls-remote --heads <url> release/7.6 → present
        if "--heads" in argv:
            return _CompletedProc(
                returncode=0,
                stdout="abc123\trefs/heads/release/7.6\n",
            )
        return _CompletedProc(returncode=1)

    _install_run(monkeypatch, fake_run)
    out = resolve_canonical_branch(
        requested_branch="release/7.6",
        repo_type="github",
        repo_url="https://github.com/owner/repo.git",
        local_path=None,
    )
    assert out == "release/7.6"
    # Both probes happened: symref reachability + ls-remote heads.
    assert any("--symref" in argv for argv in calls)
    assert any("--heads" in argv for argv in calls)


def test_explicit_branch_no_git_source_accepted(monkeypatch):
    """When NO git source is reachable (no local_path, no repo_url),
    the resolver trusts the caller's explicit branch — there is no
    way to validate, and refusing would force callers to provide a
    git source they don't have at this code path."""
    _install_run(monkeypatch, lambda *a, **kw: pytest.fail("should not be called"))
    out = resolve_canonical_branch(
        requested_branch="release/7.6",
        repo_type="github",
        repo_url=None,
        local_path=None,
    )
    assert out == "release/7.6"


def test_explicit_branch_is_stripped(monkeypatch):
    """Defensive whitespace trim — user-supplied branch strings often
    come from forms / CLI args with stray spaces. No git source →
    accepted as-is after strip."""
    _install_run(monkeypatch, lambda *a, **kw: pytest.fail("should not be called"))
    assert resolve_canonical_branch(
        requested_branch="  main  ",
        repo_type="github",
        repo_url=None,
        local_path=None,
    ) == "main"


# ---------------------------------------------------------------------------
# Remote (ls-remote --symref) resolution
# ---------------------------------------------------------------------------

def test_remote_ls_remote_normal_main(monkeypatch):
    """`git ls-remote --symref <url> HEAD` typical github reply:

        ref: refs/heads/main\\tHEAD
        <sha>\\tHEAD

    Resolver must return 'main'.
    """
    captured: dict = {}

    def fake_run(argv, *a, **kw):
        captured["argv"] = list(argv)
        captured["kwargs"] = kw
        return _CompletedProc(
            returncode=0,
            stdout="ref: refs/heads/main\tHEAD\n"
                   "9f0c1a2b3c4d5e6f7081234567890abcdef01234\tHEAD\n",
        )

    _install_run(monkeypatch, fake_run)
    out = resolve_canonical_branch(
        requested_branch=None, repo_type="github",
        repo_url="https://github.com/owner/repo.git", local_path=None,
    )
    assert out == "main"
    # Sanity: the subprocess argv contains ls-remote --symref.
    argv = captured["argv"]
    assert "ls-remote" in argv
    assert "--symref" in argv
    assert "https://github.com/owner/repo.git" in argv
    assert "HEAD" == argv[-1]


def test_remote_gitlab_variant_master(monkeypatch):
    """GitLab repos commonly still default to 'master'. Resolver must
    NOT hardcode main."""
    def fake_run(argv, *a, **kw):
        return _CompletedProc(
            returncode=0,
            stdout="ref: refs/heads/master\tHEAD\n"
                   "deadbeef\tHEAD\n",
        )
    _install_run(monkeypatch, fake_run)
    assert resolve_canonical_branch(
        requested_branch=None, repo_type="gitlab",
        repo_url="https://gitlab.com/group/project.git", local_path=None,
    ) == "master"


def test_remote_bitbucket_release_branch(monkeypatch):
    """Some repos pin their default to a release branch like '7.6'.
    Branch name can contain a '.' — must not be confused with a file
    extension or stripped."""
    def fake_run(argv, *a, **kw):
        return _CompletedProc(
            returncode=0,
            stdout="ref: refs/heads/7.6\tHEAD\n"
                   "cafebabe\tHEAD\n",
        )
    _install_run(monkeypatch, fake_run)
    assert resolve_canonical_branch(
        requested_branch=None, repo_type="bitbucket",
        repo_url="https://bitbucket.org/x/y.git", local_path=None,
    ) == "7.6"


def test_remote_release_slash_branch(monkeypatch):
    """Branch name with '/' (refs/heads/release/7.6) must round-trip
    cleanly without splitting on the slash."""
    def fake_run(argv, *a, **kw):
        return _CompletedProc(
            returncode=0,
            stdout="ref: refs/heads/release/7.6\tHEAD\n",
        )
    _install_run(monkeypatch, fake_run)
    assert resolve_canonical_branch(
        requested_branch=None, repo_type="github",
        repo_url="https://github.com/x/y.git", local_path=None,
    ) == "release/7.6"


# ---------------------------------------------------------------------------
# Remote failure → raises (fail-closed)
# ---------------------------------------------------------------------------

def test_remote_nonzero_returncode_raises_branch_resolution_error(monkeypatch):
    """ls-remote rc != 0 (auth failure, bad url, network refused)
    means we cannot prove the default branch — must raise."""
    def fake_run(argv, *a, **kw):
        return _CompletedProc(
            returncode=128,
            stderr="fatal: Authentication failed for 'https://...'",
        )
    _install_run(monkeypatch, fake_run)
    with pytest.raises(BranchResolutionError):
        resolve_canonical_branch(
            requested_branch=None, repo_type="github",
            repo_url="https://github.com/owner/repo.git", local_path=None,
        )


def test_remote_timeout_raises(monkeypatch):
    """`subprocess.TimeoutExpired` must not leak — _ls_remote_symref_head
    catches it and returns None, which then surfaces as a
    BranchResolutionError at the resolve_canonical_branch boundary."""
    def fake_run(argv, *a, **kw):
        raise subprocess.TimeoutExpired(cmd=argv, timeout=15)
    _install_run(monkeypatch, fake_run)
    with pytest.raises(BranchResolutionError):
        resolve_canonical_branch(
            requested_branch=None, repo_type="github",
            repo_url="https://github.com/owner/repo.git", local_path=None,
        )


def test_remote_filenotfound_raises(monkeypatch):
    """`git` binary missing → FileNotFoundError. We don't crash, we
    surface a clean BranchResolutionError."""
    def fake_run(argv, *a, **kw):
        raise FileNotFoundError(2, "no git here", "git")
    _install_run(monkeypatch, fake_run)
    with pytest.raises(BranchResolutionError):
        resolve_canonical_branch(
            requested_branch=None, repo_type="github",
            repo_url="https://github.com/owner/repo.git", local_path=None,
        )


def test_remote_empty_stdout_no_symref_raises(monkeypatch):
    """rc=0 but no `ref: refs/heads/...` line — pathological remote
    state. Treat as unresolvable rather than guessing."""
    def fake_run(argv, *a, **kw):
        return _CompletedProc(returncode=0, stdout="9f0c1a2b\tHEAD\n")
    _install_run(monkeypatch, fake_run)
    with pytest.raises(BranchResolutionError):
        resolve_canonical_branch(
            requested_branch=None, repo_type="github",
            repo_url="https://github.com/owner/repo.git", local_path=None,
        )


def test_remote_no_repo_url_raises(monkeypatch):
    """repo_type != local AND repo_url is None: we have no source of
    truth for the branch. Fail-closed."""
    _install_run(monkeypatch, lambda *a, **kw: pytest.fail("should not be called"))
    with pytest.raises(BranchResolutionError):
        resolve_canonical_branch(
            requested_branch=None, repo_type="github",
            repo_url=None, local_path=None,
        )


# ---------------------------------------------------------------------------
# Token / credential_env passthrough
# ---------------------------------------------------------------------------

def test_remote_with_token_uses_credential_env(monkeypatch):
    """When a token is supplied, _ls_remote_symref_head MUST route it
    through `api.git_auth.credential_env` so it never lands in the
    URL/argv as plaintext."""
    captured: dict = {}

    def fake_run(argv, *a, **kw):
        captured["argv"] = list(argv)
        captured["env"] = kw.get("env")
        return _CompletedProc(
            returncode=0, stdout="ref: refs/heads/main\tHEAD\n",
        )

    _install_run(monkeypatch, fake_run)
    out = resolve_canonical_branch(
        requested_branch=None, repo_type="github",
        repo_url="https://github.com/owner/repo.git",
        local_path=None, token="ghp_secret_xyz",
    )
    assert out == "main"
    # Token must NOT be embedded in the URL or any other argv element.
    for token_safety_check in captured["argv"]:
        assert "ghp_secret_xyz" not in token_safety_check, captured["argv"]
    # Helper plumbing must have produced an env overlay with the token.
    env = captured["env"] or {}
    assert env.get("PRELUDE_GIT_TOKEN") == "ghp_secret_xyz"


# ---------------------------------------------------------------------------
# Local (rev-parse) resolution
# ---------------------------------------------------------------------------

def test_local_returns_head_branch(monkeypatch, tmp_path):
    """Local path → `git rev-parse --abbrev-ref HEAD` returns the
    currently checked-out branch."""
    local = tmp_path / "repo"
    local.mkdir()

    captured: dict = {}

    def fake_run(argv, *a, **kw):
        captured["argv"] = list(argv)
        captured["cwd"] = kw.get("cwd")
        return _CompletedProc(returncode=0, stdout="main\n")

    _install_run(monkeypatch, fake_run)
    out = resolve_canonical_branch(
        requested_branch=None, repo_type="local",
        repo_url=None, local_path=str(local),
    )
    assert out == "main"
    # Was run inside the working tree.
    assert captured["cwd"] == str(local)
    # argv shape: ['git', 'rev-parse', '--abbrev-ref', 'HEAD']
    assert captured["argv"][0] == "git"
    assert "rev-parse" in captured["argv"]
    assert "--abbrev-ref" in captured["argv"]
    assert captured["argv"][-1] == "HEAD"


def test_local_detached_head_raises(monkeypatch, tmp_path):
    """`rev-parse --abbrev-ref HEAD` prints 'HEAD' when detached. That
    is not a branch name — we must NOT silently treat it as one."""
    local = tmp_path / "repo"
    local.mkdir()

    def fake_run(argv, *a, **kw):
        return _CompletedProc(returncode=0, stdout="HEAD\n")
    _install_run(monkeypatch, fake_run)
    with pytest.raises(BranchResolutionError):
        resolve_canonical_branch(
            requested_branch=None, repo_type="local",
            repo_url=None, local_path=str(local),
        )


def test_local_empty_output_raises(monkeypatch, tmp_path):
    """rev-parse rc=0 but empty stdout → not a real branch, fail-closed."""
    local = tmp_path / "repo"
    local.mkdir()

    def fake_run(argv, *a, **kw):
        return _CompletedProc(returncode=0, stdout="\n")
    _install_run(monkeypatch, fake_run)
    with pytest.raises(BranchResolutionError):
        resolve_canonical_branch(
            requested_branch=None, repo_type="local",
            repo_url=None, local_path=str(local),
        )


def test_local_path_missing_raises(monkeypatch, tmp_path):
    """If local_path doesn't exist as a directory, _local_head_branch
    returns None before subprocess is even called — must raise."""
    _install_run(monkeypatch, lambda *a, **kw: pytest.fail("should not call git on missing path"))
    with pytest.raises(BranchResolutionError):
        resolve_canonical_branch(
            requested_branch=None, repo_type="local",
            repo_url=None,
            local_path=str(tmp_path / "does_not_exist"),
        )


def test_local_nonzero_rc_raises(monkeypatch, tmp_path):
    """rev-parse rc != 0 (not a git repo) → unresolvable."""
    local = tmp_path / "repo"
    local.mkdir()

    def fake_run(argv, *a, **kw):
        return _CompletedProc(returncode=128, stderr="not a git repository")
    _install_run(monkeypatch, fake_run)
    with pytest.raises(BranchResolutionError):
        resolve_canonical_branch(
            requested_branch=None, repo_type="local",
            repo_url=None, local_path=str(local),
        )


# ---------------------------------------------------------------------------
# Idempotency: GENERATE_WIKI_RELEVANT must include 'branch'
# ---------------------------------------------------------------------------

def test_generate_wiki_relevant_includes_branch():
    """The idempotency hash MUST distinguish two branches of the same
    repo. If 'branch' is not in GENERATE_WIKI_RELEVANT, a second POST
    with branch='7.6' would collide with an active branch='main' job.
    """
    assert "branch" in GENERATE_WIKI_RELEVANT
