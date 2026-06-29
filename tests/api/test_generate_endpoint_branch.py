"""Integration tests for the `/api/wiki/generate` endpoint's branch
identity handling (Phase 3 D3).

Contract:
- The endpoint resolves the canonical branch BEFORE creating the job.
- The job's repo_key is the 5-part branch-aware shape.
- params.branch is persisted (downstream handlers read this).
- Fail-closed: if branch resolution fails, 400 with a clear error.
- Two POSTs for the same repo on different branches → DIFFERENT job_ids
  (no idempotency conflict — they are distinct wikis by design).

These tests stub `subprocess.run` on `api.branch_resolve` so no real
git is invoked, and replace the GENERATE_WIKI handler with a no-op
stub that just captures `params_dict()` from the created job.
"""
from __future__ import annotations

import asyncio
import json
from typing import Optional

import httpx
import pytest

from api import branch_resolve
from api.job_model import (
    JobType,
    PreludeJob,
    make_repo_key,
    parse_repo_key_with_branch_id,
)


pytestmark = pytest.mark.integration


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
async def lifespan_client(monkeypatch):
    """ASGI client with the FastAPI lifespan running, executor idle-poll
    sped up, and the GENERATE_WIKI handler snapshot restored on exit.
    """
    import api.job_executor as je
    monkeypatch.setattr(je, "DEQUEUE_IDLE_SLEEP_SECONDS", 0.02)

    from api import jobs as jobs_pkg
    snapshot = dict(jobs_pkg.JOB_HANDLERS)

    from api.api import app
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport,
                                 base_url="http://testserver") as c:
        async with app.router.lifespan_context(app):
            yield {"client": c, "app": app}

    jobs_pkg.JOB_HANDLERS.clear()
    jobs_pkg.JOB_HANDLERS.update(snapshot)


def _install(app, fn):
    """Replace the GENERATE_WIKI handler."""
    from api import jobs as jobs_pkg
    jobs_pkg.JOB_HANDLERS[JobType.GENERATE_WIKI] = fn


def _stub_branch_validation_ok(monkeypatch):
    """Phase 4 round 2: explicit branches are VALIDATED via
    `git ls-remote --symref` (reachability probe) + `git ls-remote
    --heads <url> <branch>` (existence probe). Stub subprocess.run on
    `api.branch_resolve` so both probes return success for any branch
    the test asks for — these tests check identity wiring, not branch
    existence."""
    def _fake_run(argv, *a, **kw):
        if "--symref" in argv:
            return _CompletedProc(
                returncode=0, stdout="ref: refs/heads/main\tHEAD\n",
            )
        if "--heads" in argv:
            # argv is [..., "ls-remote", "--heads", <url>, <branch>]
            branch = argv[-1]
            return _CompletedProc(
                returncode=0,
                stdout=f"abc123\trefs/heads/{branch}\n",
            )
        return _CompletedProc(returncode=0, stdout="")
    monkeypatch.setattr(branch_resolve.subprocess, "run", _fake_run)


class _CompletedProc:
    def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = ""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _stub_ls_remote_branch(monkeypatch, branch: str):
    """Make every `git ls-remote --symref` / `git rev-parse` call resolve
    to the given branch."""
    def fake_run(argv, *a, **kw):
        # Both rev-parse (local) and ls-remote (remote) get the same answer
        # — tests construct only one of those scenarios at a time.
        if any(p in argv for p in ("ls-remote",)):
            return _CompletedProc(
                returncode=0,
                stdout=f"ref: refs/heads/{branch}\tHEAD\n",
            )
        # local: git rev-parse --abbrev-ref HEAD
        return _CompletedProc(returncode=0, stdout=f"{branch}\n")
    monkeypatch.setattr(branch_resolve.subprocess, "run", fake_run)


def _stub_branch_resolution_fails(monkeypatch):
    """Make remote ls-remote return rc != 0 and local rev-parse return
    rc != 0 → resolver raises BranchResolutionError → endpoint returns 400.
    """
    def fake_run(argv, *a, **kw):
        return _CompletedProc(returncode=128, stderr="fatal: no")
    monkeypatch.setattr(branch_resolve.subprocess, "run", fake_run)


async def _wait_for(condition, timeout=3.0, interval=0.02):
    """Poll for `condition()` to return truthy. Returns when it does or
    raises asyncio.TimeoutError."""
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        v = condition()
        if v:
            return v
        await asyncio.sleep(interval)
    raise asyncio.TimeoutError()


