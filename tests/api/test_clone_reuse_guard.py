"""Checkout-reuse guard (provider-diff review A1 defense in depth).

GitLab nested groups collapse to (last-subgroup, repo) in today's identity,
so two DIFFERENT repos can key the same clone dir. Blind reuse would
silently generate a wiki from the wrong repo's source. The guard:
  - same host + different path  -> loud ValueError (credible collision)
  - different host              -> warn + reuse (the requested URL is often
    a reconstructed public-host fallback; the existing clone is the truth)
  - same repo (normalization: .git suffix, trailing slash, credentials@,
    case) -> reuse silently, exactly as before.
"""
from __future__ import annotations

import subprocess

import pytest

from api import wiki_fetch

pytestmark = pytest.mark.unit


def _make_checkout(tmp_path, remote_url: str):
    dest = tmp_path / "clones" / "github__acme__api__b-0d6e4079e36703eb__en"
    dest.mkdir(parents=True)
    subprocess.run(["git", "init", "-q"], cwd=dest, check=True)
    subprocess.run(["git", "remote", "add", "origin", remote_url],
                   cwd=dest, check=True)
    (dest / "README.md").write_text("x\n")
    return dest


def test_same_host_different_path_refuses(tmp_path, monkeypatch):
    dest = _make_checkout(tmp_path, "https://git.corp/groupA/tools/api.git")
    monkeypatch.setattr(wiki_fetch, "_clone_root",
                        lambda: tmp_path / "clones")
    monkeypatch.setattr(wiki_fetch, "clone_dir_for",
                        lambda *a, **k: dest)
    with pytest.raises(ValueError, match="collision"):
        wiki_fetch.ensure_repo_local(
            "https://git.corp/groupB/tools/api.git", "github", "acme", "api")


def test_different_host_warns_and_reuses(tmp_path, monkeypatch, caplog):
    """The github.com fallback URL for a github-labeled self-hosted wiki
    must NOT break reuse — the stored remote is authoritative."""
    dest = _make_checkout(tmp_path, "https://git.corp/fortinac/FortiNAC.git")
    monkeypatch.setattr(wiki_fetch, "clone_dir_for",
                        lambda *a, **k: dest)
    got = wiki_fetch.ensure_repo_local(
        "https://github.com/fortinac/FortiNAC", "github",
        "fortinac", "FortiNAC")
    assert got == dest


@pytest.mark.parametrize("requested", [
    "https://git.corp/groupA/tools/api.git",
    "https://git.corp/groupA/tools/api",          # no .git suffix
    "https://git.corp/groupA/tools/api/",         # trailing slash
    "https://x-token@git.corp/groupA/tools/api.git",  # credentials@
    "https://git.corp/GroupA/Tools/API.git",      # case
])
def test_same_repo_normalized_reuses(tmp_path, monkeypatch, requested):
    dest = _make_checkout(tmp_path, "https://git.corp/groupA/tools/api.git")
    monkeypatch.setattr(wiki_fetch, "clone_dir_for",
                        lambda *a, **k: dest)
    assert wiki_fetch.ensure_repo_local(
        requested, "github", "acme", "api") == dest


def test_unreadable_remote_fails_open(tmp_path, monkeypatch):
    """A dir without a git remote (or git failing) must reuse as before —
    the guard is best-effort, never a new failure mode."""
    dest = tmp_path / "clones" / "github__acme__api__b-0d6e4079e36703eb__en"
    dest.mkdir(parents=True)
    (dest / "README.md").write_text("x\n")     # non-empty, not a git repo
    monkeypatch.setattr(wiki_fetch, "clone_dir_for",
                        lambda *a, **k: dest)
    assert wiki_fetch.ensure_repo_local(
        "https://git.corp/o/r.git", "github", "acme", "api") == dest
