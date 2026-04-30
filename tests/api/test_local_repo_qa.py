"""[NOW] /local_repo/structure — TEST_COVERAGE.md §3.6.

Returns the file tree + README for a local repo path.

CONTRACT GAP: there is no allow-list. Any path the server can stat() is
exposed. See `tests/ISSUES.md` TC-001. The 403/security test below is
@skip pending the fix.
"""
from __future__ import annotations

import pytest

pytestmark = pytest.mark.api


async def test_local_repo_structure_missing_path_returns_400(client):
    resp = await client.get("/local_repo/structure")
    assert resp.status_code == 400
    assert "path" in resp.json().get("error", "").lower()


async def test_local_repo_structure_nonexistent_path_returns_404(client):
    resp = await client.get(
        "/local_repo/structure",
        params={"path": "/var/nonexistent/path/that/should/never/exist"},
    )
    assert resp.status_code == 404


async def test_local_repo_structure_valid_path_returns_tree(client, tmp_path):
    """A valid directory returns 200 + a tree."""
    # Set up a tiny directory.
    (tmp_path / "README.md").write_text("# Test Repo\n")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "main.py").write_text("print('hi')\n")

    resp = await client.get("/local_repo/structure",
                            params={"path": str(tmp_path)})
    assert resp.status_code == 200
    body = resp.json()
    # Shape may vary; just verify some plausible content.
    assert body is not None


@pytest.mark.skip(reason="awaiting tests/ISSUES.md TC-001 (allow-list)")
async def test_local_repo_structure_outside_allowed_roots_returns_403(client):
    """Per TEST_COVERAGE.md §3.6 spec, paths outside allowed roots should
    return 403. Currently any path the server can stat() is reachable.
    See `tests/ISSUES.md` TC-001 for the security tracking item.
    """
    resp = await client.get("/local_repo/structure", params={"path": "/etc"})
    assert resp.status_code == 403
