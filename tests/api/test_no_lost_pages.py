"""No-lost-pages contract (docs/NO_LOST_PAGES_PLAN.md).

Root cause: a rate limit mid-page must PAUSE the job (RATE_LIMITED → resume),
never burn the page as a contained per-page failure — that's how job 7a804cb0
lost nacos-cli pages 7..13 in a 15-second fast-fail storm (2026-07-02).

Safety net: on successful completion the generate handler audits planned
pages vs disk and hands the executor a backfill successor job for any holes
(capped chain, token-free params, idempotency-aware).
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from api.job_model import (JobStatus, JobType, Priority, RateLimitError,
                           TriggerType, make_repo_key)

pytestmark = pytest.mark.api

OWNER, REPO, RT, LANG, BRANCH = "nolost", "nrepo", "github", "en", "main"


# ---------------------------------------------------------------------------
# Root cause: recoverable errors propagate out of the per-page loops
# ---------------------------------------------------------------------------

def _deep_job(page_id="p1"):
    from api.wiki_generator import WikiJob, PageStatus
    job = WikiJob(job_id="j-deep", owner=OWNER, repo=REPO, repo_type=RT,
                  language=LANG, branch=BRANCH, tier="large",
                  wiki_structure={"id": REPO, "title": REPO, "pages": [
                      {"id": page_id, "title": "P One", "packages": []}]},
                  pages={page_id: PageStatus(page_id=page_id, title="P One")},
                  pages_total=1)
    return job


class _Req:
    provider = "claude-code-subscription"
    model = None
    language = "en"
    tier = "large"


async def test_deep_page_rate_limit_is_job_level(tmp_path, llm_stub):
    from api.wiki_llm import deep_generate_page

    llm_stub.raise_on_call(RateLimitError(
        provider="claude-code-subscription", message="session limit"))
    job = _deep_job()
    with pytest.raises(RateLimitError):
        await deep_generate_page(
            "j-deep", job, job.wiki_structure["pages"][0], str(tmp_path),
            {}, _Req(), asyncio.Semaphore(1))
    # The page is reset for resume — NOT recorded as failed.
    assert job.pages["p1"].status == "pending"
    assert job.pages["p1"].error is None


async def test_deep_page_content_error_stays_contained(tmp_path, llm_stub):
    from api.wiki_llm import deep_generate_page

    llm_stub.raise_on_call(RuntimeError("bad JSON from LLM"))
    job = _deep_job()
    await deep_generate_page(          # must NOT raise
        "j-deep", job, job.wiki_structure["pages"][0], str(tmp_path),
        {}, _Req(), asyncio.Semaphore(1))
    assert job.pages["p1"].status == "failed"
    assert "bad JSON" in (job.pages["p1"].error or "")


async def test_gather_pages_waits_for_siblings_then_reraises():
    from api.wiki_generator import _gather_pages

    sibling_finished = asyncio.Event()

    async def slow_ok():
        await asyncio.sleep(0.05)
        sibling_finished.set()

    async def limited():
        raise RateLimitError(provider="claude-code-subscription",
                             message="quota")

    with pytest.raises(RateLimitError):
        await _gather_pages([limited(), slow_ok()])
    # Plain gather() would have raised immediately and leaked the sibling.
    assert sibling_finished.is_set()


# ---------------------------------------------------------------------------
# Safety net: completion audit + backfill successor
# ---------------------------------------------------------------------------

def _page_md(n=500):
    return "# Page\n\n" + ("content line\n" * (n // 13 + 1))


@pytest.fixture
def wiki_with_hole(tmp_wiki_root):
    """Multi-module wiki: m1 complete, m2 missing one page + one stub."""
    from api import wiki_storage
    key = make_repo_key(RT, OWNER, REPO, LANG, BRANCH)
    root = Path(wiki_storage.get_storage_dir_by_key(key))

    def module(name, planned, on_disk):
        mdir = root / "modules" / name
        (mdir / "pages").mkdir(parents=True, exist_ok=True)
        (mdir / "manifest.json").write_text(json.dumps({
            "wiki_structure": {"id": name, "title": name, "pages": [
                {"id": p, "title": p} for p in planned]}}))
        for p, size in on_disk.items():
            (mdir / "pages" / f"{p}.md").write_text(_page_md(size)[:max(size, 20)]
                                                    if size < 100 else _page_md(size))

    module("m1", ["page-1", "page-2"], {"page-1": 600, "page-2": 600})
    module("m2", ["page-1", "page-2", "page-3"],
           {"page-1": 600, "page-2": 30})          # page-2 stub, page-3 absent
    return key


def test_audit_missing_pages(wiki_with_hole):
    from api import wiki_storage
    assert wiki_storage.audit_missing_pages(wiki_with_hole) == [
        "m2:page-2", "m2:page-3"]


def test_audit_clean_and_unknown_key(tmp_wiki_root):
    from api import wiki_storage
    assert wiki_storage.audit_missing_pages(
        make_repo_key(RT, "ghost", "none", LANG, BRANCH)) == []


def test_audit_uses_manifest_tier_threshold(tmp_wiki_root):
    """A 500-char page is healthy for a small-tier module but a stub for a
    medium-tier one — the audit must apply the manifest's own tier floor
    (mirrors wiki_generator._MIN_PAGE_CHARS_BY_TIER)."""
    from api import wiki_storage
    key = make_repo_key(RT, OWNER, REPO, LANG, BRANCH)
    root = Path(wiki_storage.get_storage_dir_by_key(key))
    for name, tier in (("msmall", "small"), ("mmed", "medium")):
        mdir = root / "modules" / name
        (mdir / "pages").mkdir(parents=True, exist_ok=True)
        (mdir / "manifest.json").write_text(json.dumps({
            "tier": tier,
            "wiki_structure": {"id": name, "title": name,
                               "pages": [{"id": "page-1", "title": "p"}]}}))
        (mdir / "pages" / "page-1.md").write_text("x" * 500)
    assert wiki_storage.audit_missing_pages(key) == ["mmed:page-1"]


def test_audit_legacy_namespaced_ids_resolve_from_root(tmp_wiki_root):
    """Legacy manifests may carry namespaced ids (__repo__x, mod__x) — they
    resolve via the root-level convention regardless of which manifest
    lists them, never as literal files under the module's pages/."""
    from api import wiki_storage
    key = make_repo_key(RT, OWNER, REPO, LANG, BRANCH)
    root = Path(wiki_storage.get_storage_dir_by_key(key))
    mdir = root / "modules" / "legacy"
    (mdir / "pages").mkdir(parents=True, exist_ok=True)
    (mdir / "manifest.json").write_text(json.dumps({
        "wiki_structure": {"id": "legacy", "title": "legacy", "pages": [
            {"id": "__repo__overview", "title": "o"},
            {"id": "legacy__page-1", "title": "p"}]}}))
    (root / "pages").mkdir(parents=True, exist_ok=True)
    (root / "pages" / "overview.md").write_text(_page_md(600))
    (mdir / "pages" / "page-1.md").write_text(_page_md(600))
    assert wiki_storage.audit_missing_pages(key) == []


