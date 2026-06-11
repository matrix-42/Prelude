"""Phase 4 D1/D2 — Hermetic E2E for branch-as-identity using a REAL
local git repository.

This test addresses the codex D1/D2 GAP: the previous Playwright E2E
fully route-stubbed both the backend and git, so the user's
"branch=7.6 ≠ main, coexist" scenario was not actually exercised
end-to-end.

What's real here:
  - A genuine local git repo on disk with TWO branches and DIFFERENT
    file content per branch.
  - The actual FastAPI app (via httpx ASGITransport), full lifespan
    including migrations.
  - The real `resolve_canonical_branch` calls `git rev-parse` on the
    on-disk dir.
  - The real `wiki_storage` filesystem layout under PRELUDE_DEFAULT_ROOT_PATH.

What's stubbed:
  - The wiki generation handler — we replace it with a tiny shim that
    writes a `manifest.json` + a single page under the SAME branch-aware
    storage dir the real handler would target. This lets us verify
    branch-aware *identity* and *storage* without spending minutes on an
    LLM call.

The two branches must produce:
  - Distinct 5-part `repo_key`s with different `branch_id`s.
  - Distinct storage directories on disk.
  - Independent wiki content readable via /api/wiki/lookup/list/{key}.

These are the exact properties branch-as-identity promises.
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
from pathlib import Path

import pytest


pytestmark = pytest.mark.integration


def _run(*args: str, cwd: Path | None = None) -> str:
    """Run a git/sh command and return stdout (stripped). Fail loudly."""
    out = subprocess.run(
        args, cwd=str(cwd) if cwd else None,
        capture_output=True, text=True, check=False,
    )
    if out.returncode != 0:
        raise AssertionError(
            f"command failed ({out.returncode}): {' '.join(args)}\n"
            f"stdout: {out.stdout}\nstderr: {out.stderr}"
        )
    return out.stdout.strip()


def _make_two_branch_repo(tmp_path: Path, default_branch: str = "main",
                          other_branch: str = "release/7.6") -> Path:
    """Build a real git repo with two branches that differ in content.

    Layout:
        <tmp>/repo/
          ├── README.md      (different per branch)
          └── src/lib.py     (different per branch)
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    env = os.environ.copy()
    env["GIT_AUTHOR_NAME"] = "test"
    env["GIT_AUTHOR_EMAIL"] = "test@example.com"
    env["GIT_COMMITTER_NAME"] = "test"
    env["GIT_COMMITTER_EMAIL"] = "test@example.com"

    def git(*args: str) -> str:
        proc = subprocess.run(
            ["git", *args], cwd=str(repo), env=env,
            capture_output=True, text=True, check=False,
        )
        if proc.returncode != 0:
            raise AssertionError(
                f"git {' '.join(args)} failed: {proc.stderr}"
            )
        return proc.stdout.strip()

    git("init", "-q", "--initial-branch", default_branch)

    # Default branch content.
    (repo / "README.md").write_text(f"# main branch\n", encoding="utf-8")
    (repo / "src").mkdir()
    (repo / "src" / "lib.py").write_text(
        "def main_only():\n    return 'main'\n", encoding="utf-8",
    )
    git("add", ".")
    git("commit", "-qm", "main commit")

    # Branch off and overwrite content.
    git("checkout", "-qb", other_branch)
    (repo / "README.md").write_text(
        f"# {other_branch} branch\n", encoding="utf-8",
    )
    (repo / "src" / "lib.py").write_text(
        f"def {other_branch.replace('/', '_').replace('.', '_')}():\n"
        "    return 'other'\n",
        encoding="utf-8",
    )
    git("add", ".")
    git("commit", "-qm", f"{other_branch} commit")

    # Restore default branch as the working HEAD so canonical resolve
    # sees `main` first when the request omits a branch.
    git("checkout", "-q", default_branch)

    return repo


