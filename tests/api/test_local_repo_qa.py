"""[NOW] /local_repo/structure — TEST_COVERAGE.md §3.6.

Returns the file tree + README for a local repo path.

Allow-list (TC-001 fix, commit `9c90eb4`): paths must be under a root
configured in `PRELUDE_LOCAL_REPO_ROOTS` (colon-separated, like PATH) or
under one of the default ~/git, ~/code, ~/IdeaProjects, etc. roots.
Symlinks resolved with realpath so a symlink-to-/etc inside an allowed
root cannot escape.
"""
from __future__ import annotations

import pytest

pytestmark = pytest.mark.api


async def test_local_repo_structure_missing_path_returns_400(client):
    resp = await client.get("/local_repo/structure")
    assert resp.status_code == 400
    assert "path" in resp.json().get("error", "").lower()


async def test_local_repo_structure_nonexistent_path_returns_404(
    client, tmp_path, monkeypatch,
):
    """A nonexistent path must 404, even if its prefix is allowed."""
    monkeypatch.setenv("PRELUDE_LOCAL_REPO_ROOTS", str(tmp_path))
    resp = await client.get(
        "/local_repo/structure",
        params={"path": str(tmp_path / "does-not-exist")},
    )
    assert resp.status_code == 404


async def test_local_repo_structure_valid_path_returns_tree(
    client, tmp_path, monkeypatch,
):
    """A valid directory under the allow-list returns 200 + a tree."""
    monkeypatch.setenv("PRELUDE_LOCAL_REPO_ROOTS", str(tmp_path))
    (tmp_path / "README.md").write_text("# Test Repo\n")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "main.py").write_text("print('hi')\n")

    resp = await client.get("/local_repo/structure",
                            params={"path": str(tmp_path)})
    assert resp.status_code == 200
    body = resp.json()
    assert body is not None


async def test_local_repo_structure_outside_allowed_roots_returns_403(
    client, tmp_path, monkeypatch,
):
    """TC-001: paths outside the configured allow-list return 403.

    Set PRELUDE_LOCAL_REPO_ROOTS to a tmp dir, then ask for `/etc` —
    must be rejected.
    """
    monkeypatch.setenv("PRELUDE_LOCAL_REPO_ROOTS", str(tmp_path))
    resp = await client.get("/local_repo/structure", params={"path": "/etc"})
    assert resp.status_code == 403


async def test_local_repo_structure_symlink_escape_blocked(
    client, tmp_path, monkeypatch,
):
    """Belt-and-suspenders for the realpath check: a symlink inside an
    allowed root that points outside (e.g. to /etc) must NOT be walked.

    The impl resolves with realpath before the prefix check, so the
    symlink's target is what gets validated.
    """
    import os
    monkeypatch.setenv("PRELUDE_LOCAL_REPO_ROOTS", str(tmp_path))
    # Create a symlink inside the allowed root pointing at /etc.
    symlink_path = tmp_path / "etc-link"
    try:
        os.symlink("/etc", symlink_path)
    except OSError:
        pytest.skip("cannot create symlinks on this filesystem")

    resp = await client.get(
        "/local_repo/structure",
        params={"path": str(symlink_path)},
    )
    # The realpath of <tmp>/etc-link is /etc, which is NOT under <tmp>.
    assert resp.status_code == 403, (
        f"symlink to /etc was walked despite allow-list (got {resp.status_code})"
    )


async def test_local_repo_structure_403_body_includes_configured_roots(
    client, tmp_path, monkeypatch,
):
    """The 403 body includes the configured roots so the user knows why
    their request was rejected (per the impl's commit message threat model
    — localhost-dev with no auth, user needs visibility).
    """
    monkeypatch.setenv("PRELUDE_LOCAL_REPO_ROOTS", str(tmp_path))
    resp = await client.get("/local_repo/structure", params={"path": "/etc"})
    assert resp.status_code == 403
    body = resp.json()
    detail = body.get("detail", body)
    # Either field should be present.
    assert "configured_roots" in str(detail) or "PRELUDE_LOCAL_REPO_ROOTS" in str(detail)


# ---------------------------------------------------------------------------
# `9c65421` — `$HOME`-minus-hidden default. Tests use monkeypatch HOME=tmp_path
# so we exercise the "under home" rule without touching the real ~.
# ---------------------------------------------------------------------------

async def test_path_under_home_dotted_subdir_returns_403(
    client, tmp_path, monkeypatch,
):
    """The whole point of the hidden-dir exclusion: ~/.ssh, ~/.aws, etc.
    must be 403 even though they live under $HOME.
    """
    # No PRELUDE_LOCAL_REPO_ROOTS — fall through to home-default.
    monkeypatch.delenv("PRELUDE_LOCAL_REPO_ROOTS", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".ssh").mkdir()
    resp = await client.get(
        "/local_repo/structure",
        params={"path": str(tmp_path / ".ssh")},
    )
    assert resp.status_code == 403


async def test_path_under_home_non_hidden_returns_200(
    client, tmp_path, monkeypatch,
):
    """Non-hidden subtree under $HOME is allowed by the default rule
    (no env override).
    """
    monkeypatch.delenv("PRELUDE_LOCAL_REPO_ROOTS", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    repo_dir = tmp_path / "myrepo"
    repo_dir.mkdir()
    (repo_dir / "README.md").write_text("# Test\n")

    resp = await client.get(
        "/local_repo/structure",
        params={"path": str(repo_dir)},
    )
    assert resp.status_code == 200


async def test_explicit_env_takes_precedence_over_home_default(
    client, tmp_path, monkeypatch,
):
    """When PRELUDE_LOCAL_REPO_ROOTS is set, it REPLACES the home default.
    Paths under $HOME but not under the env-listed root must be 403.
    """
    home_dir = tmp_path / "home"
    other_root = tmp_path / "other"
    home_dir.mkdir()
    other_root.mkdir()
    (home_dir / "myrepo").mkdir()

    monkeypatch.setenv("HOME", str(home_dir))
    monkeypatch.setenv("PRELUDE_LOCAL_REPO_ROOTS", str(other_root))

    # Path is under HOME but NOT under the env-listed root → 403.
    resp = await client.get(
        "/local_repo/structure",
        params={"path": str(home_dir / "myrepo")},
    )
    assert resp.status_code == 403


async def test_realpath_symlink_in_home_to_etc_returns_403(
    client, tmp_path, monkeypatch,
):
    """A symlink inside $HOME pointing to /etc must resolve via realpath
    and be rejected. Defends the realpath check against the home-default
    branch (separate from the env-override branch already tested above).
    """
    import os
    monkeypatch.delenv("PRELUDE_LOCAL_REPO_ROOTS", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    sneaky = tmp_path / "sneaky_link"
    try:
        os.symlink("/etc", sneaky)
    except OSError:
        pytest.skip("cannot create symlinks on this filesystem")

    resp = await client.get(
        "/local_repo/structure",
        params={"path": str(sneaky)},
    )
    assert resp.status_code == 403