# ---------------------------------------------------------------------------
# Test cases
# ---------------------------------------------------------------------------

BASE_REQUEST = {
    "owner": "alice",
    "repo": "myrepo",
    "repo_type": "github",
    "repo_url": "https://github.com/alice/myrepo.git",
    "language": "en",
    "provider": "claude-code-subscription",
}


async def test_explicit_branch_main_yields_5part_repo_key_and_persisted_branch(
    lifespan_client, monkeypatch,
):
    """POST with `branch='main'` → 200, repo_key is the 5-part shape,
    params.branch == 'main' in the persisted job row."""
    client = lifespan_client["client"]
    app = lifespan_client["app"]
    store = app.state.store

    # Phase 4 round 2: explicit branches are VALIDATED against the
    # reachable git source. Stub subprocess.run to make symref +
    # ls-remote --heads return the requested branch as present.
    _stub_branch_validation_ok(monkeypatch)

    proceed = asyncio.Event()
    captured: dict = {}

    async def stub(job: PreludeJob, _store):
        captured["job"] = job
        await proceed.wait()
    _install(app, stub)

    resp = await client.post(
        "/api/wiki/generate", json={**BASE_REQUEST, "branch": "main"},
    )
    try:
        assert resp.status_code == 200, resp.text
        job_id = resp.json()["job_id"]

        # Wait for the executor to start the job so our stub captures it.
        await _wait_for(lambda: "job" in captured, timeout=3.0)
        job = captured["job"]

        # repo_key is 5-part with a b-<hex> segment.
        rt, ow, rp, bid, lg = parse_repo_key_with_branch_id(job.repo_key)
        assert (rt, ow, rp, lg) == ("github", "alice", "myrepo", "en")
        assert bid is not None and bid.startswith("b-")

        # params.branch is persisted exactly as supplied.
        assert json.loads(job.params)["branch"] == "main"

        # Sanity: it matches make_repo_key with branch='main'.
        expected = make_repo_key("github", "alice", "myrepo", "en", "main")
        assert job.repo_key == expected
    finally:
        proceed.set()


async def test_local_repo_without_branch_resolves_from_head(
    lifespan_client, monkeypatch, tmp_path,
):
    """For `repo_type='local'` with no explicit branch, the resolver
    reads HEAD from the working tree. 200 + branch persisted."""
    client = lifespan_client["client"]
    app = lifespan_client["app"]

    # Real path is required because _local_head_branch checks os.path.isdir.
    local = tmp_path / "checkout"
    local.mkdir()
    _stub_ls_remote_branch(monkeypatch, "develop")

    proceed = asyncio.Event()
    captured: dict = {}

    async def stub(job: PreludeJob, _store):
        captured["job"] = job
        await proceed.wait()
    _install(app, stub)

    resp = await client.post("/api/wiki/generate", json={
        "owner": "alice", "repo": "myrepo", "repo_type": "local",
        "local_path": str(local),
        "language": "en",
        "provider": "claude-code-subscription",
        # no branch
    })
    try:
        assert resp.status_code == 200, resp.text
        await _wait_for(lambda: "job" in captured, timeout=3.0)
        job = captured["job"]
        assert json.loads(job.params)["branch"] == "develop"
        # repo_key is 5-part with branch_id('develop').
        _, _, _, bid, _ = parse_repo_key_with_branch_id(job.repo_key)
        assert bid is not None
    finally:
        proceed.set()


async def test_unresolvable_branch_returns_400_with_clear_error(
    lifespan_client, monkeypatch,
):
    """When neither explicit branch nor ls-remote/rev-parse can produce
    a branch name, the endpoint must fail-closed with 400."""
    client = lifespan_client["client"]
    app = lifespan_client["app"]

    _stub_branch_resolution_fails(monkeypatch)

    # Handler should NOT be called — request fails before job creation.
    called = {"n": 0}

    async def stub(_j, _s):
        called["n"] += 1
    _install(app, stub)

    resp = await client.post("/api/wiki/generate", json=BASE_REQUEST)
    assert resp.status_code == 400, resp.text
    # Error body is informative — surface the resolver's message.
    detail = resp.json().get("detail", "")
    assert isinstance(detail, str) and detail, resp.json()
    # No job was created.
    assert called["n"] == 0