@pytest.fixture
async def real_lifespan_client(monkeypatch, tmp_path):
    from cryptography.fernet import Fernet
    monkeypatch.setenv("PRELUDE_DB_PATH", str(tmp_path / "e2e_real.db"))
    monkeypatch.setenv(
        "PRELUDE_DEFAULT_ROOT_PATH", str(tmp_path / "prelude_root"),
    )
    monkeypatch.setenv("PRELUDE_SECRET_KEY", Fernet.generate_key().decode())

    import httpx
    import api.job_executor as je
    monkeypatch.setattr(je, "DEQUEUE_IDLE_SLEEP_SECONDS", 0.02)

    from api import jobs as jobs_pkg
    snapshot = dict(jobs_pkg.JOB_HANDLERS)

    from api.api import app
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport,
                                 base_url="http://testserver") as c:
        async with app.router.lifespan_context(app):
            yield {"client": c, "app": app, "tmp_path": tmp_path}

    jobs_pkg.JOB_HANDLERS.clear()
    jobs_pkg.JOB_HANDLERS.update(snapshot)


def _install_stub_generate_handler(app):
    """Replace the real LLM-driven handler with a tiny on-disk writer
    that mirrors what the real one writes (storage dir, manifest, one
    page). Keeps the test fast while still exercising the branch-aware
    paths through wiki_storage."""
    from api.job_model import JobType
    from api import jobs as jobs_pkg
    from api import wiki_storage

    async def handler(job, store):
        from api.job_model import JobStatus, now_aware
        try:
            params = job.params_dict()
            branch = (params.get("branch") or "").strip() or None
            storage_dir = wiki_storage.get_storage_dir(
                params["owner"], params["repo"], params["repo_type"],
                params["language"], branch,
            )
            Path(storage_dir, "pages").mkdir(parents=True, exist_ok=True)
            # Write generation.yaml so branch_for_key can recover the branch.
            wiki_storage.update_generation_yaml_safe(
                storage_dir,
                updates={
                    "init": {
                        "owner": params["owner"], "repo": params["repo"],
                        "repo_type": params["repo_type"],
                        "language": params["language"],
                        **({"branch": branch} if branch else {}),
                    },
                },
            )
            # Write a repo-level page whose content names the branch. The
            # synthesized manifest in `read_manifest` discovers repo-level
            # pages via the `pages/` dir and emits them with a `__repo__`
            # prefix on the page id. The page body lives at
            # <storage_dir>/pages/<stem>.md.
            page_dir = Path(storage_dir) / "pages"
            (page_dir / "overview.md").write_text(
                f"# Wiki for branch {branch}\n\nThis is real.\n",
                encoding="utf-8",
            )
        except Exception as e:
            await store.transition(
                job.job_id, JobStatus.FAILED,
                completed_at=now_aware(), error=str(e),
            )
            raise

    jobs_pkg.JOB_HANDLERS[JobType.GENERATE_WIKI] = handler


async def _wait_for_status(client, job_id: str, target: set[str],
                           timeout_s: float = 8.0) -> dict:
    """Poll /api/wiki/status/{job_id} until status ∈ target or timeout."""
    deadline = asyncio.get_event_loop().time() + timeout_s
    while asyncio.get_event_loop().time() < deadline:
        r = await client.get(f"/api/wiki/status/{job_id}")
        if r.status_code == 200:
            body = r.json()
            if (body.get("status") or "").lower() in target:
                return body
        await asyncio.sleep(0.05)
    raise AssertionError(
        f"job {job_id} did not reach {target} within {timeout_s}s"
    )


# ---------------------------------------------------------------------------
# THE TEST: real git, real backend, two branches coexist.
# ---------------------------------------------------------------------------