@pytest.fixture
def gen_store(db_path):
    from api.job_store import JobStore
    return JobStore(db_path=str(db_path))


async def _run_handler(store, key, extra_params=None, monkeypatch=None):
    from api.jobs import generate_wiki as gw

    async def ok(*, params, progress_cb):
        return None

    monkeypatch.setattr(gw, "_generate_single_repo", ok)
    job = await store.create_job(
        job_type=JobType.GENERATE_WIKI, repo_key=key,
        trigger=TriggerType.MANUAL, priority=Priority.NORMAL,
        provider="claude-code-subscription",
        params={"owner": OWNER, "repo": REPO, "repo_type": RT,
                "language": LANG, "branch": BRANCH,
                **(extra_params or {})})
    await store.transition(job.job_id, JobStatus.RUNNING)
    result = await gw.handle_generate_wiki(await store.get_job(job.job_id),
                                           store)
    return job, result


async def test_handler_returns_backfill_successor(wiki_with_hole, gen_store,
                                                  client, app, monkeypatch):
    job, result = await _run_handler(gen_store, wiki_with_hole,
                                     monkeypatch=monkeypatch)
    successor = (result or {}).get("successor")
    assert successor, "audit found holes but no successor was returned"
    assert successor["job_type"] == JobType.GENERATE_WIKI
    assert successor["repo_key"] == wiki_with_hole
    assert successor["params"]["backfill_attempt"] == 1
    assert "token" not in successor["params"]

    # The analytics fact carries the audit result.
    r = await client.get("/api/stats/events?event_type=generation.completed")
    ev = r.json()["events"]
    assert len(ev) == 1
    detail = json.loads(ev[0]["detail"])
    assert detail == {"missing_pages": 2, "pages_repaired": 0,
                      "backfill_requested": True}


async def test_handler_attempt_cap_stops_the_chain(wiki_with_hole, gen_store,
                                                   client, app, monkeypatch):
    job, result = await _run_handler(
        gen_store, wiki_with_hole, extra_params={"backfill_attempt": 2},
        monkeypatch=monkeypatch)
    assert result is None                      # holes remain, chain capped
    r = await client.get("/api/stats/events?event_type=generation.completed")
    detail = json.loads(r.json()["events"][0]["detail"])
    assert detail == {"missing_pages": 2, "pages_repaired": 0,
                      "backfill_requested": False}


async def test_handler_clean_wiki_no_successor(tmp_wiki_root, gen_store,
                                               client, app, monkeypatch):
    from api import wiki_storage
    key = make_repo_key(RT, OWNER, REPO, LANG, BRANCH)
    root = Path(wiki_storage.get_storage_dir_by_key(key))
    (root / "pages").mkdir(parents=True, exist_ok=True)
    (root / "manifest.json").write_text(json.dumps({
        "wiki_structure": {"id": REPO, "title": REPO,
                           "pages": [{"id": "a", "title": "A"}]}}))
    (root / "pages" / "a.md").write_text(_page_md(600))

    job, result = await _run_handler(gen_store, key, monkeypatch=monkeypatch)
    assert result is None