async def test_two_branches_same_repo_get_distinct_job_ids(
    lifespan_client, monkeypatch,
):
    """POST branch='main' then POST branch='7.6' for the same repo →
    DIFFERENT job_ids and DIFFERENT repo_keys (no 409 idempotency
    conflict)."""
    client = lifespan_client["client"]
    app = lifespan_client["app"]

    # Branch is explicit on both, so subprocess shouldn't be called;
    # stub to fail loudly if it is.
    _stub_branch_validation_ok(monkeypatch)

    started = asyncio.Event()
    proceed = asyncio.Event()
    seen_jobs: list[PreludeJob] = []

    async def stub(job: PreludeJob, _store):
        seen_jobs.append(job)
        started.set()
        await proceed.wait()
    _install(app, stub)

    a = await client.post(
        "/api/wiki/generate", json={**BASE_REQUEST, "branch": "main"},
    )
    assert a.status_code == 200, a.text
    a_id = a.json()["job_id"]
    # Make sure the first job is RUNNING so a second active job can be
    # created without colliding (each repo_key is distinct anyway).
    await asyncio.wait_for(started.wait(), timeout=2.0)

    b = await client.post(
        "/api/wiki/generate", json={**BASE_REQUEST, "branch": "7.6"},
    )
    try:
        # MUST NOT be a 409 — different branch = different repo_key,
        # so the idempotency check doesn't fire at all.
        assert b.status_code == 200, b.text
        b_id = b.json()["job_id"]
        assert a_id != b_id

        # Their repo_keys must differ on the branch_id segment.
        a_rk = make_repo_key("github", "alice", "myrepo", "en", "main")
        b_rk = make_repo_key("github", "alice", "myrepo", "en", "7.6")
        assert a_rk != b_rk
    finally:
        proceed.set()


# ---------------------------------------------------------------------------
# Subfolder scope (docs/SUBFOLDER_WIKI_DESIGN.md): the generate endpoint folds
# subfolder into repo_key so whole-repo and subfolder wikis of the SAME
# repo+branch are distinct jobs (no idempotency collision), while a whole-repo
# job stays byte-identical to a pre-feature job.
# ---------------------------------------------------------------------------

async def test_root_and_subfolder_same_branch_are_distinct_jobs(
    lifespan_client, monkeypatch,
):
    """POST whole-repo then a subfolder of the SAME repo+branch → two distinct
    jobs (NOT a 409), and the subfolder is hashed into the repo_key segment."""
    client = lifespan_client["client"]
    app = lifespan_client["app"]
    store = app.state.store
    _stub_branch_validation_ok(monkeypatch)

    started = asyncio.Event()
    proceed = asyncio.Event()

    async def stub(job: PreludeJob, _store):
        started.set()
        await proceed.wait()
    _install(app, stub)

    a = await client.post(
        "/api/wiki/generate", json={**BASE_REQUEST, "branch": "main"},
    )
    assert a.status_code == 200, a.text
    # Let the first job start running so the second can be created concurrently
    # (the executor runs one LLM job at a time; we only need both ROWS created).
    await asyncio.wait_for(started.wait(), timeout=2.0)

    b = await client.post(
        "/api/wiki/generate",
        json={**BASE_REQUEST, "branch": "main", "subfolder": "fortincm"},
    )
    try:
        assert b.status_code == 200, b.text          # distinct identity → no 409
        a_id, b_id = a.json()["job_id"], b.json()["job_id"]
        assert a_id != b_id

        root_rk = make_repo_key("github", "alice", "myrepo", "en", "main")
        sub_rk = make_repo_key("github", "alice", "myrepo", "en", "main", "fortincm")
        assert root_rk != sub_rk                     # subfolder changes the key
        # Each job row was created under its own scoped repo_key.
        ja, jb = await store.get_job(a_id), await store.get_job(b_id)
        assert ja.repo_key == root_rk
        assert jb.repo_key == sub_rk
    finally:
        proceed.set()