async def test_two_branches_coexist_with_real_git_repo(
    real_lifespan_client, tmp_path,
):
    """User scenario verbatim: onboard `main`, onboard `release/7.6`,
    both must produce distinct 5-part repo_keys + distinct storage
    dirs + independently-readable wikis."""
    client = real_lifespan_client["client"]
    app = real_lifespan_client["app"]
    _install_stub_generate_handler(app)

    repo = _make_two_branch_repo(
        tmp_path, default_branch="main", other_branch="release/7.6",
    )

    # 1) /api/branch/canonical resolves both branches.
    payload_main = {
        "repo_type": "local", "owner": "alice", "repo": "fixture",
        "language": "en", "branch": "main", "local_path": str(repo),
    }
    payload_76 = {
        "repo_type": "local", "owner": "alice", "repo": "fixture",
        "language": "en", "branch": "release/7.6", "local_path": str(repo),
    }
    r1 = await client.post("/api/branch/canonical", json=payload_main)
    assert r1.status_code == 200, r1.text
    r2 = await client.post("/api/branch/canonical", json=payload_76)
    assert r2.status_code == 200, r2.text
    j1 = r1.json()
    j2 = r2.json()
    assert j1["branch"] == "main"
    assert j2["branch"] == "release/7.6"
    assert j1["repo_key"] != j2["repo_key"], (
        f"branch=main vs branch=release/7.6 must NOT share repo_key; "
        f"got {j1['repo_key']!r} vs {j2['repo_key']!r}"
    )
    # Both are 5-part with branch_id.
    for j in (j1, j2):
        parts = j["repo_key"].split("__")
        assert len(parts) == 5
        assert parts[3].startswith("b-")

    # 2) POST /api/wiki/generate for both branches → returns job_ids.
    gen_body_main = {
        "owner": "alice", "repo": "fixture", "repo_type": "local",
        "language": "en", "provider": "claude-code-subscription",
        "model": "sonnet", "branch": "main", "local_path": str(repo),
    }
    gen_body_76 = {**gen_body_main, "branch": "release/7.6"}
    r1 = await client.post("/api/wiki/generate", json=gen_body_main)
    assert r1.status_code == 200, r1.text
    r2 = await client.post("/api/wiki/generate", json=gen_body_76)
    assert r2.status_code == 200, r2.text
    job_main = r1.json()["job_id"]
    job_76 = r2.json()["job_id"]
    assert job_main != job_76

    # 3) Wait for both jobs to reach COMPLETED.
    body_main = await _wait_for_status(client, job_main, {"completed"})
    body_76 = await _wait_for_status(client, job_76, {"completed"})

    # 4) On-disk storage dirs are DISTINCT.
    from api import wiki_storage
    dir_main = Path(wiki_storage.get_storage_dir(
        "alice", "fixture", "local", "en", "main",
    ))
    dir_76 = Path(wiki_storage.get_storage_dir(
        "alice", "fixture", "local", "en", "release/7.6",
    ))
    assert dir_main != dir_76
    assert dir_main.is_dir(), f"main storage dir missing: {dir_main}"
    assert dir_76.is_dir(), f"7.6 storage dir missing: {dir_76}"
    # Manifest exists in BOTH and the content names the right branch.
    main_page = (dir_main / "pages" / "overview.md").read_text(encoding="utf-8")
    seven_page = (dir_76 / "pages" / "overview.md").read_text(encoding="utf-8")
    assert "main" in main_page
    assert "release/7.6" in seven_page

    # 5) /api/wiki/lookup/list/{key} returns each manifest independently.
    r1 = await client.get(f"/api/wiki/lookup/list/{j1['repo_key']}")
    assert r1.status_code == 200, r1.text
    r2 = await client.get(f"/api/wiki/lookup/list/{j2['repo_key']}")
    assert r2.status_code == 200, r2.text
    m1 = r1.json()
    m2 = r2.json()
    # The two manifests each enumerate a repo-level "overview" page.
    pids1 = [p.get("id") for p in m1.get("wiki_structure", {}).get("pages", [])]
    pids2 = [p.get("id") for p in m2.get("wiki_structure", {}).get("pages", [])]
    assert "__repo__overview" in pids1, pids1
    assert "__repo__overview" in pids2, pids2

    # 6) The page bodies are independently retrievable.
    r1 = await client.get(
        f"/api/wiki/lookup/page/{j1['repo_key']}/__repo__overview",
    )
    r2 = await client.get(
        f"/api/wiki/lookup/page/{j2['repo_key']}/__repo__overview",
    )
    assert r1.status_code == 200
    assert r2.status_code == 200
    assert "main" in r1.text
    assert "release/7.6" in r2.text