async def test_executor_enqueues_successor_after_completion(gen_store,
                                                            monkeypatch):
    """The executor half: handler result → COMPLETED → successor PENDING."""
    from api import job_executor as jx
    from api.jobs import JOB_HANDLERS

    key = make_repo_key(RT, OWNER, REPO, LANG, BRANCH)
    spec_params = {"owner": OWNER, "repo": REPO, "repo_type": RT,
                   "language": LANG, "branch": BRANCH, "backfill_attempt": 1}

    async def fake_handler(job, store):
        return {"successor": {
            "job_type": JobType.GENERATE_WIKI, "repo_key": key,
            "provider": job.provider, "priority": job.priority,
            "params": spec_params}}

    monkeypatch.setitem(JOB_HANDLERS, JobType.GENERATE_WIKI, fake_handler)
    job = await gen_store.create_job(
        job_type=JobType.GENERATE_WIKI, repo_key=key,
        trigger=TriggerType.MANUAL, priority=Priority.NORMAL,
        provider="claude-code-subscription",
        params={"owner": OWNER, "repo": REPO, "repo_type": RT,
                "language": LANG, "branch": BRANCH})
    await gen_store.transition(job.job_id, JobStatus.RUNNING)

    executor = jx.JobExecutor(gen_store)
    await executor._run(await gen_store.get_job(job.job_id))

    assert (await gen_store.get_job(job.job_id)).status == JobStatus.COMPLETED
    pending = await gen_store.list_jobs(repo_key=key,
                                        status=JobStatus.PENDING)
    assert len(pending) == 1
    s = pending[0]
    assert s.trigger == TriggerType.RETRY
    assert s.params_dict()["backfill_attempt"] == 1
    # backfill_attempt is hash-irrelevant: a user re-POST attaches to it.
    dup = await gen_store.create_job(
        job_type=JobType.GENERATE_WIKI, repo_key=key,
        trigger=TriggerType.MANUAL, priority=Priority.NORMAL,
        provider="claude-code-subscription",
        params={"owner": OWNER, "repo": REPO, "repo_type": RT,
                "language": LANG, "branch": BRANCH})
    assert dup.job_id == s.job_id


async def test_executor_successor_conflict_is_skipped_not_fatal(gen_store,
                                                                monkeypatch):
    """IdempotencyConflict on the successor create must be swallowed: the
    parent stays COMPLETED and the executor does not raise."""
    from api import job_executor as jx
    from api.job_store import IdempotencyConflict
    from api.jobs import JOB_HANDLERS

    key = make_repo_key(RT, OWNER, REPO, LANG, BRANCH)

    async def fake_handler(job, store):
        return {"successor": {
            "job_type": JobType.GENERATE_WIKI, "repo_key": key,
            "provider": job.provider, "priority": job.priority,
            "params": {"owner": OWNER, "backfill_attempt": 1}}}

    monkeypatch.setitem(JOB_HANDLERS, JobType.GENERATE_WIKI, fake_handler)
    job = await gen_store.create_job(
        job_type=JobType.GENERATE_WIKI, repo_key=key,
        trigger=TriggerType.MANUAL, priority=Priority.NORMAL,
        provider="claude-code-subscription",
        params={"owner": OWNER, "repo": REPO, "repo_type": RT,
                "language": LANG, "branch": BRANCH})
    await gen_store.transition(job.job_id, JobStatus.RUNNING)

    async def conflicting_create(**kwargs):
        raise IdempotencyConflict(existing_job_id="other-active",
                                  existing_params={})

    executor = jx.JobExecutor(gen_store)
    monkeypatch.setattr(gen_store, "create_job", conflicting_create)
    await executor._run(await gen_store.get_job(job.job_id))   # must not raise

    assert (await gen_store.get_job(job.job_id)).status == JobStatus.COMPLETED
    monkeypatch.undo()


def test_audit_requires_synthesis_for_large_tier(tmp_wiki_root):
    """A large-tier module owes the UNCONDITIONAL synthesis pages (arch +
    api-reference) even when never generated. business-flows /
    data-aggregation-patterns are conditional/best-effort and can be
    legitimately absent — never demanded. Medium/small owe none."""
    from api import wiki_storage
    key = make_repo_key(RT, OWNER, REPO, LANG, BRANCH)
    root = Path(wiki_storage.get_storage_dir_by_key(key))
    for name, tier in (("mlarge", "large"), ("mmed", "medium")):
        mdir = root / "modules" / name
        (mdir / "pages").mkdir(parents=True, exist_ok=True)
        (mdir / "manifest.json").write_text(json.dumps({
            "tier": tier,
            "wiki_structure": {"id": name, "title": name,
                               "pages": [{"id": "page-1", "title": "p"}]}}))
        (mdir / "pages" / "page-1.md").write_text("x" * 4000)
    # api-reference present; arch absent; flows/agg absent but NOT owed.
    (root / "modules" / "mlarge" / "pages" / "api-reference.md").write_text(
        "y" * 4000)
    assert wiki_storage.audit_missing_pages(key) == [
        "mlarge:architecture-overview"]