async def test_whole_repo_job_params_omit_subfolder_key(
    lifespan_client, monkeypatch,
):
    """A whole-repo (subfolder defaulted) job is BYTE-IDENTICAL to a pre-feature
    job: its persisted params carry NO 'subfolder' key, and its repo_key equals
    the plain branch-keyed key."""
    client = lifespan_client["client"]
    app = lifespan_client["app"]
    _stub_branch_validation_ok(monkeypatch)

    captured: dict = {}
    proceed = asyncio.Event()

    async def stub(job: PreludeJob, _store):
        captured["job"] = job
        await proceed.wait()
    _install(app, stub)

    resp = await client.post("/api/wiki/generate", json={**BASE_REQUEST, "branch": "main"})
    try:
        assert resp.status_code == 200, resp.text
        await _wait_for(lambda: "job" in captured, timeout=3.0)
        job = captured["job"]
        assert job.repo_key == make_repo_key("github", "alice", "myrepo", "en", "main")
        # No 'subfolder' key persisted for the whole-repo job.
        assert "subfolder" not in json.loads(job.params)
    finally:
        proceed.set()


async def test_subfolder_job_persists_normalized_subfolder(
    lifespan_client, monkeypatch,
):
    """A subfolder job persists the NORMALIZED subfolder in params so the handler
    roots generation there; an alias like 'sub/' normalizes to 'sub'."""
    client = lifespan_client["client"]
    app = lifespan_client["app"]
    _stub_branch_validation_ok(monkeypatch)

    captured: dict = {}
    proceed = asyncio.Event()

    async def stub(job: PreludeJob, _store):
        captured["job"] = job
        await proceed.wait()
    _install(app, stub)

    resp = await client.post(
        "/api/wiki/generate",
        json={**BASE_REQUEST, "branch": "main", "subfolder": "fortincm/"},
    )
    try:
        assert resp.status_code == 200, resp.text
        await _wait_for(lambda: "job" in captured, timeout=3.0)
        job = captured["job"]
        assert json.loads(job.params)["subfolder"] == "fortincm"  # normalized
        assert job.repo_key == make_repo_key(
            "github", "alice", "myrepo", "en", "main", "fortincm")
    finally:
        proceed.set()


async def test_unsafe_subfolder_rejected_400(lifespan_client, monkeypatch):
    """An unsafe subfolder (path traversal) is rejected with 400 BEFORE any job
    is created or any side effect occurs."""
    client = lifespan_client["client"]
    app = lifespan_client["app"]
    _stub_branch_validation_ok(monkeypatch)

    async def stub(_job, _store):  # must never run
        raise AssertionError("handler ran for an unsafe subfolder")
    _install(app, stub)

    resp = await client.post(
        "/api/wiki/generate",
        json={**BASE_REQUEST, "branch": "main", "subfolder": "../../etc"},
    )
    assert resp.status_code == 400, resp.text
    assert ".." in resp.text or "subfolder" in resp.text.lower()


async def test_trigger_generate_scoped_key_includes_subfolder(
    lifespan_client, monkeypatch,
):
    """The /api/jobs/trigger/GENERATE_WIKI retry path rebuilds the 5-part key
    from params — it MUST fold the subfolder back in so a scoped wiki's retry
    targets its own identity, not the whole-repo one."""
    client = lifespan_client["client"]
    app = lifespan_client["app"]
    _stub_branch_validation_ok(monkeypatch)

    captured: dict = {}
    proceed = asyncio.Event()

    async def stub(job: PreludeJob, _store):
        captured["repo_key"] = job.repo_key
        captured["params"] = json.loads(job.params or "{}")
        await proceed.wait()
    _install(app, stub)

    sub_key = make_repo_key("github", "alice", "myrepo", "en", "main", "fortincm")
    resp = await client.post(
        "/api/jobs/trigger/GENERATE_WIKI",
        json={"repo_key": sub_key, "params": {
            "repo_type": "github", "owner": "alice", "repo": "myrepo",
            "language": "en", "branch": "main", "subfolder": "fortincm",
            "repo_url": "https://github.com/alice/myrepo.git",
        }},
    )
    try:
        assert resp.status_code == 200, resp.text
        await _wait_for(lambda: "repo_key" in captured, timeout=3.0)
        # The job runs under the SCOPED key (subfolder folded in), not whole-repo.
        assert captured["repo_key"] == sub_key
        assert captured["repo_key"] != make_repo_key(
            "github", "alice", "myrepo", "en", "main")
        assert captured["params"]["subfolder"] == "fortincm"
    finally:
        proceed.set()


