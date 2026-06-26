"""Regression: multi-module orchestrator must FAIL when 0 pages produced.

Bug history (user-reported, 2026-04-30): Claude Code CLI hit a quota
wall and returned silent exit 1 on every page-generation call. The
orchestrator caught each module's exception, logged a warning, and
continued. After all 9 modules failed, run_multi_module_wiki returned
normally — outer handler saw no exception → executor's success path
fired → parent PreludeJob marked COMPLETED with `pages_completed=0`
and 9 empty module dirs on disk. The user saw "completed" in the UI
but had nothing to read.

Fix: at the end of run_multi_module_wiki, if every non-skip module
ended with pages_completed=0, raise RuntimeError. The outer handler's
exception path then transitions the parent to FAILED with the first
module's error string, surfacing the real problem.
"""
from __future__ import annotations

from pathlib import Path

import pytest

pytestmark = pytest.mark.unit


async def test_orchestrator_raises_when_all_modules_produce_zero_pages(
    tmp_path, monkeypatch,
):
    from api import wiki_orchestrator
    from api import wiki_storage
    from api.wiki_generator import WikiGenerateRequest, WikiJob, JobStatus

    monkeypatch.setattr(
        wiki_storage, "get_prelude_root", lambda: str(tmp_path)
    )

    # Stub _generate_module to simulate every module failing.
    async def fake_generate_module(module, request, repo_path, wiki_root,
                                   **kwargs):
        return {
            "module": module,
            "status": "failed",
            "pages_completed": 0,
            "wall_s": 1.0,
            "error": "Claude Code CLI failed (quota wall)",
        }
    monkeypatch.setattr(
        wiki_orchestrator, "_generate_module", fake_generate_module,
    )
    # Stub the landing-page LLM call so we don't need a real provider.
    async def fake_landing(*a, **kw):
        return None
    monkeypatch.setattr(
        wiki_orchestrator, "_generate_landing", fake_landing,
    )

    request = WikiGenerateRequest(
        owner="acme", repo="thing", repo_type="local",
        local_path=str(tmp_path / "src"), language="en", branch="main",
        provider="claude-code-subscription",
    )
    job = WikiJob(
        job_id="t1", status=JobStatus.GENERATING_PAGES,
        owner="acme", repo="thing", repo_type="local", language="en", branch="main",
    )
    modules = [
        {"name": "m1", "display_name": "m1", "tier": "small", "path": "m1",
         "file_count": 10, "content_pages": 1, "synth_pages": [],
         "pages_total": 1},
        {"name": "m2", "display_name": "m2", "tier": "small", "path": "m2",
         "file_count": 10, "content_pages": 1, "synth_pages": [],
         "pages_total": 1},
    ]

    with pytest.raises(RuntimeError) as exc_info:
        await wiki_orchestrator.run_multi_module_wiki(
            job_id="t1", job=job, request=request,
            repo_path=str(tmp_path / "src"), modules=modules,
            git_info=None,
        )
    err = str(exc_info.value).lower()
    assert "no pages" in err or "0 pages" in err
    # The first module's error string should be surfaced for diagnosis.
    assert "quota wall" in str(exc_info.value)


async def test_orchestrator_succeeds_when_at_least_one_module_produces_pages(
    tmp_path, monkeypatch,
):
    """Partial success is still success — not every module need succeed."""
    from api import wiki_orchestrator
    from api import wiki_storage
    from api.wiki_generator import WikiGenerateRequest, WikiJob, JobStatus

    monkeypatch.setattr(
        wiki_storage, "get_prelude_root", lambda: str(tmp_path)
    )

    call_log: list[str] = []
    async def fake_generate_module(module, request, repo_path, wiki_root,
                                   **kwargs):
        call_log.append(module["name"])
        if module["name"] == "ok":
            return {"module": module, "status": "completed",
                    "pages_completed": 3, "wall_s": 1.0, "error": None}
        return {"module": module, "status": "failed",
                "pages_completed": 0, "wall_s": 1.0,
                "error": "transient"}
    monkeypatch.setattr(
        wiki_orchestrator, "_generate_module", fake_generate_module,
    )
    async def fake_landing(*a, **kw):
        return None
    monkeypatch.setattr(
        wiki_orchestrator, "_generate_landing", fake_landing,
    )

    request = WikiGenerateRequest(
        owner="acme", repo="thing", repo_type="local",
        local_path=str(tmp_path / "src"), language="en", branch="main",
        provider="claude-code-subscription",
    )
    job = WikiJob(
        job_id="t2", status=JobStatus.GENERATING_PAGES,
        owner="acme", repo="thing", repo_type="local", language="en", branch="main",
    )
    modules = [
        {"name": "ok", "display_name": "ok", "tier": "small", "path": "ok",
         "file_count": 10, "content_pages": 3, "synth_pages": [],
         "pages_total": 3},
        {"name": "broken", "display_name": "broken", "tier": "small",
         "path": "broken", "file_count": 10, "content_pages": 1,
         "synth_pages": [], "pages_total": 1},
    ]

    # Should NOT raise — at least one module produced pages.
    await wiki_orchestrator.run_multi_module_wiki(
        job_id="t2", job=job, request=request,
        repo_path=str(tmp_path / "src"), modules=modules,
        git_info=None,
    )
    assert call_log == ["ok", "broken"]


