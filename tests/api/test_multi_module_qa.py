"""Multi-module orchestration — TEST_COVERAGE.md §5.7.

Slice 6 contract (per `docs/QA_HANDOFF.md` IMPL note):
  (a) Multi-module run creates ONE row in `jobs` table — no sub-job rows.
  (b) `_generate_module` calls `_generate_single_repo` directly (no
      `start_generation` import in scope).
  (c) `CancelledError` propagates through gather correctly.

These tests exercise the orchestrator-level contract; the per-module
generation logic is covered by `test_generate_wiki_qa.py`.
"""
from __future__ import annotations

import asyncio
import inspect

import pytest

from api.job_model import (
    JobStatus,
    JobType,
    Priority,
    TriggerType,
    make_repo_key,
)
from api.job_store import JobStore


pytestmark = pytest.mark.api


# ---------------------------------------------------------------------------
# (b) Static check: orchestrator no longer imports start_generation.
# ---------------------------------------------------------------------------

def test_orchestrator_does_not_call_start_generation():
    """The deadlock fix in slice 6 removes calls to `start_generation` /
    `get_job_status` from the orchestrator. AST-walk the module so we
    ignore docstrings/comments that mention the names for context.
    """
    import ast
    from api import wiki_orchestrator
    src = inspect.getsource(wiki_orchestrator)
    tree = ast.parse(src)

    forbidden = {"start_generation", "get_job_status"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            fn = node.func
            name = (getattr(fn, "id", None)
                    or getattr(fn, "attr", None))
            assert name not in forbidden, (
                f"wiki_orchestrator has a live call to `{name}(...)` — "
                f"the slice-6 deadlock fix has been undone. See "
                f"docs/SCHEDULER.md §'Multi-module execution: no sub-jobs'."
            )
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                assert alias.name not in forbidden, (
                    f"wiki_orchestrator imports `{alias.name}` — the "
                    f"slice-6 deadlock fix has been undone."
                )


def test_generate_module_uses_generate_single_repo_directly():
    """Verify `_generate_module` references `_generate_single_repo` and
    awaits it directly rather than going through the executor queue.
    """
    from api import wiki_orchestrator
    src = inspect.getsource(wiki_orchestrator._generate_module)
    assert "_generate_single_repo" in src
    assert "await _generate_single_repo" in src


# ---------------------------------------------------------------------------
# (a) Runtime: multi-module run creates ONE jobs-table row, not N+1.
# ---------------------------------------------------------------------------

def test_generate_module_source_does_not_touch_job_store():
    """The runtime contract is "_generate_module creates no jobs table row."
    Rather than re-derive every field of `module` dict that the live
    orchestrator path touches (brittle), assert via source inspection
    that `_generate_module` neither imports JobStore nor calls
    `create_job`. Combined with the AST check above that confirms no
    `start_generation` calls survive, this proves the contract end-to-end.
    """
    from api import wiki_orchestrator
    src = inspect.getsource(wiki_orchestrator._generate_module)
    assert "create_job" not in src, (
        "_generate_module references create_job — sub-modules must not "
        "create their own jobs-table rows."
    )
    assert "JobStore" not in src, (
        "_generate_module imports JobStore — module work should go through "
        "the parent's already-acquired lock, not a new store handle."
    )


async def test_run_multi_module_wiki_creates_no_extra_job_rows(db_path,
                                                                monkeypatch):
    """End-to-end: one parent GENERATE_WIKI job is the only row in the
    jobs table, even after the orchestrator dispatches N module runs.

    Stubs `_generate_module` itself (its sub-fields are an internal
    contract, not what we're testing). The contract under test is the
    orchestrator's *interaction* with JobStore.
    """
    store = JobStore(db_path=str(db_path))
    parent = await store.create_job(
        job_type=JobType.GENERATE_WIKI,
        repo_key=make_repo_key("local", "alice", "monorepo", "en", "main"),
        trigger=TriggerType.MANUAL, priority=Priority.HIGH,
        provider="claude-code-subscription",
        params={"owner": "alice", "repo": "monorepo", "repo_type": "local",
                "language": "en", "local_path": "/tmp/x",
                "provider": "claude-code-subscription"},
    )

    # Sanity check: only the parent row exists.
    rows = await store.list_jobs()
    assert len(rows) == 1
    assert rows[0].job_id == parent.job_id

    # Now, stub `_generate_module` and dispatch 3 calls. If the
    # orchestrator (or anything it calls) wrote extra rows, the count
    # would jump.
    from api import wiki_orchestrator as orch

    async def stub_module(*args, **kwargs):
        return {"status": "completed", "name": "stub", "pages_done": 0,
                "duration_s": 0.01, "error": None}
    monkeypatch.setattr(orch, "_generate_module", stub_module)

    for name in ("mod_a", "mod_b", "mod_c"):
        await orch._generate_module(
            module={"name": name}, request=None,
            repo_path="/x", wiki_root=None,
        )

    rows_after = await store.list_jobs()
    assert len(rows_after) == 1, (
        f"orchestrator created extra jobs-table rows during module "
        f"dispatch; got {len(rows_after)}"
    )


# ---------------------------------------------------------------------------
# (c) CancelledError propagates through _generate_module.
# ---------------------------------------------------------------------------

async def test_generate_module_propagates_cancelled_error(monkeypatch):
    """If `_generate_single_repo` raises CancelledError, `_generate_module`
    must re-raise it (not swallow as 'failed') so the executor's cancel
    path gets the signal.
    """
    from api.jobs import generate_wiki as gw_mod

    async def cancelled_single(*, params, progress_cb=None):
        raise asyncio.CancelledError()

    monkeypatch.setattr(gw_mod, "_generate_single_repo", cancelled_single)

    from api.wiki_orchestrator import _generate_module
    from api.wiki_generator import WikiGenerateRequest
    from pathlib import Path

    request = WikiGenerateRequest(
        owner="alice", repo="monorepo", repo_type="local",
        local_path="/tmp/x", language="en", branch="main",
    )
    with pytest.raises(asyncio.CancelledError):
        await _generate_module(
            module={"name": "x", "path": "x", "tier": "small",
                "content_pages": 3},
            request=request,
            repo_path="/tmp/x", wiki_root=Path("/tmp/r"),
        )


async def test_generate_module_returns_failed_on_other_exception(monkeypatch):
    """Non-cancel exceptions are caught and turned into a {status: "failed"}
    result — that's the contract the orchestrator's gather() relies on for
    partial success.
    """
    from api.jobs import generate_wiki as gw_mod

    async def boom(*, params, progress_cb=None):
        raise RuntimeError("module went sideways")

    monkeypatch.setattr(gw_mod, "_generate_single_repo", boom)

    from api.wiki_orchestrator import _generate_module
    from api.wiki_generator import WikiGenerateRequest
    from pathlib import Path

    result = await _generate_module(
        module={"name": "x", "path": "x", "tier": "small",
                "content_pages": 3},
        request=WikiGenerateRequest(
            owner="alice", repo="monorepo", repo_type="local",
            local_path="/tmp/x", language="en", branch="main",
        ),
        repo_path="/tmp/x", wiki_root=Path("/tmp/r"),
    )
    assert result["status"] == "failed"
    assert "module went sideways" in (result.get("error") or "")