# ---------------------------------------------------------------------------
# Phase 5 synthesis: per-page containment (live finding: common lost
# business-flows + data-aggregation when api-reference came back below the
# size floor and the whole module aborted, 2026-07-02)
# ---------------------------------------------------------------------------

def _synth_job(tmp_wiki_root):
    from api import wiki_storage
    from api.wiki_generator import WikiJob
    wiki_storage.ensure_storage_dir(OWNER, REPO, RT, LANG, BRANCH)
    return WikiJob(job_id="j-synth", owner=OWNER, repo=REPO, repo_type=RT,
                   language=LANG, branch=BRANCH, tier="large",
                   wiki_structure={"id": REPO, "title": REPO, "pages": []},
                   pages={})


async def test_phase5_one_bad_page_does_not_starve_the_rest(tmp_wiki_root,
                                                            llm_stub,
                                                            monkeypatch,
                                                            tmp_path):
    from api import wiki_llm, wiki_storage
    calls = []

    async def fake(provider, model, prompt, cwd=None, **kw):
        calls.append(prompt)
        if len(calls) == 1:                 # arch → stub → save refuses
            return "too short"
        return "# Synth\n\n" + "long line of synthesis content\n" * 150

    monkeypatch.setattr(wiki_llm, "call_llm", fake)
    job = _synth_job(tmp_wiki_root)
    await wiki_llm.generate_cross_references(     # must NOT raise
        "j-synth", job, analysis_report="", request=_Req(),
        callgraph={"pkg": {"calls": ["a"], "called_by": []}},
        page_catalog={}, repo_path=str(tmp_path))

    read = lambda pid: wiki_storage.read_page(OWNER, REPO, RT, LANG, pid,
                                              BRANCH)
    assert read("architecture-overview") is None        # contained failure
    assert read("api-reference")                        # later pages fine
    assert read("business-flows")
    assert read("data-aggregation-patterns")
    assert len(calls) >= 4
    # No poisoned state from the refused stub (codex): the failed page must
    # not enter wiki_structure or the counters; the saved ones must.
    ids = [p["id"] for p in job.wiki_structure["pages"]]
    assert "architecture-overview" not in ids
    assert {"api-reference", "business-flows",
            "data-aggregation-patterns"} <= set(ids)
    assert job.pages_total == job.pages_completed == 3
    assert "architecture-overview" not in job.pages


async def test_phase5_rate_limit_propagates(tmp_wiki_root, llm_stub,
                                            monkeypatch, tmp_path):
    from api import wiki_llm

    async def limited(*a, **kw):
        raise RateLimitError(provider="claude-code-subscription",
                             message="quota")

    monkeypatch.setattr(wiki_llm, "call_llm", limited)
    job = _synth_job(tmp_wiki_root)
    with pytest.raises(RateLimitError):
        await wiki_llm.generate_cross_references(
            "j-synth", job, analysis_report="", request=_Req(),
            callgraph={}, page_catalog={}, repo_path=str(tmp_path))


async def test_data_aggregation_rate_limit_propagates(tmp_wiki_root, llm_stub,
                                                      monkeypatch, tmp_path):
    """Regression: data-agg's containment used to swallow RateLimitError."""
    from api import wiki_llm, wiki_storage
    big = "# Done\n\n" + "existing synthesis content\n" * 200
    for pid in ("architecture-overview", "api-reference"):
        wiki_storage.save_page(OWNER, REPO, RT, LANG, page_id=pid,
                               content=big, branch=BRANCH)

    async def limited(*a, **kw):
        raise RateLimitError(provider="claude-code-subscription",
                             message="quota")

    monkeypatch.setattr(wiki_llm, "call_llm", limited)
    job = _synth_job(tmp_wiki_root)
    with pytest.raises(RateLimitError):                 # was: swallowed
        await wiki_llm.generate_cross_references(
            "j-synth", job, analysis_report="", request=_Req(),
            callgraph={}, page_catalog={}, repo_path=str(tmp_path))


async def test_phase5_disk_write_failure_contained_no_poisoned_state(
        tmp_wiki_root, llm_stub, monkeypatch, tmp_path):
    """codex round-2: _save_page_md used to swallow wiki_storage.save_page
    errors — every caller then recorded a completed page with nothing on
    disk. It now re-raises; Phase 5 containment keeps it page-scoped."""
    from api import wiki_llm, wiki_storage

    async def fake(provider, model, prompt, cwd=None, **kw):
        return "# Synth\n\n" + "long line of synthesis content\n" * 150

    real_save = wiki_storage.save_page
    def failing_save(*a, **kw):
        if kw.get("page_id") == "architecture-overview":
            raise OSError("disk full")
        return real_save(*a, **kw)

    monkeypatch.setattr(wiki_llm, "call_llm", fake)
    monkeypatch.setattr(wiki_storage, "save_page", failing_save)
    job = _synth_job(tmp_wiki_root)
    await wiki_llm.generate_cross_references(     # must NOT raise
        "j-synth", job, analysis_report="", request=_Req(),
        callgraph={"pkg": {"calls": ["a"], "called_by": []}},
        page_catalog={}, repo_path=str(tmp_path))

    assert wiki_storage.read_page(OWNER, REPO, RT, LANG,
                                  "architecture-overview", BRANCH) is None
    assert wiki_storage.read_page(OWNER, REPO, RT, LANG,
                                  "api-reference", BRANCH)
    ids = [p["id"] for p in job.wiki_structure["pages"]]
    assert "architecture-overview" not in ids     # no poisoned state
    assert job.pages_total == job.pages_completed == 3