async def test_orchestrator_propagates_rate_limit_error_from_module(
    tmp_path, monkeypatch,
):
    """Critical: when a per-module generate hits RateLimitError, the
    orchestrator MUST propagate it up so the executor can transition
    the parent PreludeJob to RATE_LIMITED and engage auto-resume.

    Bug history (user-reported, 2026-04-30): a real run hit the
    'monthly usage limit' wall mid-run. _generate_module's broad
    `except Exception` swallowed the RateLimitError and recorded the
    module as 'failed', the loop continued, every other module hit
    the same wall, and run_multi_module_wiki returned normally with
    `completed_pages = 13`. Outer handler saw no exception → executor
    marked the parent COMPLETED with 13/119 pages, no auto-resume.
    """
    from api import wiki_orchestrator
    from api import wiki_storage
    from api.wiki_generator import WikiGenerateRequest, WikiJob, JobStatus
    from api.job_model import RateLimitError

    monkeypatch.setattr(
        wiki_storage, "get_prelude_root", lambda: str(tmp_path)
    )
    async def fake_landing(*a, **kw): return None
    monkeypatch.setattr(
        wiki_orchestrator, "_generate_landing", fake_landing,
    )

    # Stub _generate_single_repo to raise RateLimitError on the second
    # module's invocation (simulating a quota wall mid-run).
    call_log: list[str] = []
    async def fake_single_repo(*, params, progress_cb=None):
        call_log.append(params["repo"])
        if "second" in params["repo"]:
            raise RateLimitError(
                retry_at=None, scope="provider",
                provider="claude-code-subscription",
                message="You've hit your org's monthly usage limit",
            )
    monkeypatch.setattr(
        "api.jobs.generate_wiki._generate_single_repo", fake_single_repo,
    )

    request = WikiGenerateRequest(
        owner="acme", repo="thing", repo_type="local",
        local_path=str(tmp_path / "src"), language="en", branch="main",
        provider="claude-code-subscription",
    )
    job = WikiJob(
        job_id="t", status=JobStatus.GENERATING_PAGES,
        owner="acme", repo="thing", repo_type="local", language="en", branch="main",
    )
    modules = [
        {"name": "first", "display_name": "first", "tier": "small",
         "path": "first", "file_count": 10, "content_pages": 1,
         "synth_pages": [], "pages_total": 1},
        {"name": "second", "display_name": "second", "tier": "small",
         "path": "second", "file_count": 10, "content_pages": 1,
         "synth_pages": [], "pages_total": 1},
    ]

    with pytest.raises(RateLimitError) as exc_info:
        await wiki_orchestrator.run_multi_module_wiki(
            job_id="t", job=job, request=request,
            repo_path=str(tmp_path / "src"), modules=modules,
            git_info=None,
        )
    assert "monthly usage limit" in str(exc_info.value)
    # Verify the loop exited at the second module (didn't continue past
    # it trying every remaining module on the same wall).
    assert call_log == ["thing_first", "thing_second"]


async def test_orchestrator_propagates_retryable_error_from_module(
    tmp_path, monkeypatch,
):
    """Same propagation rule for RetryableError (transient failures).
    Executor's RetryableError path schedules a backoff retry; if the
    orchestrator swallowed it, the job would just FAIL silently."""
    from api import wiki_orchestrator
    from api import wiki_storage
    from api.wiki_generator import WikiGenerateRequest, WikiJob, JobStatus
    from api.job_model import RetryableError

    monkeypatch.setattr(
        wiki_storage, "get_prelude_root", lambda: str(tmp_path)
    )
    async def fake_landing(*a, **kw): return None
    monkeypatch.setattr(
        wiki_orchestrator, "_generate_landing", fake_landing,
    )
    async def fake_single_repo(*, params, progress_cb=None):
        raise RetryableError("transient network blip")
    monkeypatch.setattr(
        "api.jobs.generate_wiki._generate_single_repo", fake_single_repo,
    )

    request = WikiGenerateRequest(
        owner="acme", repo="thing", repo_type="local",
        local_path=str(tmp_path / "src"), language="en", branch="main",
        provider="claude-code-subscription",
    )
    job = WikiJob(
        job_id="t", status=JobStatus.GENERATING_PAGES,
        owner="acme", repo="thing", repo_type="local", language="en", branch="main",
    )
    modules = [
        {"name": "m", "display_name": "m", "tier": "small", "path": "m",
         "file_count": 10, "content_pages": 1, "synth_pages": [],
         "pages_total": 1},
    ]

    with pytest.raises(RetryableError):
        await wiki_orchestrator.run_multi_module_wiki(
            job_id="t", job=job, request=request,
            repo_path=str(tmp_path / "src"), modules=modules,
            git_info=None,
        )


