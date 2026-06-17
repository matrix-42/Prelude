"""Phase 6 invariants — production-bar guards for branch-as-identity.

Three invariants this test pins:

(i) `/api/wiki/generate` with `branch='main'` vs `branch='7.6'` produces
    DISTINCT `repo_key`, `params_hash`, AND distinct on-disk storage
    dirs. (Two branches of one repo are two wikis.)

(ii) `GET /api/wiki_cache?branch=main` ≠ `GET /api/wiki_cache?branch=7.6`
     even when both branches' on-disk caches exist — no aliasing.

(iii) `STALE_UPDATE` with `params.branch='main'` against a checkout that
      is actually on `7.6` fails fast with a clear error (branch-drift
      guard). `_local_head_branch` is mocked so no real git is invoked.
"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Optional

import httpx
import pytest
import yaml

from api import branch_resolve, wiki_storage
from api.job_model import (
    JobStatus,
    JobType,
    PreludeJob,
    Priority,
    TriggerType,
    branch_id,
    make_repo_key,
    parse_repo_key,
    parse_repo_key_with_branch_id,
    params_hash,
)


pytestmark = pytest.mark.integration


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


class _CompletedProc:
    def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = ""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _stub_branch_resolution_explicit_valid(monkeypatch):
    """Phase 4 round 2: explicit branches are VALIDATED against the
    reachable git source — not blindly echoed. Stub subprocess.run so
    the validation path returns OK for whatever branch the test asks
    for. (We can't fail on subprocess calls anymore, because the
    validation legitimately calls ls-remote.)
    """
    def _fake_run(argv, *a, **kw):
        # symref reachability probe → ok
        if "--symref" in argv:
            return _CompletedProc(
                returncode=0, stdout="ref: refs/heads/main\tHEAD\n",
            )
        # ls-remote --heads <url> <branch> → always returns the branch
        # as present (tests check identity wiring, not branch existence).
        if "--heads" in argv:
            branch = argv[-1]  # last arg is the branch name
            return _CompletedProc(
                returncode=0,
                stdout=f"abc123\trefs/heads/{branch}\n",
            )
        # rev-parse / show-ref / etc. — treat as ok for the test path.
        return _CompletedProc(returncode=0, stdout="")
    monkeypatch.setattr(branch_resolve.subprocess, "run", _fake_run)


# Back-compat alias for tests that still call the old name.
_short_circuit_branch_resolution = _stub_branch_resolution_explicit_valid


@pytest.fixture
async def lifespan_client(monkeypatch):
    """ASGI client with the FastAPI lifespan active and a fast executor
    idle-poll. Restores the GENERATE_WIKI handler snapshot on exit."""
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


def _install_handler(app, fn):
    from api import jobs as jobs_pkg
    jobs_pkg.JOB_HANDLERS[JobType.GENERATE_WIKI] = fn


async def _wait_for(condition, timeout=3.0, interval=0.02):
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        v = condition()
        if v:
            return v
        await asyncio.sleep(interval)
    raise asyncio.TimeoutError()


# ---------------------------------------------------------------------------
# Invariant (i): two branches → distinct repo_key, params_hash, storage dir
# ---------------------------------------------------------------------------


BASE_REQUEST = {
    "owner": "alice",
    "repo": "myrepo",
    "repo_type": "github",
    "repo_url": "https://github.com/alice/myrepo.git",
    "language": "en",
    "provider": "claude-code-subscription",
}


async def test_two_branches_yield_distinct_repo_key_params_hash_storage_dir(
    lifespan_client, monkeypatch,
):
    client = lifespan_client["client"]
    app = lifespan_client["app"]
    _short_circuit_branch_resolution(monkeypatch)

    captured: list[PreludeJob] = []

    # Handler completes IMMEDIATELY so the single executor worker is free
    # to pick up the next branch's job. (Default executor concurrency = 1.)
    async def stub(job: PreludeJob, _store):
        captured.append(job)
        return None
    _install_handler(app, stub)

    # First POST: branch=main
    a = await client.post(
        "/api/wiki/generate", json={**BASE_REQUEST, "branch": "main"},
    )
    assert a.status_code == 200, a.text
    await _wait_for(lambda: len(captured) >= 1, timeout=3.0)

    # Second POST: branch=7.6 — must NOT 409 (different repo_key).
    b = await client.post(
        "/api/wiki/generate", json={**BASE_REQUEST, "branch": "7.6"},
    )
    try:
        assert b.status_code == 200, b.text
        await _wait_for(lambda: len(captured) >= 2, timeout=3.0)

        # ----- repo_key distinct -----
        main_job, six_job = captured[0], captured[1]
        assert main_job.repo_key != six_job.repo_key

        # ----- params_hash distinct -----
        # params_hash includes 'branch' in GENERATE_WIKI_RELEVANT, so the
        # two jobs canonicalize to different hashes.
        main_params = main_job.params_dict()
        six_params = six_job.params_dict()
        main_hash = params_hash(JobType.GENERATE_WIKI, main_params)
        six_hash = params_hash(JobType.GENERATE_WIKI, six_params)
        assert main_hash != six_hash
        assert main_job.params_hash != six_job.params_hash

        # ----- storage dirs distinct on disk -----
        main_dir = wiki_storage.get_storage_dir(
            "alice", "myrepo", "github", "en", "main",
        )
        six_dir = wiki_storage.get_storage_dir(
            "alice", "myrepo", "github", "en", "7.6",
        )
        assert main_dir != six_dir
        assert branch_id("main") in os.path.basename(main_dir)
        assert branch_id("7.6") in os.path.basename(six_dir)
    finally:
        pass


# ---------------------------------------------------------------------------
# Invariant (ii): GET /api/wiki_cache?branch=A != ?branch=B
# ---------------------------------------------------------------------------


def _seed_branch_wiki(
    storage_dir: Path, repo_name: str, page_title: str, marker: str,
) -> None:
    """Seed a minimal multi-module wiki at `storage_dir` with a single
    page that contains the given marker. Matches what save_wiki_cache /
    the generator writes (see test_wiki_cache_branch.py)."""
    storage_dir.mkdir(parents=True, exist_ok=True)
    with (storage_dir / "generation.yaml").open("w", encoding="utf-8") as f:
        yaml.safe_dump(
            {"init": {"owner": "alice", "repo": repo_name,
                      "repo_type": "github", "language": "en"}},
            f,
        )
    mod_dir = storage_dir / "modules" / repo_name
    (mod_dir / "pages").mkdir(parents=True, exist_ok=True)
    manifest = {
        "wiki_structure": {
            "id": repo_name, "title": repo_name,
            "pages": [{
                "id": "intro", "title": page_title,
                "filePaths": [], "importance": "high",
                "relatedPages": [],
            }],
        },
    }
    with (mod_dir / "manifest.json").open("w", encoding="utf-8") as f:
        json.dump(manifest, f)
    with (mod_dir / "pages" / "intro.md").open("w", encoding="utf-8") as f:
        f.write(f"# {page_title}\n\n{marker}\n")


async def test_get_wiki_cache_main_and_7_6_are_distinct_responses(client):
    """Both branches' caches exist; GET with each branch returns the
    branch-specific content, never the other."""
    main_dir = Path(wiki_storage.get_storage_dir(
        "alice", "myrepo", "github", "en", "main",
    ))
    six_dir = Path(wiki_storage.get_storage_dir(
        "alice", "myrepo", "github", "en", "7.6",
    ))
    _seed_branch_wiki(main_dir, "myrepo", "Main", "MAIN-INVARIANT-MARKER")
    _seed_branch_wiki(six_dir, "myrepo", "7.6", "SEVEN-SIX-MARKER")

    common = {
        "owner": "alice", "repo": "myrepo",
        "repo_type": "github", "language": "en",
    }
    a = await client.get("/api/wiki_cache", params={**common, "branch": "main"})
    b = await client.get("/api/wiki_cache", params={**common, "branch": "7.6"})
    assert a.status_code == 200, a.text
    assert b.status_code == 200, b.text
    a_body, b_body = a.json(), b.json()
    assert a_body is not None and b_body is not None

    a_text = a_body["generated_pages"]["myrepo__intro"]["content"]
    b_text = b_body["generated_pages"]["myrepo__intro"]["content"]
    assert "MAIN-INVARIANT-MARKER" in a_text
    assert "SEVEN-SIX-MARKER" not in a_text
    assert "SEVEN-SIX-MARKER" in b_text
    assert "MAIN-INVARIANT-MARKER" not in b_text


# ---------------------------------------------------------------------------
# Invariant (iii): STALE_UPDATE with branch-drift fails fast
# ---------------------------------------------------------------------------


async def test_stale_update_branch_drift_fails_fast(monkeypatch, tmp_path):
    """params.branch='main' but the local checkout's HEAD is '7.6' →
    handler raises a clear RuntimeError BEFORE touching `_git_pull` or
    the LLM. `_local_head_branch` is mocked to return '7.6'.
    """
    from api.jobs.stale_update import handle_stale_update

    repo_path = tmp_path / "checkout"
    repo_path.mkdir()
    # Pretend it's a git repo so the os.path.isdir / is_git_repo gates pass.
    (repo_path / ".git").mkdir()

    from api import branch_resolve as br
    from api.git_log import is_git_repo
    from api.jobs import stale_update as su

    # is_git_repo currently shells out — stub it to True for this fake repo.
    monkeypatch.setattr(su, "is_git_repo", lambda p: True)
    # _local_head_branch is the drift-detection oracle — pin it to '7.6'.
    monkeypatch.setattr(br, "_local_head_branch", lambda p: "7.6")
    # Track whether _git_pull is reached — it MUST NOT be.
    pull_called = {"n": 0}

    def _bad_pull(*a, **kw):
        from api.git_log import PullStatus
        pull_called["n"] += 1
        return PullStatus.FAILED
    monkeypatch.setattr(su, "_git_pull", _bad_pull)

    repo_key = make_repo_key("local", "alice", "myrepo", "en", "main")
    params = {
        "owner": "alice", "repo": "myrepo",
        "repo_type": "local", "local_path": str(repo_path),
        "language": "en", "branch": "main",
        "provider": "claude-code-subscription",
    }
    job = PreludeJob(
        job_id="j-drift-1",
        job_type=JobType.STALE_UPDATE,
        repo_key=repo_key,
        params_hash="x",
        trigger=TriggerType.MANUAL,
        priority=Priority.NORMAL,
        status=JobStatus.RUNNING,
        provider="claude-code-subscription",
        params=json.dumps(params),
    )

    class _NoopStore:
        async def get_secret_ct(self, *a, **kw):
            return None
        async def update_resume_context(self, *a, **kw):
            return None
        async def update_progress(self, *a, **kw):
            return None

    with pytest.raises(RuntimeError) as excinfo:
        await handle_stale_update(job, _NoopStore())

    msg = str(excinfo.value)
    assert "branch drift" in msg.lower(), msg
    assert "main" in msg and "7.6" in msg, msg
    # Critical: pull must not have been attempted on the wrong branch.
    assert pull_called["n"] == 0, "STALE_UPDATE pulled despite branch drift"


async def test_stale_update_no_drift_proceeds_past_branch_check(
    monkeypatch, tmp_path,
):
    """Sanity: when params.branch matches the local HEAD, the drift guard
    passes silently and execution continues to the pull step. We stub
    `_git_pull` and short-circuit the rest by making `_baseline_commit`
    raise so the test stays minimal."""
    from api.jobs.stale_update import handle_stale_update
    from api import branch_resolve as br
    from api.jobs import stale_update as su

    repo_path = tmp_path / "checkout"
    repo_path.mkdir()
    (repo_path / ".git").mkdir()

    monkeypatch.setattr(su, "is_git_repo", lambda p: True)
    monkeypatch.setattr(br, "_local_head_branch", lambda p: "main")

    pull_called = {"n": 0}

    def _ok_pull(*a, **kw):
        from api.git_log import PullStatus
        pull_called["n"] += 1
        return PullStatus.OK
    monkeypatch.setattr(su, "_git_pull", _ok_pull)

    # Force the function to abort after the drift guard + pull, so we
    # don't have to seed a full storage dir.
    monkeypatch.setattr(su, "_baseline_commit",
                        lambda *a, **kw: None)

    repo_key = make_repo_key("local", "alice", "myrepo", "en", "main")
    params = {
        "owner": "alice", "repo": "myrepo",
        "repo_type": "local", "local_path": str(repo_path),
        "language": "en", "branch": "main",
        "provider": "claude-code-subscription",
    }
    job = PreludeJob(
        job_id="j-ok-1",
        job_type=JobType.STALE_UPDATE,
        repo_key=repo_key,
        params_hash="x",
        trigger=TriggerType.MANUAL,
        priority=Priority.NORMAL,
        status=JobStatus.RUNNING,
        provider="claude-code-subscription",
        params=json.dumps(params),
    )

    class _NoopStore:
        async def get_secret_ct(self, *a, **kw):
            return None
        async def update_resume_context(self, *a, **kw):
            return None
        async def update_progress(self, *a, **kw):
            return None

    # Will raise "No baseline commit recorded" — that is FINE, it proves
    # we got past the drift guard without erroring on branch mismatch.
    with pytest.raises(RuntimeError) as excinfo:
        await handle_stale_update(job, _NoopStore())
    msg = str(excinfo.value)
    assert "branch drift" not in msg.lower(), msg
    # And the pull was attempted (no drift).
    assert pull_called["n"] == 1
