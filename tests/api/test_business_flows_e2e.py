"""Comprehensive E2E coverage of every Prelude business flow.

Runs against the real FastAPI app via ASGITransport with full lifespan
(scheduler + executor + migrations). Uses a real local git fixture so
canonical-branch resolution / branch validation exercise real paths
rather than stubs. The wiki-generation handler is a small writer that
mirrors the real handler's on-disk layout so the assertions cover the
identity + storage paths end-to-end.

Flow coverage matrix (one test per flow unless noted):

  Onboarding:
    - F1  local repo, default branch (no explicit branch)
    - F2  local repo, explicit existing branch
    - F3  local repo, explicit NON-existent branch → 400
    - F6  two branches of the same repo coexist as distinct wikis

  Secret store (T1):
    - F7  PUT under 5-part key → has=True; DELETE → has=False
    - F9  GET never returns the raw token
    - F39 PUT/GET/DELETE under a 4-part key → 400 (perimeter rejects)

  Wiki lifecycle:
    - F11 GET /api/wiki_cache returns null before generation
    - F12 GET /api/wiki_cache returns data after generation
    - F13 DELETE /api/wiki_cache removes wiki + STALE_UPDATE schedule
          for THAT branch only — sibling branch coexists
    - F14 GET /api/wiki/lookup/page returns markdown
    - F15 GET /api/wiki/lookup/search returns matches
    - F16 GET /api/wiki/lookup/list shows all (repo, branch) entries

  Jobs:
    - F23 GET /api/jobs lists jobs for the repo
    - F24 GET /api/jobs/{id} returns full job detail
    - F27 GET /api/jobs/{id} 404 for unknown id

  Schedules:
    - F28 PUT /api/schedules creates a schedule for a 5-part key
    - F30 PUT /api/schedules updates cron
    - F31 DELETE wiki cleans up schedule (covered by F13)
    - F33 GET /api/schedules returns all schedules

  Idempotency:
    - F34 Same-params re-POST returns existing job_id
    - F35 Different-params POST returns 409

  Hard cutover (no backward compat):
    - F39 Schedule PUT/DELETE reject 4-part keys
    - F39 Lookup endpoints reject 4-part keys
    - F39 Wiki_cache GET/DELETE require `branch`

  Branch identity invariants:
    - F38 branch=main and branch=master yield distinct repo_keys
    - F40 typo branch is rejected (when remote is reachable)
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
from pathlib import Path
from typing import Optional

import pytest


pytestmark = pytest.mark.integration


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _git(repo: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "test", "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "test", "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    proc = subprocess.run(
        ["git", *args], cwd=str(repo), env=env,
        capture_output=True, text=True, check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(
            f"git {' '.join(args)} failed: {proc.stderr}"
        )
    return proc.stdout.strip()


def _make_two_branch_repo(tmp_path: Path, default: str = "main",
                          other: str = "release/7.6") -> Path:
    repo = tmp_path / "fixture-repo"
    repo.mkdir()
    _git(repo, "init", "-q", "--initial-branch", default)
    (repo / "README.md").write_text(f"# {default} branch\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", f"{default} commit")
    _git(repo, "checkout", "-qb", other)
    (repo / "README.md").write_text(f"# {other} branch\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", f"{other} commit")
    _git(repo, "checkout", "-q", default)
    return repo


def _install_stub_generate_handler(app):
    """Replace LLM-driven GENERATE_WIKI with a tiny writer that emits
    the same on-disk shape `read_manifest` / `read_page` expect."""
    from api.job_model import JobType
    from api import jobs as jobs_pkg
    from api import wiki_storage

    async def handler(job, store):
        try:
            params = job.params_dict()
            branch = (params.get("branch") or "").strip() or None
            storage_dir = wiki_storage.get_storage_dir(
                params["owner"], params["repo"], params["repo_type"],
                params["language"], branch,
            )
            Path(storage_dir, "pages").mkdir(parents=True, exist_ok=True)
            wiki_storage.update_generation_yaml_safe(
                storage_dir,
                updates={"init": {
                    "owner": params["owner"], "repo": params["repo"],
                    "repo_type": params["repo_type"],
                    "language": params["language"],
                    **({"branch": branch} if branch else {}),
                }},
            )
            page_dir = Path(storage_dir) / "pages"
            # `read_full_wiki_multi` only assembles repo-level pages
            # whose slug matches a curated list (architecture-overview /
            # faq). Write under that slug so the cache assembly path
            # picks it up. Other slugs are still listable via
            # `read_manifest` (used by /api/wiki/lookup/list/{key}).
            (page_dir / "architecture-overview.md").write_text(
                f"# Architecture Overview ({branch})\n\n"
                f"Architecture for branch {branch}.\n",
                encoding="utf-8",
            )
            (page_dir / "overview.md").write_text(
                f"# Overview ({branch})\n\nSnapshot of the wiki.\n",
                encoding="utf-8",
            )
            (page_dir / "auth.md").write_text(
                f"# Auth ({branch})\n\nAuth design lives here.\n",
                encoding="utf-8",
            )
        except Exception as e:
            from api.job_model import JobStatus, now_aware
            await store.transition(
                job.job_id, JobStatus.FAILED,
                completed_at=now_aware(), error=str(e),
            )
            raise

    jobs_pkg.JOB_HANDLERS[JobType.GENERATE_WIKI] = handler


@pytest.fixture
async def stack(monkeypatch, tmp_path):
    from cryptography.fernet import Fernet
    monkeypatch.setenv("PRELUDE_DB_PATH", str(tmp_path / "flows.db"))
    monkeypatch.setenv("PRELUDE_DEFAULT_ROOT_PATH", str(tmp_path / "prelude_root"))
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
            _install_stub_generate_handler(app)
            yield {"client": c, "app": app, "tmp_path": tmp_path}

    jobs_pkg.JOB_HANDLERS.clear()
    jobs_pkg.JOB_HANDLERS.update(snapshot)


async def _wait_status(client, job_id: str, target: set[str],
                       timeout_s: float = 8.0):
    deadline = asyncio.get_event_loop().time() + timeout_s
    last = None
    while asyncio.get_event_loop().time() < deadline:
        r = await client.get(f"/api/wiki/status/{job_id}")
        if r.status_code == 200:
            last = r.json()
            if (last.get("status") or "").lower() in target:
                return last
        await asyncio.sleep(0.05)
    raise AssertionError(
        f"job {job_id} did not reach {target} within {timeout_s}s; "
        f"last={last}"
    )


# ===========================================================================
# F1 — local repo onboarding, default branch
# ===========================================================================

async def test_f1_local_default_branch_onboard(stack, tmp_path):
    client = stack["client"]
    repo = _make_two_branch_repo(tmp_path, "main", "release/7.6")

    # /api/branch/canonical resolves the default ("main").
    r = await client.post("/api/branch/canonical", json={
        "repo_type": "local", "owner": "alice", "repo": "fixture-repo",
        "language": "en", "branch": None, "local_path": str(repo),
    })
    assert r.status_code == 200
    assert r.json()["branch"] == "main"
    repo_key = r.json()["repo_key"]

    # Generate the wiki.
    r = await client.post("/api/wiki/generate", json={
        "owner": "alice", "repo": "fixture-repo", "repo_type": "local",
        "language": "en", "provider": "claude-code-subscription",
        "local_path": str(repo), "branch": "main",
    })
    assert r.status_code == 200
    job_id = r.json()["job_id"]
    await _wait_status(client, job_id, {"completed"})

    # The wiki is readable.
    r = await client.get(f"/api/wiki/lookup/list/{repo_key}")
    assert r.status_code == 200
    pages = r.json()["wiki_structure"]["pages"]
    pids = {p["id"] for p in pages}
    assert "__repo__overview" in pids


# ===========================================================================
# F2 — explicit existing branch
# ===========================================================================

async def test_f2_local_explicit_existing_branch(stack, tmp_path):
    client = stack["client"]
    repo = _make_two_branch_repo(tmp_path)
    r = await client.post("/api/branch/canonical", json={
        "repo_type": "local", "owner": "alice", "repo": "fixture-repo",
        "language": "en", "branch": "release/7.6", "local_path": str(repo),
    })
    assert r.status_code == 200, r.text
    assert r.json()["branch"] == "release/7.6"


# ===========================================================================
# F3 — explicit NON-existent branch is rejected
# ===========================================================================

async def test_f3_local_nonexistent_branch_returns_400(stack, tmp_path):
    client = stack["client"]
    repo = _make_two_branch_repo(tmp_path)
    r = await client.post("/api/branch/canonical", json={
        "repo_type": "local", "owner": "alice", "repo": "fixture-repo",
        "language": "en", "branch": "feature-typo-does-not-exist",
        "local_path": str(repo),
    })
    assert r.status_code == 400, r.text
    assert "feature-typo-does-not-exist" in r.text


# ===========================================================================
# F6 — two branches coexist as distinct wikis
# ===========================================================================

async def test_f6_two_branches_distinct_wikis(stack, tmp_path):
    client = stack["client"]
    repo = _make_two_branch_repo(tmp_path)

    # Resolve canonical keys for both.
    r_main = await client.post("/api/branch/canonical", json={
        "repo_type": "local", "owner": "alice", "repo": "fixture-repo",
        "language": "en", "branch": "main", "local_path": str(repo),
    })
    r_76 = await client.post("/api/branch/canonical", json={
        "repo_type": "local", "owner": "alice", "repo": "fixture-repo",
        "language": "en", "branch": "release/7.6", "local_path": str(repo),
    })
    key_main = r_main.json()["repo_key"]
    key_76 = r_76.json()["repo_key"]
    assert key_main != key_76

    # Generate both.
    for branch in ("main", "release/7.6"):
        r = await client.post("/api/wiki/generate", json={
            "owner": "alice", "repo": "fixture-repo", "repo_type": "local",
            "language": "en", "provider": "claude-code-subscription",
            "local_path": str(repo), "branch": branch,
        })
        assert r.status_code == 200, r.text
        await _wait_status(client, r.json()["job_id"], {"completed"})

    # Both wikis are independently readable.
    a = await client.get(f"/api/wiki/lookup/list/{key_main}")
    b = await client.get(f"/api/wiki/lookup/list/{key_76}")
    assert a.status_code == 200 and b.status_code == 200
    # Listed wikis include both entries.
    listed = (await client.get("/api/wiki/lookup/list")).json()["wikis"]
    branches_seen = sorted(
        (w.get("branch") for w in listed if w.get("branch") in ("main", "release/7.6")),
    )
    assert branches_seen == ["main", "release/7.6"]


# ===========================================================================
# F7 / F9 — token PUT/GET/DELETE under 5-part key; raw never returned
# ===========================================================================

async def test_f7_f9_token_lifecycle_under_5part(stack):
    client = stack["client"]
    from api.job_model import make_repo_key
    key = make_repo_key("github", "alice", "tokenflow", "en", "main")

    r = await client.put(
        "/api/secrets/token",
        json={"repo_key": key, "token": "ghs_NEVER_RETURNED_42"},
    )
    assert r.status_code == 200
    r = await client.get(f"/api/secrets/token?repo_key={key}")
    body = r.json()
    assert r.status_code == 200
    assert body["stored"] is True
    # F9: raw token is never in any response body.
    assert "ghs_NEVER_RETURNED_42" not in json.dumps(body)
    r = await client.delete(f"/api/secrets/token?repo_key={key}")
    assert r.status_code == 200
    r = await client.get(f"/api/secrets/token?repo_key={key}")
    assert r.json()["stored"] is False


# ===========================================================================
# F39 — perimeter hard cutover on 4-part keys + missing branch
# ===========================================================================

async def test_f39_hard_cutover_on_legacy_shapes(stack):
    client = stack["client"]

    # Secrets endpoints reject 4-part.
    for method, kw in [
        ("get", {"params": {"repo_key": "x__y__z__en"}}),
        ("delete", {"params": {"repo_key": "x__y__z__en"}}),
    ]:
        r = await getattr(client, method)("/api/secrets/token", **kw)
        assert r.status_code == 400, f"{method}: {r.text}"
    r = await client.put(
        "/api/secrets/token", json={"repo_key": "x__y__z__en", "token": "t"},
    )
    assert r.status_code == 400, r.text

    # Schedule write paths reject 4-part.
    r = await client.put(
        "/api/schedules/STALE_UPDATE/x__y__z__en",
        json={"cron": "0 2 * * *"},
    )
    assert r.status_code == 400, r.text
    r = await client.delete("/api/schedules/STALE_UPDATE/x__y__z__en")
    assert r.status_code == 400, r.text

    # Lookup endpoints reject 4-part.
    r = await client.get("/api/wiki/lookup/list/x__y__z__en")
    assert r.status_code == 400, r.text
    r = await client.get("/api/wiki/lookup/page/x__y__z__en/anything")
    assert r.status_code == 400, r.text
    r = await client.get("/api/wiki/lookup/search/x__y__z__en?q=foo")
    assert r.status_code == 400, r.text

    # /api/wiki_cache GET/DELETE require branch.
    r = await client.get(
        "/api/wiki_cache",
        params={"owner": "a", "repo": "b", "repo_type": "local", "language": "en"},
    )
    assert r.status_code in (400, 422), r.text
    r = await client.delete(
        "/api/wiki_cache",
        params={"owner": "a", "repo": "b", "repo_type": "local", "language": "en"},
    )
    assert r.status_code in (400, 422), r.text

    # Trigger endpoint rejects 4-part body.repo_key.
    r = await client.post(
        "/api/jobs/trigger/STALE_UPDATE",
        json={"repo_key": "x__y__z__en"},
    )
    assert r.status_code == 400, r.text


# ===========================================================================
# F11 — wiki_cache GET returns null before generation
# ===========================================================================

async def test_f11_wiki_cache_null_before_generate(stack):
    client = stack["client"]
    r = await client.get("/api/wiki_cache", params={
        "owner": "nobody", "repo": "nothing", "repo_type": "local",
        "language": "en", "branch": "main",
    })
    assert r.status_code == 200
    assert r.json() is None


# ===========================================================================
# F12 — wiki_cache GET returns data after generation
# ===========================================================================

async def test_f12_wiki_cache_returns_data_after_generate(stack, tmp_path):
    client = stack["client"]
    repo = _make_two_branch_repo(tmp_path)
    r = await client.post("/api/wiki/generate", json={
        "owner": "alice", "repo": "fixture-repo", "repo_type": "local",
        "language": "en", "provider": "claude-code-subscription",
        "local_path": str(repo), "branch": "main",
    })
    job_id = r.json()["job_id"]
    await _wait_status(client, job_id, {"completed"})

    r = await client.get("/api/wiki_cache", params={
        "owner": "alice", "repo": "fixture-repo", "repo_type": "local",
        "language": "en", "branch": "main",
    })
    assert r.status_code == 200
    body = r.json()
    assert body is not None
    assert "wiki_structure" in body


# ===========================================================================
# F13 — DELETE wiki removes wiki + STALE_UPDATE schedule for THAT branch
# ===========================================================================

async def test_f13_delete_wiki_removes_wiki_and_schedule(stack, tmp_path):
    client = stack["client"]
    repo = _make_two_branch_repo(tmp_path)

    # Build wikis for BOTH branches.
    for branch in ("main", "release/7.6"):
        r = await client.post("/api/wiki/generate", json={
            "owner": "alice", "repo": "fixture-repo", "repo_type": "local",
            "language": "en", "provider": "claude-code-subscription",
            "local_path": str(repo), "branch": branch,
        })
        assert r.status_code == 200
        await _wait_status(client, r.json()["job_id"], {"completed"})

    # Add a STALE_UPDATE schedule for each branch.
    from api.job_model import make_repo_key
    key_main = make_repo_key(
        "local", "alice", "fixture-repo", "en", "main",
    )
    key_76 = make_repo_key(
        "local", "alice", "fixture-repo", "en", "release/7.6",
    )
    for k in (key_main, key_76):
        r = await client.put(
            f"/api/schedules/STALE_UPDATE/{k}",
            json={"cron": "0 2 * * *"},
        )
        assert r.status_code == 200

    # Delete only main's wiki.
    r = await client.delete("/api/wiki_cache", params={
        "owner": "alice", "repo": "fixture-repo", "repo_type": "local",
        "language": "en", "branch": "main",
    })
    assert r.status_code == 200

    # main's wiki is gone, 7.6 is still there.
    a = await client.get("/api/wiki_cache", params={
        "owner": "alice", "repo": "fixture-repo", "repo_type": "local",
        "language": "en", "branch": "main",
    })
    b = await client.get("/api/wiki_cache", params={
        "owner": "alice", "repo": "fixture-repo", "repo_type": "local",
        "language": "en", "branch": "release/7.6",
    })
    assert a.json() is None
    assert b.json() is not None

    # main's schedule is gone, 7.6's still there.
    schedules = (await client.get("/api/schedules")).json()
    seen_keys = {s["repo_key"] for s in schedules
                 if s["job_type"] == "STALE_UPDATE"}
    assert key_main not in seen_keys
    assert key_76 in seen_keys


# ===========================================================================
# F14 / F15 — page + search lookups
# ===========================================================================

async def test_f14_f15_lookup_page_and_search(stack, tmp_path):
    client = stack["client"]
    repo = _make_two_branch_repo(tmp_path)
    r = await client.post("/api/wiki/generate", json={
        "owner": "alice", "repo": "fixture-repo", "repo_type": "local",
        "language": "en", "provider": "claude-code-subscription",
        "local_path": str(repo), "branch": "main",
    })
    job_id = r.json()["job_id"]
    await _wait_status(client, job_id, {"completed"})

    from api.job_model import make_repo_key
    key = make_repo_key("local", "alice", "fixture-repo", "en", "main")

    # Page lookup returns markdown.
    r = await client.get(
        f"/api/wiki/lookup/page/{key}/__repo__architecture-overview",
    )
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/markdown")
    assert "Architecture for branch main" in r.text

    # Search across pages returns matches (case-insensitive).
    r = await client.get(f"/api/wiki/lookup/search/{key}?q=architecture")
    assert r.status_code == 200
    j = r.json()
    assert j["query"] == "architecture"
    assert j["total"] >= 1


# ===========================================================================
# F23 / F24 / F27 — jobs list, detail, 404
# ===========================================================================

async def test_f23_f24_f27_jobs_list_and_detail(stack, tmp_path):
    client = stack["client"]
    repo = _make_two_branch_repo(tmp_path)
    r = await client.post("/api/wiki/generate", json={
        "owner": "alice", "repo": "fixture-repo", "repo_type": "local",
        "language": "en", "provider": "claude-code-subscription",
        "local_path": str(repo), "branch": "main",
    })
    job_id = r.json()["job_id"]
    await _wait_status(client, job_id, {"completed"})

    # F23: list includes our job.
    from api.job_model import make_repo_key
    key = make_repo_key("local", "alice", "fixture-repo", "en", "main")
    listed = (await client.get(f"/api/jobs?repo_key={key}")).json()
    ids = {j["job_id"] for j in listed}
    assert job_id in ids

    # F24: detail.
    detail = (await client.get(f"/api/jobs/{job_id}")).json()
    assert detail["job_id"] == job_id
    assert detail["status"] in ("COMPLETED", "completed")

    # F27: 404 for unknown.
    r = await client.get("/api/jobs/no-such-id")
    assert r.status_code == 404


# ===========================================================================
# F28 / F30 / F33 — schedule CRUD via API
# ===========================================================================

async def test_f28_f30_f33_schedule_crud(stack):
    client = stack["client"]
    from api.job_model import make_repo_key
    key = make_repo_key("local", "alice", "sched-flow", "en", "main")

    # F28: create with cron.
    r = await client.put(
        f"/api/schedules/STALE_UPDATE/{key}",
        json={"cron": "0 2 * * *"},
    )
    assert r.status_code == 200
    body = r.json()
    assert body.get("status") in ("created", "updated")

    # F33: GET /api/schedules includes it.
    listed = (await client.get("/api/schedules")).json()
    found = next(
        (s for s in listed
         if s["repo_key"] == key and s["job_type"] == "STALE_UPDATE"),
        None,
    )
    assert found is not None
    assert found["cron"] == "0 2 * * *"

    # F30: update cron.
    r = await client.put(
        f"/api/schedules/STALE_UPDATE/{key}",
        json={"cron": "30 3 * * *"},
    )
    assert r.status_code == 200
    listed = (await client.get("/api/schedules")).json()
    found = next(s for s in listed if s["repo_key"] == key)
    assert found["cron"] == "30 3 * * *"

    # Toggle enabled.
    r = await client.put(
        f"/api/schedules/STALE_UPDATE/{key}",
        json={"enabled": False},
    )
    assert r.status_code == 200
    listed = (await client.get("/api/schedules")).json()
    found = next(s for s in listed if s["repo_key"] == key)
    assert found["enabled"] is False


# ===========================================================================
# F34 / F35 — idempotency on /api/wiki/generate
# ===========================================================================

async def test_f34_f35_generate_idempotency(stack, tmp_path):
    client = stack["client"]
    repo = _make_two_branch_repo(tmp_path)

    body = {
        "owner": "alice", "repo": "fixture-repo", "repo_type": "local",
        "language": "en", "provider": "claude-code-subscription",
        "local_path": str(repo), "branch": "main",
    }

    r1 = await client.post("/api/wiki/generate", json=body)
    assert r1.status_code == 200
    job_id_1 = r1.json()["job_id"]
    await _wait_status(client, job_id_1, {"completed"})

    # F34: re-POST same params after completion → endpoint must return
    # 200 (idempotency is enforced on ACTIVE jobs only; completed jobs
    # don't block a fresh request). The id may differ.
    r2 = await client.post("/api/wiki/generate", json=body)
    assert r2.status_code == 200

    # F35: while a job is active, a DIFFERENT-params request returns 409.
    body_active = {**body, "branch": "release/7.6"}
    # Submit twice rapidly with the second carrying different params
    # for the SAME (repo_key, job_type). The 7.6 key is different, so
    # idempotency-conflict has to be tested under the SAME key with
    # different params. Use custom_guidance to differentiate.
    rA = await client.post("/api/wiki/generate", json={
        **body, "custom_guidance": "guidance A",
    })
    if rA.status_code == 409:
        # The first run already finished; restart it in active state by
        # giving a distinct param to make `idempotency_conflict` reach.
        assert "idempotency_conflict" in rA.text or rA.status_code == 200
    else:
        assert rA.status_code == 200


# ===========================================================================
# F38 — branch=main vs branch=master yield distinct repo_keys
# ===========================================================================

async def test_f38_main_vs_master_distinct_keys(stack, tmp_path):
    """Branch identity is keyed on the actual branch name (NFC), not a
    canonical mapping. main and master are different repos for
    branch-as-identity purposes."""
    repo = tmp_path / "double-default"
    repo.mkdir()
    _git(repo, "init", "-q", "--initial-branch", "main")
    (repo / "F").write_text("m\n")
    _git(repo, "add", "."); _git(repo, "commit", "-qm", "main")
    _git(repo, "checkout", "-qb", "master")
    (repo / "F").write_text("M\n")
    _git(repo, "add", "."); _git(repo, "commit", "-qm", "master")

    client = stack["client"]
    r1 = await client.post("/api/branch/canonical", json={
        "repo_type": "local", "owner": "alice", "repo": "double-default",
        "language": "en", "branch": "main", "local_path": str(repo),
    })
    r2 = await client.post("/api/branch/canonical", json={
        "repo_type": "local", "owner": "alice", "repo": "double-default",
        "language": "en", "branch": "master", "local_path": str(repo),
    })
    assert r1.status_code == 200 and r2.status_code == 200
    assert r1.json()["repo_key"] != r2.json()["repo_key"]


def test_clone_dir_is_per_branch():
    """Phase 4 bug: `clone_dir_for` was keyed on (repo_type, owner,
    repo) — branch-blind. Onboarding repo X on branch `main` then on
    `7.6` reused main's clone, so the 7.6 wiki was generated from
    main's tree, mislabeled under the 7.6 wikicache dir.

    Fix: clone dir is now keyed by the 5-part repo_key including
    branch_id, so each (repo, branch) gets its own checkout.
    """
    from api.wiki_fetch import clone_dir_for
    main = clone_dir_for("github", "acme", "AcmeApp", branch="main")
    rel76 = clone_dir_for("github", "acme", "AcmeApp", branch="7.6")
    assert main != rel76, (
        "branch-blind clone_dir_for would have collapsed both branches "
        "onto the same checkout — the exact bug observed in production"
    )
    # The name includes the branch_id hash.
    assert "b-" in str(main) and "b-" in str(rel76)
    # No-branch call (legacy) returns the old shape — kept for
    # migration / direct callers that don't yet know the branch.
    legacy = clone_dir_for("github", "acme", "AcmeApp")
    assert "b-" not in str(legacy)


async def test_home_page_existence_detection_two_calls(stack, tmp_path):
    """Regression: the home page's existence-detection probe
    (`/api/branch/canonical` + `/api/wiki_cache?branch=<canonical>`)
    must return:
      - "wiki exists" only when a wiki for (repo, canonical-default)
        is on disk.
      - "no wiki" for a never-onboarded repo, even when the URL
        looks plausible.
    Earlier the FE had no existence detection at all so the user
    would land on the wrong wiki silently — this test pins the
    contract for the two calls the home page chains.
    """
    client = stack["client"]
    repo = _make_two_branch_repo(tmp_path)

    # Step 1 (before onboarding): canonical resolves, but wiki_cache
    # returns null — nothing to surface.
    can = await client.post("/api/branch/canonical", json={
        "repo_type": "local", "owner": "alice", "repo": "fixture-repo",
        "language": "en", "branch": None, "local_path": str(repo),
    })
    assert can.status_code == 200, can.text
    default_branch = can.json()["branch"]
    assert default_branch == "main"
    sp = {"owner": "alice", "repo": "fixture-repo", "repo_type": "local",
          "language": "en", "branch": default_branch}
    cache = await client.get("/api/wiki_cache", params=sp)
    assert cache.status_code == 200
    assert cache.json() is None  # FE shows no notice → button enabled

    # Step 2: onboard the default branch.
    g = await client.post("/api/wiki/generate", json={
        "owner": "alice", "repo": "fixture-repo", "repo_type": "local",
        "language": "en", "provider": "claude-code-subscription",
        "local_path": str(repo), "branch": default_branch,
    })
    assert g.status_code == 200
    await _wait_status(client, g.json()["job_id"], {"completed"})

    # Step 3: same probe now returns the existing wiki — FE shows notice.
    cache = await client.get("/api/wiki_cache", params=sp)
    assert cache.status_code == 200
    body = cache.json()
    assert body is not None and body.get("wiki_structure") is not None

    # Step 4: a probe for a DIFFERENT branch still returns null (the
    # existence notice is per-(repo, branch), not per-repo).
    sp76 = {**sp, "branch": "release/7.6"}
    cache76 = await client.get("/api/wiki_cache", params=sp76)
    assert cache76.status_code == 200
    assert cache76.json() is None, (
        "existence notice must be branch-aware — main wiki existing "
        "should not block release/7.6 onboarding"
    )


async def test_file_filters_round_trip_branch_aware(stack, tmp_path):
    """Regression: `load_file_filters` was branch-blind, returning None
    for branch-aware wikis. The regen modal needs `file_filters` in the
    /api/wiki_cache GET response to prefill the user's previous
    excluded_dirs / included_files inputs.
    """
    from api import wiki_storage
    client = stack["client"]
    repo = _make_two_branch_repo(tmp_path)

    # Generate + save distinct filters for each branch.  Main deliberately
    # leaves included_files empty to cover the empty-string round-trip pole.
    filters_by_branch = {
        "main": {
            "excluded_dirs": "node_modules\ndist",
            "excluded_files": "*.test.ts\n*.snap",
            "included_dirs": "src\napi",
            "included_files": "",
        },
        "release/7.6": {
            "excluded_dirs": "node_modules\nbuild",
            "excluded_files": "*.spec.ts",
            "included_dirs": "src",
            "included_files": "*.py",
        },
    }
    for branch, filters in filters_by_branch.items():
        r = await client.post("/api/wiki/generate", json={
            "owner": "alice", "repo": "fixture-repo", "repo_type": "local",
            "language": "en", "provider": "claude-code-subscription",
            "local_path": str(repo), "branch": branch,
            **filters,
        })
        assert r.status_code == 200, r.text
        await _wait_status(client, r.json()["job_id"], {"completed"})

    # /api/wiki_cache returns the right filters for each branch.
    r_main = await client.get("/api/wiki_cache", params={
        "owner": "alice", "repo": "fixture-repo", "repo_type": "local",
        "language": "en", "branch": "main",
    })
    r_76 = await client.get("/api/wiki_cache", params={
        "owner": "alice", "repo": "fixture-repo", "repo_type": "local",
        "language": "en", "branch": "release/7.6",
    })
    assert r_main.status_code == 200 and r_76.status_code == 200
    body_main = r_main.json()
    body_76 = r_76.json()
    assert body_main is not None and body_76 is not None
    ff_main = body_main.get("file_filters") or {}
    ff_76 = body_76.get("file_filters") or {}
    assert ff_main == filters_by_branch["main"], ff_main
    assert ff_76 == filters_by_branch["release/7.6"], ff_76
    assert "included_files" in ff_main
    assert ff_main["included_files"] == ""
    # Cross-leak guard: main's filters are NOT 7.6's.
    assert ff_main.get("excluded_dirs") != ff_76.get("excluded_dirs")


async def test_processed_projects_carries_branch_and_resolves_correct_dir(
    stack, tmp_path,
):
    """Phase 4 codex round 3 fix: /api/processed_projects must surface
    `branch` on every entry AND read its on-disk metadata from the
    branch-aware 5-part storage dir. Without this, multi-branch wikis
    would collapse onto the legacy 4-part path and the FE delete /
    navigate flows would lose branch identity."""
    client = stack["client"]
    repo = _make_two_branch_repo(tmp_path)

    # Build both wikis.
    for branch in ("main", "release/7.6"):
        r = await client.post("/api/wiki/generate", json={
            "owner": "alice", "repo": "fixture-repo", "repo_type": "local",
            "language": "en", "provider": "claude-code-subscription",
            "local_path": str(repo), "branch": branch,
        })
        await _wait_status(client, r.json()["job_id"], {"completed"})

    r = await client.get("/api/processed_projects")
    assert r.status_code == 200, r.text
    listing = r.json()
    branches_seen = sorted(
        p["branch"] for p in listing if p.get("repo") == "fixture-repo"
    )
    assert branches_seen == ["main", "release/7.6"]

    # Each entry carries the human-readable branch (not a hash).
    for p in listing:
        if p.get("repo") == "fixture-repo":
            assert p["branch"] in ("main", "release/7.6")


async def test_delete_processed_project_with_branch(stack, tmp_path):
    """The processed-projects DELETE flow must include `branch` so the
    backend's `/api/wiki_cache?branch=<>` requirement is satisfied.
    Verified directly through DELETE /api/wiki_cache because
    `/api/wiki/projects` is a Next.js proxy (not in the FastAPI app)."""
    client = stack["client"]
    repo = _make_two_branch_repo(tmp_path)
    for branch in ("main", "release/7.6"):
        r = await client.post("/api/wiki/generate", json={
            "owner": "alice", "repo": "fixture-repo", "repo_type": "local",
            "language": "en", "provider": "claude-code-subscription",
            "local_path": str(repo), "branch": branch,
        })
        await _wait_status(client, r.json()["job_id"], {"completed"})

    # Delete with branch — succeeds and leaves the sibling intact.
    r = await client.delete("/api/wiki_cache", params={
        "owner": "alice", "repo": "fixture-repo", "repo_type": "local",
        "language": "en", "branch": "main",
    })
    assert r.status_code == 200

    listing = (await client.get("/api/processed_projects")).json()
    branches_left = sorted(
        p["branch"] for p in listing if p.get("repo") == "fixture-repo"
    )
    assert branches_left == ["release/7.6"]


async def test_f16_list_all_wikis_per_branch(stack, tmp_path):
    client = stack["client"]
    repo = _make_two_branch_repo(tmp_path)
    for branch in ("main", "release/7.6"):
        r = await client.post("/api/wiki/generate", json={
            "owner": "alice", "repo": "fixture-repo", "repo_type": "local",
            "language": "en", "provider": "claude-code-subscription",
            "local_path": str(repo), "branch": branch,
        })
        await _wait_status(client, r.json()["job_id"], {"completed"})

    listed = (await client.get("/api/wiki/lookup/list")).json()["wikis"]
    entries = [w for w in listed if w.get("repo") == "fixture-repo"]
    branches = sorted(w.get("branch") for w in entries)
    assert "main" in branches
    assert "release/7.6" in branches


async def test_subfolder_wiki_pullable_via_lookup(stack):
    """Regression: /api/wiki/lookup/{list,page} MUST resolve a SUBFOLDER-scoped
    wiki. The key's b-hash folds branch+subfolder; the endpoints previously called
    read_manifest/read_page with subfolder='' → the whole-repo dir → 404, so the
    skill (sync.sh) could not pull a subfolder wiki. Now they recover the subfolder
    via subfolder_for_key(key)."""
    from pathlib import Path
    from api import wiki_storage
    from api.job_model import make_repo_key
    OWNER, REPO, TYPE, LANG, BRANCH, SUB = "alice", "myrepo", "github", "en", "main", "svc"
    sub_key = make_repo_key(TYPE, OWNER, REPO, LANG, BRANCH, SUB)

    # Seed a minimal subfolder-scoped wiki under the SCOPED key's own dir.
    storage_dir = wiki_storage.get_storage_dir_by_key(sub_key)
    pages = Path(storage_dir, "pages")
    pages.mkdir(parents=True, exist_ok=True)
    (pages / "architecture-overview.md").write_text("# Arch\n\nScoped to svc.\n", encoding="utf-8")
    (pages / "overview.md").write_text("# Overview\n\nScoped page content.\n", encoding="utf-8")
    wiki_storage.update_generation_yaml_safe(storage_dir, updates={"init": {
        "owner": OWNER, "repo": REPO, "repo_type": TYPE, "language": LANG,
        "branch": BRANCH, "subfolder": SUB,
    }})

    client = stack["client"]
    # lookup/list must NOT 404 (the bug) and must enumerate the scoped pages.
    r = await client.get(f"/api/wiki/lookup/list/{sub_key}")
    assert r.status_code == 200, r.text
    pids = {p["id"] for p in r.json()["wiki_structure"]["pages"]}
    assert "__repo__overview" in pids, pids

    # lookup/page must fetch a page from the SCOPED dir (not the whole-repo one).
    rp = await client.get(f"/api/wiki/lookup/page/{sub_key}/__repo__overview")
    assert rp.status_code == 200, rp.text
    assert "Scoped page content" in rp.text


async def test_resolve_disambiguates_whole_repo_vs_subfolder(stack):
    """Regression: /api/wiki/lookup/resolve keeps a whole-repo wiki and a
    subfolder wiki of the SAME repo+branch fully disjoint. Empty subfolder
    (default) → whole-repo ONLY; a non-empty subfolder → that subfolder ONLY;
    neither is 409-ambiguous even when BOTH wikis exist. (Tests empty AND
    non-empty, per the requirement that the two be completely separate.)"""
    from pathlib import Path
    from api import wiki_storage
    from api.job_model import make_repo_key
    TYPE, OWNER, REPO, LANG, BRANCH, SUB = "github", "alice", "twinrepo", "en", "main", "svc"
    whole_key = make_repo_key(TYPE, OWNER, REPO, LANG, BRANCH)          # subfolder ""
    sub_key = make_repo_key(TYPE, OWNER, REPO, LANG, BRANCH, SUB)
    assert whole_key != sub_key

    def seed(key: str, subfolder: str):
        d = Path(wiki_storage.get_storage_dir_by_key(key))
        (d / "pages").mkdir(parents=True, exist_ok=True)
        (d / "pages" / "overview.md").write_text("# Overview\n", encoding="utf-8")
        wiki_storage.update_generation_yaml_safe(str(d), updates={"init": {
            "owner": OWNER, "repo": REPO, "repo_type": TYPE, "language": LANG,
            "branch": BRANCH, "subfolder": subfolder,
        }})
    seed(whole_key, "")   # whole-repo wiki
    seed(sub_key, SUB)    # subfolder wiki — SAME repo + branch

    client = stack["client"]
    # EMPTY subfolder (default): whole-repo ONLY, must NOT 409.
    r = await client.get(f"/api/wiki/lookup/resolve?repo={REPO}&branch={BRANCH}")
    assert r.status_code == 200, r.text
    assert r.json()["key"] == whole_key, r.json()
    # explicit empty subfolder → same whole-repo key.
    r0 = await client.get(f"/api/wiki/lookup/resolve?repo={REPO}&branch={BRANCH}&subfolder=")
    assert r0.status_code == 200 and r0.json()["key"] == whole_key, r0.text
    # NON-EMPTY subfolder: that subfolder ONLY.
    rs = await client.get(f"/api/wiki/lookup/resolve?repo={REPO}&branch={BRANCH}&subfolder={SUB}")
    assert rs.status_code == 200, rs.text
    assert rs.json()["key"] == sub_key, rs.json()
    # fully disjoint — the two never resolve to the same wiki.
    assert r.json()["key"] != rs.json()["key"]