async def test_phase5_skip_path_restores_orphaned_page_to_structure(
        tmp_wiki_root, llm_stub, monkeypatch, tmp_path):
    """codex round-4: page saved to disk but process crashed before the
    manifest save → on resume the skip path must upsert wiki_structure and
    cross-cutting membership, or the page stays orphaned from navigation."""
    from api import wiki_llm, wiki_storage
    big = "# Done\n\n" + "existing synthesis content\n" * 200
    for pid in ("architecture-overview", "api-reference",
                "business-flows", "data-aggregation-patterns"):
        wiki_storage.save_page(OWNER, REPO, RT, LANG, page_id=pid,
                               content=big, branch=BRANCH)

    async def fake(provider, model, prompt, cwd=None, **kw):
        return "# Synth\n\n" + "long line of synthesis content\n" * 150

    monkeypatch.setattr(wiki_llm, "call_llm", fake)
    job = _synth_job(tmp_wiki_root)          # wiki_structure starts EMPTY
    await wiki_llm.generate_cross_references(
        "j-synth", job, analysis_report="", request=_Req(),
        callgraph={}, page_catalog={}, repo_path=str(tmp_path))

    ids = [p["id"] for p in job.wiki_structure["pages"]]
    # business-flows restores even though callgraph={} (empty) this pass.
    for pid in ("architecture-overview", "api-reference",
                "business-flows", "data-aggregation-patterns"):
        assert pid in ids, pid                       # restored to structure
        assert job.pages[pid].status == "completed"
    cc = next(s for s in job.wiki_structure.get("sections") or []
              if s["id"] == "section-cross-cutting")
    assert "architecture-overview" in cc["pages"]


# ---------------------------------------------------------------------------
# Startup audit sweep — crash-window coverage (codex chaos review): a kill
# between the parent's COMPLETED transition and the successor enqueue must
# not orphan the holes; the next startup re-audits and enqueues.
# ---------------------------------------------------------------------------

async def test_startup_sweep_skips_active_job_wikis(hygiene_wiki, gen_store,
                                               monkeypatch):
    """codex regression C2: a wiki with a RUNNING/PENDING/RATE_LIMITED job
    must NOT be repaired by the startup sweep — the executor may have
    restarted its generation and concurrent writes would race."""
    from api.jobs import generate_wiki as gw
    from api.job_model import JobType, TriggerType, Priority, JobStatus
    key, root = hygiene_wiki
    dirty = root / "modules" / "m1" / "pages" / "page-1.md"
    before = dirty.read_text()
    assert "Here is the generated" in before        # known dirt present
    job = await gen_store.create_job(
        job_type=JobType.GENERATE_WIKI, repo_key=key,
        trigger=TriggerType.MANUAL, priority=Priority.NORMAL,
        provider="claude-code-subscription",
        params={"owner": OWNER, "repo": REPO, "repo_type": RT,
                "language": LANG, "branch": BRANCH})
    await gen_store.transition(job.job_id, JobStatus.RUNNING)  # ACTIVE
    calls = []
    real = gw.repair_page_hygiene
    monkeypatch.setattr(gw, "repair_page_hygiene",
                        lambda k: calls.append(k) or real(k))
    await gw.audit_backfill_sweep(gen_store)
    assert key not in calls                          # skipped
    assert dirty.read_text() == before               # untouched


async def test_startup_sweep_repairs_wikis_without_job_history(
        hygiene_wiki, gen_store):
    """Live gap (T1a, 2026-07-03): a wiki generated before the job store
    (no GENERATE_WIKI rows) was invisible to the sweep — hygiene repair now
    walks wikis on DISK, independent of job history."""
    from api.jobs.generate_wiki import audit_backfill_sweep
    key, root = hygiene_wiki
    dirty = root / "modules" / "m1" / "pages" / "page-1.md"
    assert "Here is the generated" in dirty.read_text()
    await audit_backfill_sweep(gen_store)            # NO job rows exist
    assert "Here is the generated" not in dirty.read_text()


async def test_startup_sweep_enqueues_backfill_for_orphaned_hole(
        wiki_with_hole, gen_store):
    from api.jobs.generate_wiki import audit_backfill_sweep

    # Simulate the crash window: parent COMPLETED, holes on disk, NO
    # successor was ever created.
    job = await gen_store.create_job(
        job_type=JobType.GENERATE_WIKI, repo_key=wiki_with_hole,
        trigger=TriggerType.MANUAL, priority=Priority.NORMAL,
        provider="claude-code-subscription",
        params={"owner": OWNER, "repo": REPO, "repo_type": RT,
                "language": LANG, "branch": BRANCH})
    await gen_store.transition(job.job_id, JobStatus.RUNNING)
    await gen_store.transition(job.job_id, JobStatus.COMPLETED,
                               completed_at=None)

    assert await audit_backfill_sweep(gen_store) == 1
    pending = await gen_store.list_jobs(repo_key=wiki_with_hole,
                                        status=JobStatus.PENDING)
    assert len(pending) == 1
    s = pending[0]
    assert s.trigger == TriggerType.RETRY
    assert s.params_dict()["backfill_attempt"] == 1
    assert "token" not in s.params_dict()
    # Idempotent: second sweep attaches to the pending successor, no dup.
    assert await audit_backfill_sweep(gen_store) == 0


