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
    assert detail == {"missing_pages": 2, "backfill_requested": True}


async def test_handler_attempt_cap_stops_the_chain(wiki_with_hole, gen_store,
                                                   client, app, monkeypatch):
    job, result = await _run_handler(
        gen_store, wiki_with_hole, extra_params={"backfill_attempt": 2},
        monkeypatch=monkeypatch)
    assert result is None                      # holes remain, chain capped
    r = await client.get("/api/stats/events?event_type=generation.completed")
    detail = json.loads(r.json()["events"][0]["detail"])
    assert detail == {"missing_pages": 2, "backfill_requested": False}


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
    """A large-tier module owes the four Phase 5 synthesis pages even when
    they were never generated (they only enter the manifest once written) —
    the audit must demand them; medium/small tiers must not (synthesis is
    not planned there)."""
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
    # One synthesis page present (big enough), three absent.
    (root / "modules" / "mlarge" / "pages" / "api-reference.md").write_text(
        "y" * 4000)
    assert wiki_storage.audit_missing_pages(key) == [
        "mlarge:architecture-overview", "mlarge:business-flows",
        "mlarge:data-aggregation-patterns"]