async def test_orchestrator_still_records_per_module_failure_for_other_errors(
    tmp_path, monkeypatch,
):
    """Non-recoverable errors (everything that isn't RateLimitError /
    RetryableError / CancelledError) should still be caught per-module
    and recorded as a partial-failure result, NOT propagated. This
    preserves the existing partial-success behavior — one bad module
    shouldn't kill the whole multi-module run."""
    from api import wiki_orchestrator
    from api import wiki_storage
    from api.wiki_generator import WikiGenerateRequest, WikiJob, JobStatus

    monkeypatch.setattr(
        wiki_storage, "get_prelude_root", lambda: str(tmp_path)
    )
    async def fake_landing(*a, **kw): return None
    monkeypatch.setattr(
        wiki_orchestrator, "_generate_landing", fake_landing,
    )

    async def fake_single_repo(*, params, progress_cb=None):
        if "broken" in params["repo"]:
            raise ValueError("one module is broken — keep going")
        # The "ok" module needs to register pages so the all-zero
        # guard doesn't fire.
        from api.wiki_generator import _jobs as _legacy_jobs, WikiJob, JobStatus as LS
        legacy_id = params["__legacy_job_id"]
        _legacy_jobs[legacy_id] = WikiJob(
            job_id=legacy_id, status=LS.COMPLETED,
            owner="acme", repo=params["repo"], repo_type="local",
            language="en", branch="main", pages_completed=2,
        )
    monkeypatch.setattr(
        "api.jobs.generate_wiki._generate_single_repo", fake_single_repo,
    )

    request = WikiGenerateRequest(
        owner="acme", repo="thing", repo_type="local",
        local_path=str(tmp_path / "src"), language="en", branch="main",
        provider="claude-code-subscription",
    )
    job = WikiJob(
        job_id="t", status=JobStatus.GENERATING_PAGES,
        owner="acme", repo="thing", repo_type="local", language="en", branch="main",
    )
    modules = [
        {"name": "ok", "display_name": "ok", "tier": "small", "path": "ok",
         "file_count": 10, "content_pages": 2, "synth_pages": [],
         "pages_total": 2},
        {"name": "broken", "display_name": "broken", "tier": "small",
         "path": "broken", "file_count": 10, "content_pages": 1,
         "synth_pages": [], "pages_total": 1},
    ]

    # Should NOT raise — partial success is still success at this level.
    await wiki_orchestrator.run_multi_module_wiki(
        job_id="t", job=job, request=request,
        repo_path=str(tmp_path / "src"), modules=modules,
        git_info=None,
    )


async def test_orchestrator_no_modules_to_generate_does_not_raise(
    tmp_path, monkeypatch,
):
    """Edge case: every module classified `skip` (no qualifying files).
    There's nothing to fail; should return cleanly without raising."""
    from api import wiki_orchestrator
    from api import wiki_storage
    from api.wiki_generator import WikiGenerateRequest, WikiJob, JobStatus

    monkeypatch.setattr(
        wiki_storage, "get_prelude_root", lambda: str(tmp_path)
    )
    async def fake_landing(*a, **kw):
        return None
    monkeypatch.setattr(
        wiki_orchestrator, "_generate_landing", fake_landing,
    )

    request = WikiGenerateRequest(
        owner="acme", repo="thing", repo_type="local",
        local_path=str(tmp_path / "src"), language="en", branch="main",
        provider="claude-code-subscription",
    )
    job = WikiJob(
        job_id="t3", status=JobStatus.GENERATING_PAGES,
        owner="acme", repo="thing", repo_type="local", language="en", branch="main",
    )
    modules = [
        {"name": "tiny", "display_name": "tiny", "tier": "skip", "path": "tiny",
         "file_count": 1, "content_pages": 0, "synth_pages": [],
         "pages_total": 0},
    ]
    # Should not raise — to_generate is empty so the new guard is bypassed.
    await wiki_orchestrator.run_multi_module_wiki(
        job_id="t3", job=job, request=request,
        repo_path=str(tmp_path / "src"), modules=modules,
        git_info=None,
    )
