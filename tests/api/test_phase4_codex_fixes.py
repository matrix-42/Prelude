"""Phase 4 codex-BLOCK fix tests.

Covers the five BLOCK findings from the codex review:

  A1 — Lookup endpoints must fail-closed on a 5-part `repo_key` whose
       human-readable branch metadata (generation.yaml) is missing,
       unparseable, or has no `branch` field. They MUST NOT silently
       alias to the legacy 4-part storage dir.

  B2 — Migration must FAIL STARTUP when an active (PENDING / RUNNING /
       RATE_LIMITED) job is left in the legacy 4-part shape after
       migration. A branchless active job would bypass the Phase 4
       drift invariant once resumed.

  C1 — Regression-guard tests live in
       `tests/api/test_no_hardcoded_branch_constants.py` and now
       include `api/branch_resolve.py` in their scan. Verified by
       reading the scan list (cheap cross-check here).

  E  — Server-side 5-part canonicalization for both GENERATE_WIKI and
       STALE_UPDATE in /api/jobs/trigger/{type}: passing a 4-part
       `repo_key` for STALE_UPDATE with `branch` in params resolves
       to a 5-part `effective_repo_key`. Plus `/api/branch/canonical`
       returns matching `{branch, repo_key}`.

All tests are migration-only — no legacy/backward-compat is tolerated
anywhere in the assertions.
"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import pytest


pytestmark = pytest.mark.integration


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


@pytest.fixture
async def lifespan_client(monkeypatch, tmp_path):
    """ASGITransport client with full lifespan (migrations + executors).

    Each test gets a fresh DB and a fresh wikicache root so migrations
    can't see other tests' artifacts.
    """
    from cryptography.fernet import Fernet
    monkeypatch.setenv("PRELUDE_DB_PATH", str(tmp_path / "phase4.db"))
    monkeypatch.setenv("PRELUDE_DEFAULT_ROOT_PATH", str(tmp_path / "prelude"))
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


# ---------------------------------------------------------------------------
# A1 — Lookup endpoints fail-closed on missing/corrupt generation.yaml
# ---------------------------------------------------------------------------


async def test_a1_lookup_list_404_when_5part_branch_meta_missing(
    lifespan_client, monkeypatch,
):
    """A 5-part repo_key whose storage dir has NO generation.yaml must
    surface as 404 from /api/wiki/lookup/list/{key} — NOT a silent
    4-part fallback (which would return whatever wiki had been built
    under the legacy path)."""
    from api.job_model import make_repo_key
    client = lifespan_client["client"]

    key_5p = make_repo_key("github", "alice", "myrepo", "en", "feature-x")
    # No storage dir created — branch_for_key returns None → 404.
    resp = await client.get(f"/api/wiki/lookup/list/{key_5p}")
    assert resp.status_code == 404, resp.text


async def test_a1_lookup_page_404_when_5part_branch_meta_missing(
    lifespan_client,
):
    from api.job_model import make_repo_key
    client = lifespan_client["client"]
    key_5p = make_repo_key("github", "bob", "another", "en", "release/7.6")
    resp = await client.get(f"/api/wiki/lookup/page/{key_5p}/some-page")
    assert resp.status_code == 404, resp.text


async def test_a1_lookup_search_404_when_5part_branch_meta_missing(
    lifespan_client,
):
    from api.job_model import make_repo_key
    client = lifespan_client["client"]
    key_5p = make_repo_key("github", "carol", "third", "en", "unicode-α")
    resp = await client.get(
        f"/api/wiki/lookup/search/{key_5p}?q=anything",
    )
    assert resp.status_code == 404, resp.text


async def test_a1_lookup_list_404_when_generation_yaml_unparseable(
    lifespan_client, tmp_path,
):
    """An on-disk generation.yaml that is unparseable YAML must also
    yield 404 (definitive miss) — not 503, since the file exists but
    carries no usable branch identity."""
    from api.job_model import make_repo_key
    from api import wiki_storage

    key_5p = make_repo_key("github", "dave", "fourth", "en", "main")
    # Build the storage dir for this 5-part key + drop a bad yaml.
    storage_dir = wiki_storage.get_storage_dir_by_key(key_5p)
    Path(storage_dir).mkdir(parents=True, exist_ok=True)
    (Path(storage_dir) / "generation.yaml").write_text(
        ": not valid yaml :: ::\n", encoding="utf-8",
    )

    client = lifespan_client["client"]
    resp = await client.get(f"/api/wiki/lookup/list/{key_5p}")
    assert resp.status_code == 404, resp.text


# ---------------------------------------------------------------------------
# B2 — Fail startup on branchless ACTIVE jobs
# ---------------------------------------------------------------------------


async def test_b2_lifespan_raises_on_branchless_active_job(
    monkeypatch, tmp_path,
):
    """A PENDING job carrying a 4-part `repo_key` with no `params.branch`
    is un-migratable; migrate_legacy_repo_keys MUST raise so the
    lifespan refuses to start (no escape hatch)."""
    monkeypatch.setenv("PRELUDE_DB_PATH", str(tmp_path / "b2.db"))

    from api.job_store import JobStore
    store = JobStore()

    # Insert directly via the sync connection to bypass the create_job
    # path's validation (which would reject the malformed shape).
    with store._conn() as conn:
        conn.execute(
            "INSERT INTO jobs (job_id, job_type, repo_key, status, "
            "trigger, priority, provider, params, params_hash, "
            "created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "active-4part-1", "GENERATE_WIKI",
                "github__alice__legacy__en", "PENDING",
                "MANUAL", "HIGH", "claude-code-subscription",
                json.dumps({"owner": "alice", "repo": "legacy"}),  # no branch
                "h1",
                "2025-01-01T00:00:00+00:00",
            ),
        )

    # The migration should raise — invariant violated by the branchless
    # active job.
    with pytest.raises(RuntimeError, match="active 4-part job"):
        await store.migrate_legacy_repo_keys()


async def test_b2_terminal_4part_jobs_do_not_trip_invariant(
    monkeypatch, tmp_path,
):
    """A COMPLETED/FAILED/CANCELLED job in the 4-part shape WITHOUT
    `params.branch` is harmless — those rows are immutable and cannot
    fire. The invariant only fails on ACTIVE rows."""
    monkeypatch.setenv("PRELUDE_DB_PATH", str(tmp_path / "b2_term.db"))

    from api.job_store import JobStore
    store = JobStore()

    with store._conn() as conn:
        for jid, status in [
            ("term-comp", "COMPLETED"),
            ("term-fail", "FAILED"),
            ("term-canc", "CANCELLED"),
        ]:
            conn.execute(
                "INSERT INTO jobs (job_id, job_type, repo_key, status, "
                "trigger, priority, provider, params, params_hash, "
                "created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    jid, "GENERATE_WIKI",
                    f"github__alice__terminal-{jid}__en", status,
                    "MANUAL", "HIGH", "claude-code-subscription",
                    json.dumps({"owner": "alice"}),  # no branch
                    f"h-{jid}",
                    "2025-01-01T00:00:00+00:00",
                ),
            )

    # Should NOT raise — terminal rows are immutable.
    report = await store.migrate_legacy_repo_keys()
    assert report["jobs_repo_key_migrated"] == 0


async def test_b2_lifespan_propagates_runtimeerror_no_env_hatch(
    monkeypatch, tmp_path,
):
    """PRELUDE_ALLOW_BRANCHLESS_STARTUP=1 (an old escape hatch) is now
    a no-op; the lifespan still re-raises invariant RuntimeErrors."""
    monkeypatch.setenv("PRELUDE_DB_PATH", str(tmp_path / "b2_envhatch.db"))
    monkeypatch.setenv("PRELUDE_ALLOW_BRANCHLESS_STARTUP", "1")

    from api import api as _api_mod
    from api import job_store as _js

    async def boom(self_):
        raise RuntimeError("forced invariant fail")

    monkeypatch.setattr(_js.JobStore, "migrate_legacy_repo_keys", boom)

    with pytest.raises(RuntimeError, match="forced invariant fail"):
        async with _api_mod.lifespan(_api_mod.app):
            pass


# ---------------------------------------------------------------------------
# C1 — Regression-guard scan list cross-check
# ---------------------------------------------------------------------------


def test_c1_regression_guard_scans_branch_resolve():
    """The regression-guard test asserts `api/branch_resolve.py` is in
    its scan list. Re-assert here so we catch any future regression that
    removes the file from the scan."""
    from tests.api.test_no_hardcoded_branch_constants import (
        _BRANCH_DECISION_FILES,
    )
    assert "api/branch_resolve.py" in _BRANCH_DECISION_FILES, (
        "C1 regression: the primary branch-decision file MUST be in the "
        "scan list — excluding it would mask a stray hardcoded literal."
    )


# ---------------------------------------------------------------------------
# E — /api/branch/canonical + STALE_UPDATE 5-part rebuild
# ---------------------------------------------------------------------------


async def test_e_branch_canonical_returns_matching_5part_key(
    lifespan_client, tmp_path,
):
    """The endpoint must return the same (branch, repo_key) pair the
    server uses internally — explicit branch + components → 5-part
    key with the right branch_id."""
    client = lifespan_client["client"]
    body = {
        "repo_type": "local",
        "owner": "alice",
        "repo": "fixture-repo",
        "language": "en",
        "branch": "release/7.6",
        "local_path": str(tmp_path),  # avoids ls-remote; explicit branch wins
    }
    # Local-path resolution needs an actual git dir if we want HEAD
    # detection; but with an explicit `branch` the resolver should
    # accept it without touching git. (`resolve_canonical_branch`
    # short-circuits when `requested_branch` is non-empty.)
    resp = await client.post("/api/branch/canonical", json=body)
    assert resp.status_code == 200, resp.text
    j = resp.json()
    assert j["branch"] == "release/7.6"
    from api.job_model import make_repo_key
    expected = make_repo_key(
        "local", "alice", "fixture-repo", "en", "release/7.6",
    )
    assert j["repo_key"] == expected
    # 5-part shape sanity check.
    parts = j["repo_key"].split("__")
    assert len(parts) == 5
    assert parts[3].startswith("b-") and len(parts[3]) == 18


async def test_e_branch_canonical_400_when_unresolvable(lifespan_client):
    """No branch given AND no git source means the resolver can't
    decide → 400. (Migration-only: no silent 'main' fallback.)"""
    client = lifespan_client["client"]
    resp = await client.post("/api/branch/canonical", json={
        "repo_type": "github",
        "owner": "ghost",
        "repo": "phantom",
        "language": "en",
        # no branch, no repo_url, no local_path.
    })
    assert resp.status_code == 400, resp.text


async def test_e_stale_update_trigger_rejects_4part_repo_key(
    lifespan_client,
):
    """Phase 4 E (codex round 2): the trigger endpoint perimeter
    REJECTS legacy 4-part repo_keys with 400 — no silent rebuild.
    Internal callers (the scheduler) always pass 5-part post-migration,
    so a 4-part body is a sign of a stale external client and is
    refused at the door.
    """
    from api.job_model import JobType

    client = lifespan_client["client"]
    app = lifespan_client["app"]

    # Ensure the STALE_UPDATE handler is registered (the perimeter
    # checks `repo_key` shape BEFORE dispatching, so handler need not
    # exist — but its absence yields a separate 400 about the handler).
    from api import jobs as jobs_pkg
    import api.jobs.stale_update as _su  # noqa: F401
    from api.jobs.stale_update import handle_stale_update
    jobs_pkg.JOB_HANDLERS[JobType.STALE_UPDATE] = handle_stale_update

    four_part = "local__alice__test4to5__en"
    resp = await client.post(
        "/api/jobs/trigger/STALE_UPDATE",
        json={
            "repo_key": four_part,
            "params": {
                "branch": "main",
                "local_path": "/tmp/x",
                "owner": "alice", "repo": "test4to5",
                "repo_type": "local", "language": "en",
            },
        },
    )
    assert resp.status_code == 400, resp.text
    assert "5-part" in resp.text


async def test_e_stale_update_trigger_recovers_branch_from_generation_yaml(
    lifespan_client, tmp_path,
):
    """Live-demo regression: when the caller sends only `{repo_key}` for
    a 5-part branch-aware key and there is no `branch` in body /
    schedule params / history, the trigger MUST recover the branch from
    `generation.yaml` on disk via `branch_for_key`. Otherwise
    AutoUpdateCard's "Run now" 400s after the schedule was created
    without `params.branch` (the live demo hit this).
    """
    from api.job_model import JobType, make_repo_key
    from api import wiki_storage
    # Force-register STALE_UPDATE handler (Python import cache between
    # tests means the side-effect import is a no-op on the second test).
    from api import jobs as jobs_pkg
    import api.jobs.stale_update  # noqa: F401
    from api.jobs.stale_update import handle_stale_update
    jobs_pkg.JOB_HANDLERS[JobType.STALE_UPDATE] = handle_stale_update

    client = lifespan_client["client"]
    app = lifespan_client["app"]

    captured: dict = {}
    proceed = asyncio.Event()

    async def stub(job, _store):
        captured["repo_key"] = job.repo_key
        captured["params"] = job.params_dict()
        await proceed.wait()
    jobs_pkg.JOB_HANDLERS[JobType.STALE_UPDATE] = stub

    # Seed a 5-part storage dir whose generation.yaml carries the
    # human-readable branch.
    storage_dir = wiki_storage.get_storage_dir(
        "alice", "fixture", "local", "en", "release/7.6",
    )
    Path(storage_dir).mkdir(parents=True, exist_ok=True)
    wiki_storage.update_generation_yaml_safe(
        storage_dir, updates={"init": {
            "owner": "alice", "repo": "fixture", "repo_type": "local",
            "language": "en", "branch": "release/7.6",
        }},
    )
    key_5p = make_repo_key("local", "alice", "fixture", "en", "release/7.6")

    # No body params, no schedule, no history — just the 5-part key.
    resp = await client.post(
        "/api/jobs/trigger/STALE_UPDATE",
        json={"repo_key": key_5p},
    )
    assert resp.status_code == 200, resp.text

    for _ in range(40):
        if "params" in captured:
            break
        await asyncio.sleep(0.05)
    assert captured["params"]["branch"] == "release/7.6", (
        f"branch was not recovered from generation.yaml; "
        f"got {captured['params'].get('branch')!r}"
    )
    proceed.set()


async def test_e_stale_update_trigger_400_when_no_branch_resolvable(
    lifespan_client,
):
    """STALE_UPDATE with neither body.branch nor saved-schedule branch
    nor history branch → 400. No silent default."""
    # Ensure the STALE_UPDATE handler is registered for this test —
    # the lifespan_client fixture restores a possibly-empty snapshot
    # between tests, and Python's import cache means a second
    # `import api.jobs.stale_update` is a no-op (the register call ran
    # on the first test and was wiped). Force-register here.
    from api.job_model import JobType
    from api import jobs as jobs_pkg
    import api.jobs.stale_update as _su  # noqa: F401
    from api.jobs.stale_update import handle_stale_update
    jobs_pkg.JOB_HANDLERS[JobType.STALE_UPDATE] = handle_stale_update

    client = lifespan_client["client"]
    four_part = "local__alice__nobranch__en"
    resp = await client.post(
        "/api/jobs/trigger/STALE_UPDATE",
        json={"repo_key": four_part},
    )
    assert resp.status_code == 400, resp.text
    assert "branch" in resp.text.lower()