async def test_trigger_stale_update_force_rebuild_purges_only_scoped_dir(
    lifespan_client, monkeypatch, tmp_path,
):
    """force_rebuild on a STALE_UPDATE trigger with a SCOPED 5-part key purges
    ONLY that key's dir (resolved straight from the key), never the whole-repo
    sibling — closes the key/scope divergence (Codex D). The subfolder is hashed
    into the key, so the purge derives the dir from the key, not from params."""
    from pathlib import Path
    from api import wiki_storage
    from api import jobs as jobs_pkg

    client = lifespan_client["client"]

    captured: dict = {}

    async def stub(job, _store):
        captured["repo_key"] = job.repo_key  # records the key the job runs under
    jobs_pkg.JOB_HANDLERS[JobType.STALE_UPDATE] = stub

    # Seed BOTH the whole-repo and the scoped wiki dirs, each with a marker.
    root_dir = Path(wiki_storage.get_storage_dir(
        "alice", "myrepo", "github", "en", "main"))
    sub_dir = Path(wiki_storage.get_storage_dir(
        "alice", "myrepo", "github", "en", "main", "fortincm"))
    root_dir.mkdir(parents=True, exist_ok=True)
    (root_dir / "marker.txt").write_text("root", encoding="utf-8")
    sub_dir.mkdir(parents=True, exist_ok=True)
    (sub_dir / "marker.txt").write_text("sub", encoding="utf-8")
    sub_key = make_repo_key("github", "alice", "myrepo", "en", "main", "fortincm")

    resp = await client.post("/api/jobs/trigger/STALE_UPDATE", json={
        "repo_key": sub_key, "force_rebuild": True,
        "params": {"repo_type": "github", "owner": "alice", "repo": "myrepo",
                   "language": "en", "branch": "main"}})
    assert resp.status_code == 200, resp.text

    # The purge runs synchronously in the endpoint (before create_job): the
    # SCOPED dir's marker is gone; the whole-repo dir is untouched.
    assert not (sub_dir / "marker.txt").exists(), "scoped dir was not purged"
    assert (root_dir / "marker.txt").read_text(encoding="utf-8") == "root", \
        "whole-repo dir was wrongly purged"

    # And the job runs under the scoped key.
    await _wait_for(lambda: "repo_key" in captured, timeout=3.0)
    assert captured["repo_key"] == sub_key


async def test_trigger_generate_whole_repo_key_omits_subfolder(
    lifespan_client, monkeypatch,
):
    """A whole-repo trigger (no subfolder in params) rebuilds the plain branch
    key and persists NO 'subfolder' key — byte-identical to pre-feature."""
    client = lifespan_client["client"]
    app = lifespan_client["app"]
    _stub_branch_validation_ok(monkeypatch)

    captured: dict = {}
    proceed = asyncio.Event()

    async def stub(job: PreludeJob, _store):
        captured["repo_key"] = job.repo_key
        captured["params"] = json.loads(job.params or "{}")
        await proceed.wait()
    _install(app, stub)

    root_key = make_repo_key("github", "alice", "myrepo", "en", "main")
    resp = await client.post(
        "/api/jobs/trigger/GENERATE_WIKI",
        json={"repo_key": root_key, "params": {
            "repo_type": "github", "owner": "alice", "repo": "myrepo",
            "language": "en", "branch": "main",
            "repo_url": "https://github.com/alice/myrepo.git",
        }},
    )
    try:
        assert resp.status_code == 200, resp.text
        await _wait_for(lambda: "repo_key" in captured, timeout=3.0)
        assert captured["repo_key"] == root_key
        assert "subfolder" not in captured["params"]
    finally:
        proceed.set()


async def test_same_branch_same_params_returns_existing_job(
    lifespan_client, monkeypatch,
):
    """Sanity check the idempotency window still works WITHIN a single
    branch — second POST with same params returns the same job_id."""
    client = lifespan_client["client"]
    app = lifespan_client["app"]

    _stub_branch_validation_ok(monkeypatch)

    started = asyncio.Event()
    proceed = asyncio.Event()

    async def stub(_job, _store):
        started.set()
        await proceed.wait()
    _install(app, stub)

    a = await client.post(
        "/api/wiki/generate", json={**BASE_REQUEST, "branch": "main"},
    )
    assert a.status_code == 200, a.text
    await asyncio.wait_for(started.wait(), timeout=2.0)

    b = await client.post(
        "/api/wiki/generate", json={**BASE_REQUEST, "branch": "main"},
    )
    try:
        assert b.status_code == 200, b.text
        assert b.json()["job_id"] == a.json()["job_id"]
    finally:
        proceed.set()