async def test_startup_sweep_skips_clean_capped_and_active(
        wiki_with_hole, gen_store, tmp_path):
    from api.jobs.generate_wiki import audit_backfill_sweep
    from api import wiki_storage

    # Capped: latest completed job already at attempt 2 → no requeue.
    job = await gen_store.create_job(
        job_type=JobType.GENERATE_WIKI, repo_key=wiki_with_hole,
        trigger=TriggerType.RETRY, priority=Priority.NORMAL,
        provider="claude-code-subscription",
        params={"owner": OWNER, "repo": REPO, "repo_type": RT,
                "language": LANG, "branch": BRANCH, "backfill_attempt": 2})
    await gen_store.transition(job.job_id, JobStatus.RUNNING)
    await gen_store.transition(job.job_id, JobStatus.COMPLETED,
                               completed_at=None)
    assert await audit_backfill_sweep(gen_store) == 0

    # Clean wiki: fill the holes → sweep is a no-op.
    root = Path(wiki_storage.get_storage_dir_by_key(wiki_with_hole))
    (root / "modules" / "m2" / "pages" / "page-2.md").write_text(_page_md(600))
    (root / "modules" / "m2" / "pages" / "page-3.md").write_text(_page_md(600))
    assert await audit_backfill_sweep(gen_store) == 0


def test_strip_llm_preamble_live_findings_2026_07_03():
    """Wrapper fence + preamble phrasings observed on the completed FortiNAC
    wiki: whole-page ```markdown wrapper (repo landing arch-overview) and
    'Here is the generated…' / 'I have enough…' / 'I have sufficient…'
    narration (gui/nacos synthesis pages). A page that legitimately STARTS
    with a language-tagged code block must pass through untouched."""
    from api.wiki_generator import _strip_llm_preamble

    wrapped = "```markdown\n# T — Arch\n\nbody\n```\n"
    assert _strip_llm_preamble(wrapped).startswith("# T")
    assert "```" not in _strip_llm_preamble(wrapped)

    for pre in ("Here is the generated Architecture Overview page content:",
                "I have enough verified data. Let me now generate the page.",
                "I have sufficient verified evidence. Now I'll write it:"):
        page = f"{pre}\n\n# Page\n\nbody"
        assert _strip_llm_preamble(page).lstrip().startswith("# Page"), pre

    legit = "```java\ncode\n```\n\n# Real Page\nbody\n```\n"
    assert _strip_llm_preamble(legit) == legit


def test_git_pull_timeout_env_tunable(monkeypatch):
    """Live finding 2026-07-03: the fixed 30s pull timeout guaranteed
    failure on large catch-up fetches (982k-object pack ≈ 3-5 min) and got
    mislabeled network/auth. Default is now 300s, env-overridable."""
    from api.git_log import _pull_timeout_default
    monkeypatch.delenv("PRELUDE_GIT_PULL_TIMEOUT_SECONDS", raising=False)
    assert _pull_timeout_default() == 300
    monkeypatch.setenv("PRELUDE_GIT_PULL_TIMEOUT_SECONDS", "45")
    assert _pull_timeout_default() == 45
    monkeypatch.setenv("PRELUDE_GIT_PULL_TIMEOUT_SECONDS", "bogus")
    assert _pull_timeout_default() == 300


# ---------------------------------------------------------------------------
# Audit-stage content-hygiene repair (user request 2026-07-03): head
# contamination + unclosed fences are auto-repaired, deterministically.
# ---------------------------------------------------------------------------

@pytest.fixture
def hygiene_wiki(tmp_wiki_root):
    from api import wiki_storage
    key = make_repo_key(RT, OWNER, REPO, LANG, BRANCH)
    root = Path(wiki_storage.get_storage_dir_by_key(key))
    mdir = root / "modules" / "m1" / "pages"
    mdir.mkdir(parents=True, exist_ok=True)
    (root / "pages").mkdir(parents=True, exist_ok=True)
    body = "content line\n" * 40

    # 1. whole-page ```markdown wrapper (the repo-landing live case)
    (root / "pages" / "architecture-overview.md").write_text(
        f"```markdown\n# Arch\n\n{body}```\n")
    # 2. narration preamble (gui/nacos live case)
    (mdir / "page-1.md").write_text(
        f"Here is the generated page content:\n\n---\n\n# Page One\n\n{body}")
    # 3. unclosed mermaid fence swallowing the page remainder
    (mdir / "page-2.md").write_text(
        f"# Page Two\n\n```mermaid\nerDiagram\n    A {{\n        int x\n"
        f"    }}\n\n\n## Critical Facts\n\n{body}")
    # 4. unclosed fence with NO heading after → close at EOF
    (mdir / "page-3.md").write_text(f"# Page Three\n\n{body}```java\ncode")
    # 5. clean page — must not be touched
    (mdir / "page-4.md").write_text(
        f"# Page Four\n\n```java\ncode\n```\n\n{body}")
    return key, root