async def test_slash_branch_round_trips_through_5part_key(
    real_lifespan_client, tmp_path,
):
    """A slash branch (`release/7.6`) is NFC-stable, fits in a URL
    path, and the recovered branch_for_key text matches."""
    client = real_lifespan_client["client"]
    app = real_lifespan_client["app"]
    _install_stub_generate_handler(app)

    repo = _make_two_branch_repo(
        tmp_path, default_branch="main", other_branch="release/7.6",
    )
    gen_body = {
        "owner": "alice", "repo": "slashed", "repo_type": "local",
        "language": "en", "provider": "claude-code-subscription",
        "model": "sonnet", "branch": "release/7.6", "local_path": str(repo),
    }
    r = await client.post("/api/wiki/generate", json=gen_body)
    assert r.status_code == 200, r.text
    job_id = r.json()["job_id"]
    await _wait_for_status(client, job_id, {"completed"})

    from api.job_model import make_repo_key
    from api import wiki_storage
    key = make_repo_key("local", "alice", "slashed", "en", "release/7.6")
    recovered = wiki_storage.branch_for_key(key)
    assert recovered == "release/7.6", (
        f"branch round-trip broken: stored 'release/7.6', recovered {recovered!r}"
    )


async def test_unicode_branch_round_trips_through_5part_key(
    real_lifespan_client, tmp_path,
):
    """Unicode branch names must NFC-normalize identically going in
    and coming back out — otherwise repo_keys would diverge between
    requests that look textually equivalent."""
    client = real_lifespan_client["client"]
    app = real_lifespan_client["app"]
    _install_stub_generate_handler(app)

    repo = _make_two_branch_repo(
        tmp_path, default_branch="main", other_branch="feature-α",
    )
    gen_body = {
        "owner": "alice", "repo": "unicode", "repo_type": "local",
        "language": "en", "provider": "claude-code-subscription",
        "model": "sonnet", "branch": "feature-α", "local_path": str(repo),
    }
    r = await client.post("/api/wiki/generate", json=gen_body)
    assert r.status_code == 200, r.text
    job_id = r.json()["job_id"]
    await _wait_for_status(client, job_id, {"completed"})

    from api.job_model import make_repo_key
    from api import wiki_storage
    key = make_repo_key("local", "alice", "unicode", "en", "feature-α")
    recovered = wiki_storage.branch_for_key(key)
    assert recovered == "feature-α", (
        f"unicode branch round-trip broken: stored 'feature-α', "
        f"recovered {recovered!r}"
    )


async def test_secret_token_roundtrip_uses_5part_key_only(
    real_lifespan_client, tmp_path,
):
    """The branch-aware token flow: store under 5-part key, GET reflects
    stored=True. /api/secrets/token rejects 4-part keys with 400 (Phase 4
    E hard cutover — no backward compat).
    """
    client = real_lifespan_client["client"]

    from api.job_model import make_repo_key
    key_5p = make_repo_key("github", "alice", "tokenrepo", "en", "main")
    legacy_4p = "github__alice__tokenrepo__en"

    # PUT under the 5-part key.
    r = await client.put("/api/secrets/token", json={
        "repo_key": key_5p, "token": "ghs_test_token_123",
    })
    assert r.status_code == 200, r.text

    # The 5-part key reads back as stored.
    r = await client.get(f"/api/secrets/token?repo_key={key_5p}")
    assert r.status_code == 200
    assert r.json()["stored"] is True

    # PUT/GET/DELETE under the legacy 4-part key are REJECTED at the
    # perimeter (400). No silent aliasing — and no possibility for a
    # stale client to write a secret under a legacy shape.
    r = await client.get(f"/api/secrets/token?repo_key={legacy_4p}")
    assert r.status_code == 400, (
        f"4-part GET must be rejected (no backward compat); got {r.status_code}"
    )
    r = await client.put("/api/secrets/token", json={
        "repo_key": legacy_4p, "token": "legacy_should_be_rejected",
    })
    assert r.status_code == 400, (
        f"4-part PUT must be rejected; got {r.status_code}"
    )
    r = await client.delete(f"/api/secrets/token?repo_key={legacy_4p}")
    assert r.status_code == 400, (
        f"4-part DELETE must be rejected; got {r.status_code}"
    )

    # DELETE under the 5-part key removes it.
    r = await client.delete(f"/api/secrets/token?repo_key={key_5p}")
    assert r.status_code == 200
    r = await client.get(f"/api/secrets/token?repo_key={key_5p}")
    assert r.json()["stored"] is False