def test_hygiene_repair_fixes_all_classes(hygiene_wiki):
    from api.jobs.generate_wiki import repair_page_hygiene
    key, root = hygiene_wiki
    clean_before = (root / "modules" / "m1" / "pages" / "page-4.md").read_text()

    repaired = repair_page_hygiene(key)
    assert sorted(repaired) == [
        "modules/m1/pages/page-1.md", "modules/m1/pages/page-2.md",
        "modules/m1/pages/page-3.md", "pages/architecture-overview.md"]

    arch = (root / "pages" / "architecture-overview.md").read_text()
    assert arch.startswith("# Arch") and "```" not in arch
    p1 = (root / "modules" / "m1" / "pages" / "page-1.md").read_text()
    assert p1.lstrip().startswith("# Page One")
    p2 = (root / "modules" / "m1" / "pages" / "page-2.md").read_text()
    fences2 = [ln for ln in p2.split("\n") if ln.strip().startswith("```")]
    assert len(fences2) % 2 == 0                     # balanced now
    assert p2.index("```", p2.index("erDiagram")) < p2.index("## Critical")
    p3 = (root / "modules" / "m1" / "pages" / "page-3.md").read_text()
    assert p3.rstrip().endswith("```")               # closed at EOF
    assert (root / "modules" / "m1" / "pages" / "page-4.md").read_text() \
        == clean_before                              # untouched

    assert repair_page_hygiene(key) == []            # idempotent


async def test_completion_audit_runs_hygiene_repair(hygiene_wiki, gen_store,
                                                    client, app, monkeypatch):
    """The audit stage itself repairs contamination and reports the count."""
    key, root = hygiene_wiki
    # manifest so the audit has something to walk (all pages present)
    (root / "modules" / "m1" / "manifest.json").write_text(json.dumps({
        "wiki_structure": {"id": "m1", "title": "m1", "pages": [
            {"id": f"page-{i}", "title": f"p{i}"} for i in range(1, 5)]}}))

    job, result = await _run_handler(gen_store, key, monkeypatch=monkeypatch)
    assert result is None                            # no missing pages
    r = await client.get("/api/stats/events?event_type=generation.completed")
    detail = json.loads(r.json()["events"][0]["detail"])
    assert detail["pages_repaired"] == 4
    assert detail["missing_pages"] == 0


def test_hygiene_fence_scan_is_commonmark_aware(hygiene_wiki):
    """codex: indented ``` is literal code (not a fence); an unclosed
    code-language fence closes at EOF (its body may hold col-0 # comments),
    never mid-block before a comment."""
    from api.jobs.generate_wiki import repair_page_hygiene
    key, root = hygiene_wiki
    mdir = root / "modules" / "m1" / "pages"
    body = "content line\n" * 40
    # indented backticks inside a properly closed block — balanced, no touch
    (mdir / "page-5.md").write_text(
        f"# P5\n\n```text\nexample:\n    ```\n    nested-looking\n    ```\n"
        f"```\n\n{body}")
    # unclosed PYTHON fence whose body has col-0 comments and a fake heading
    (mdir / "page-6.md").write_text(
        f"# P6\n\n{body}```python\n# not a heading, a comment\nx = 1\n")
    before5 = (mdir / "page-5.md").read_text()

    repaired = repair_page_hygiene(key)
    assert "modules/m1/pages/page-5.md" not in repaired
    assert (mdir / "page-5.md").read_text() == before5
    p6 = (mdir / "page-6.md").read_text()
    assert p6.rstrip().endswith("```")               # closed at EOF...
    assert "# not a heading" in p6.split("```python")[1].split("```")[0]
    # ...NOT before the comment line (block content intact)


def test_hygiene_closer_matches_opener_length(hygiene_wiki):
    """codex: a ````-opener needs a ≥4-backtick closer (CommonMark)."""
    from api.jobs.generate_wiki import repair_page_hygiene
    key, root = hygiene_wiki
    mdir = root / "modules" / "m1" / "pages"
    (mdir / "page-7.md").write_text(
        "# P7\n\n" + "content line\n" * 40 + "````mermaid\nerDiagram\n")
    repair_page_hygiene(key)
    assert (mdir / "page-7.md").read_text().rstrip().endswith("````")


def test_hygiene_retag_regex_no_hyphen_false_positive():
    """Regression: mermaid types are bare or space+args; a hyphenated fence
    language (```graph-tool, ```pie-chart-lib) must NOT be retagged (the old
    \\b matched at the hyphen)."""
    from api.jobs.generate_wiki import _MERMAID_TYPE_RE as R
    for bad in ("graphql", "graphviz", "graph-tool", "pie-chart-lib",
                "flowchartjs", "stateDiagram-x"):
        assert not R.match(bad), bad
    for good in ("graph TD", "sequenceDiagram", "flowchart LR",
                 "pie showData", "stateDiagram-v2", "erDiagram"):
        assert R.match(good), good


def test_hygiene_retags_mistyped_mermaid_fences(hygiene_wiki):
    """Live finding (RADIUS & AAA page): the LLM wrote ```sequenceDiagram /
    ```graph TD as the fence info — the renderer only fires Mermaid for
    info == 'mermaid', so every diagram displayed as raw text. The repair
    retags the fence and moves the type inside. ```graphql and properly
    tagged ```mermaid blocks are untouched."""
    from api.jobs.generate_wiki import repair_page_hygiene
    key, root = hygiene_wiki
    mdir = root / "modules" / "m1" / "pages"
    body = "content line\n" * 40
    (mdir / "page-8.md").write_text(
        f"# P8\n\n```sequenceDiagram\nA->>B: hi\n```\n\n"
        f"```graph TD\nA-->B\n```\n\n"
        f"```graphql\nquery {{ x }}\n```\n\n"
        f"```mermaid\nflowchart LR\nA-->B\n```\n\n{body}")

    repaired = repair_page_hygiene(key)
    assert "modules/m1/pages/page-8.md" in repaired
    s = (mdir / "page-8.md").read_text()
    assert "```sequenceDiagram" not in s and "```graph TD" not in s
    assert s.count("```mermaid") == 3               # 2 retagged + 1 original
    assert "```mermaid\nsequenceDiagram\nA->>B: hi\n```" in s
    assert "```mermaid\ngraph TD\nA-->B\n```" in s
    assert "```graphql\nquery { x }\n```" in s      # untouched
    assert repair_page_hygiene(key) == []           # idempotent


def test_hygiene_strips_catalog_echo_sections(hygiene_wiki):
    """User-reported: pages carry an echoed '## All Context Pages (…)' input
    block (the {page_catalog} from the compose/revise prompts). Both title
    variants are stripped, mid-page and at EOF; the body must look like the
    catalog ('- [' items) or the section is left alone; following content
    and fenced fake-headings are preserved."""
    from api.jobs.generate_wiki import repair_page_hygiene
    key, root = hygiene_wiki
    mdir = root / "modules" / "m1" / "pages"
    body = "content line\n" * 40
    cat = "- [Alpha](./page-1.md) — package: a\n- [Beta](./page-2.md) — package: b\n"

    # mid-page echo, next same-level heading preserved
    (mdir / "page-8.md").write_text(
        f"# P8\n\n{body}\n## All Context Pages (for cross-linking)\n\n{cat}"
        f"\n## Real Next Section\n\nkeep me\n")
    # EOF echo, cross-referencing variant, lower-level heading inside dies
    (mdir / "page-9.md").write_text(
        f"# P9\n\n{body}\n### All Context Pages (for cross-referencing)\n\n"
        f"{cat}#### sub of echo\nmore echo\n")
    # bare-title variant (no parenthetical) — live straggler page
    (mdir / "page-13.md").write_text(
        f"# P13\n\n{body}\n## All Context Pages\n{cat}")
    # same heading but NON-catalog body → untouched
    (mdir / "page-10.md").write_text(
        f"# P10\n\n{body}\n## All Context Pages (for cross-linking)\n\n"
        f"Prose explaining context pages, not a link dump.\n")
    # heading text inside a fence → untouched
    (mdir / "page-11.md").write_text(
        f"# P11\n\n```text\n## All Context Pages (for cross-linking)\n{cat}```\n\n{body}")
    before10 = (mdir / "page-10.md").read_text()
    before11 = (mdir / "page-11.md").read_text()

    repaired = repair_page_hygiene(key)
    assert "modules/m1/pages/page-8.md" in repaired
    assert "modules/m1/pages/page-9.md" in repaired
    assert "modules/m1/pages/page-13.md" in repaired
    assert "modules/m1/pages/page-10.md" not in repaired
    assert "modules/m1/pages/page-11.md" not in repaired

    p8 = (mdir / "page-8.md").read_text()
    assert "All Context Pages" not in p8
    assert "## Real Next Section" in p8 and "keep me" in p8
    p9 = (mdir / "page-9.md").read_text()
    assert "All Context Pages" not in p9 and "sub of echo" not in p9
    assert (mdir / "page-10.md").read_text() == before10
    assert (mdir / "page-11.md").read_text() == before11
    assert repair_page_hygiene(key) == []            # idempotent


def test_hygiene_catalog_echo_respects_tilde_fences(hygiene_wiki):
    """codex: a catalog-looking heading inside a ~~~ fence is code, not an
    echo — must be untouched."""
    from api.jobs.generate_wiki import repair_page_hygiene
    key, root = hygiene_wiki
    mdir = root / "modules" / "m1" / "pages"
    (mdir / "page-12.md").write_text(
        "# P12\n\n~~~text\n## All Context Pages (for cross-linking)\n"
        "- [X](./page-1.md) — package: x\n~~~\n\n" + "content line\n" * 40)
    before = (mdir / "page-12.md").read_text()
    repaired = repair_page_hygiene(key)
    assert "modules/m1/pages/page-12.md" not in repaired
    assert (mdir / "page-12.md").read_text() == before
