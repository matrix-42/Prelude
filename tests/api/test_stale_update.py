"""Tests for api.jobs.stale_update.

Drives the handler with:
- a real tmp git repo (created via subprocess) so changed_files_since
  and head_sha return real values,
- a real JobStore at a tmp path,
- a stubbed `wiki_llm.call_llm` so no real LLM fires.

The aim is the orchestration logic — selector parsing, max_pages cap,
no-op skip when up-to-date, resume bookkeeping, in-place edit
application — not the LLM itself.
"""
from __future__ import annotations

import json
import subprocess

import pytest

from api import wiki_storage
from api.job_model import (
    JobStatus,
    JobType,
    Priority,
    PreludeJob,
    TriggerType,
    make_repo_key,
)
from api.job_store import JobStore
from api.jobs import JOB_HANDLERS
import api.jobs.stale_update as su_mod
from api.jobs.stale_update import (
    DEFAULT_MAX_PAGES,
    _baseline_commit,
    _parse_llm_json,
    _strip_json_fence,
    handle_stale_update,
)


pytestmark = pytest.mark.api


REPO_TYPE = "local"
OWNER = "alice"
REPO = "myrepo"
LANG = "en"
PROVIDER = "claude-code-subscription"


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

def _git(repo, *args):
    return subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, check=True,
    )


@pytest.fixture
def repo(tmp_path):
    p = tmp_path / "src_repo"
    p.mkdir()
    _git(p, "init", "-q", "-b", "main")
    _git(p, "config", "user.email", "test@example.com")
    _git(p, "config", "user.name", "Tester")
    _git(p, "config", "commit.gpgsign", "false")
    return p


def _commit(repo, files: dict, message: str) -> str:
    for rel, content in files.items():
        full = repo / rel
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_text(content, encoding="utf-8")
    _git(repo, "add", *files.keys())
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


@pytest.fixture
def store(db_path):
    return JobStore(db_path=str(db_path))


@pytest.fixture
def reset_handlers():
    snapshot = dict(JOB_HANDLERS)
    yield JOB_HANDLERS
    JOB_HANDLERS.clear()
    JOB_HANDLERS.update(snapshot)


def _seed_wiki(baseline_sha: str, pages_with_sources: dict[str, list[str]],
               pages_with_content: dict[str, str]):
    """Write a manifest + page files mimicking a generated wiki."""
    wiki_storage.ensure_storage_dir(OWNER, REPO, REPO_TYPE, LANG)
    pages = [
        {"id": pid, "filePaths": srcs, "title": pid}
        for pid, srcs in pages_with_sources.items()
    ]
    wiki_storage.save_manifest(
        OWNER, REPO, REPO_TYPE, LANG,
        wiki_structure={"id": REPO, "title": REPO, "pages": pages},
        repo_info={"owner": OWNER, "repo": REPO, "type": REPO_TYPE},
        git={"commit": baseline_sha, "branch": "main"},
    )
    for pid, content in pages_with_content.items():
        wiki_storage.save_page(OWNER, REPO, REPO_TYPE, LANG, pid, content)


async def _create_job(store, *, repo_path: str, max_pages: int = 5) -> PreludeJob:
    return await store.create_job(
        job_type=JobType.STALE_UPDATE,
        repo_key=make_repo_key(REPO_TYPE, OWNER, REPO, LANG),
        trigger=TriggerType.MANUAL,
        priority=Priority.NORMAL,
        provider=PROVIDER,
        params={
            "owner": OWNER, "repo": REPO, "repo_type": REPO_TYPE, "language": LANG,
            "local_path": repo_path,
            "provider": PROVIDER,
            "max_pages": max_pages,
        },
    )


def _stub_llm(monkeypatch, responses):
    """Install a sequence of canned responses for `wiki_llm.call_llm`.

    Each call consumes the next response. Call args are recorded for
    later assertion.
    """
    calls = []
    queue = list(responses)

    async def fake_call_llm(provider, model, prompt, cwd=None, effort=None):
        calls.append({
            "provider": provider, "model": model,
            "prompt": prompt, "cwd": cwd, "effort": effort,
        })
        if not queue:
            raise RuntimeError("LLM stub exhausted")
        return queue.pop(0)

    from api import wiki_llm
    monkeypatch.setattr(wiki_llm, "call_llm", fake_call_llm)
    return calls


# ---------------------------------------------------------------------------
# JSON parsing helpers
# ---------------------------------------------------------------------------

def test_strip_json_fence_removes_code_block():
    text = "```json\n{\"a\": 1}\n```"
    assert _strip_json_fence(text) == '{"a": 1}'


def test_strip_json_fence_passthrough_when_no_fence():
    text = '{"a": 1}'
    assert _strip_json_fence(text) == '{"a": 1}'


def test_parse_llm_json_handles_preamble():
    """LLM sometimes emits a sentence before the JSON. Recover."""
    text = 'Sure, here is the JSON:\n\n{"to_update": []}\n'
    out = _parse_llm_json(text)
    assert out == {"to_update": []}


def test_parse_llm_json_raises_on_unparseable():
    with pytest.raises(json.JSONDecodeError):
        _parse_llm_json("totally not json")


# ---------------------------------------------------------------------------
# Handler registration
# ---------------------------------------------------------------------------

def test_handler_registered_for_stale_update():
    assert JOB_HANDLERS.get(JobType.STALE_UPDATE) is handle_stale_update


# ---------------------------------------------------------------------------
# Baseline commit resolution
# ---------------------------------------------------------------------------

def test_baseline_commit_uses_stale_update_state_when_present(tmp_path):
    wiki_storage.ensure_storage_dir(OWNER, REPO, REPO_TYPE, LANG)
    wiki_storage.save_manifest(
        OWNER, REPO, REPO_TYPE, LANG,
        wiki_structure={"pages": []},
        repo_info={"owner": OWNER, "repo": REPO, "type": REPO_TYPE},
        git={"commit": "original-sha"},
    )
    # Write stale_update_state into generation.yaml (the authoritative store).
    storage_dir = wiki_storage.get_storage_dir(OWNER, REPO, REPO_TYPE, LANG)
    wiki_storage.save_wiki_state(
        storage_dir,
        {"last_run_commit": "newer-sha", "last_run_at": "..."},
    )
    assert _baseline_commit(REPO_TYPE, OWNER, REPO, LANG) == "newer-sha"


def test_baseline_commit_falls_back_to_generation_commit():
    wiki_storage.ensure_storage_dir(OWNER, REPO, REPO_TYPE, LANG)
    wiki_storage.save_manifest(
        OWNER, REPO, REPO_TYPE, LANG,
        wiki_structure={"pages": []},
        repo_info={"owner": OWNER, "repo": REPO, "type": REPO_TYPE},
        git={"commit": "original-sha"},
    )
    assert _baseline_commit(REPO_TYPE, OWNER, REPO, LANG) == "original-sha"


def test_baseline_commit_none_when_no_manifest():
    assert _baseline_commit(REPO_TYPE, OWNER, REPO, LANG) is None


# ---------------------------------------------------------------------------
# Handler — no-op paths
# ---------------------------------------------------------------------------

async def test_handle_no_op_when_head_equals_baseline(repo, store, monkeypatch):
    sha = _commit(repo, {"src/auth.py": "x\n"}, "init")
    _seed_wiki(baseline_sha=sha, pages_with_sources={"auth": ["src/auth.py"]},
               pages_with_content={"auth": "# Auth\n\nbody\n"})
    job = await _create_job(store, repo_path=str(repo))
    await store.transition(job.job_id, JobStatus.RUNNING)

    calls = _stub_llm(monkeypatch, [])  # no LLM calls expected

    fresh = await store.get_job(job.job_id)
    await handle_stale_update(fresh, store)

    assert calls == []   # selector should not have been invoked
    refreshed = await store.get_job(job.job_id)
    progress = json.loads(refreshed.progress)
    assert "up to date" in progress.get("current_step", "").lower()


async def test_handle_no_op_when_diff_has_no_files(repo, store, monkeypatch):
    """Edge case: empty merge commit advances HEAD without changing files."""
    base = _commit(repo, {"src/a.py": "x\n"}, "init")
    _seed_wiki(baseline_sha=base, pages_with_sources={"a": ["src/a.py"]},
               pages_with_content={"a": "# A\n\nbody\n"})
    # Create an empty commit (advances HEAD without changing files).
    _git(repo, "commit", "--allow-empty", "-q", "-m", "empty")

    job = await _create_job(store, repo_path=str(repo))
    await store.transition(job.job_id, JobStatus.RUNNING)
    _stub_llm(monkeypatch, [])

    fresh = await store.get_job(job.job_id)
    await handle_stale_update(fresh, store)

    # Baseline should now be HEAD — next run is a clean no-op.
    new_baseline = _baseline_commit(REPO_TYPE, OWNER, REPO, LANG)
    head_sha_now = _git(repo, "rev-parse", "HEAD").stdout.strip()
    assert new_baseline == head_sha_now


# ---------------------------------------------------------------------------
# Handler — selector + updater happy path
# ---------------------------------------------------------------------------

async def test_handle_full_flow_one_page(repo, store, monkeypatch):
    base = _commit(repo, {"src/auth.py": "old impl\n"}, "init")
    _seed_wiki(
        baseline_sha=base,
        pages_with_sources={"auth": ["src/auth.py"]},
        pages_with_content={
            "auth": "# Auth\n\n## Tokens\n\nold token logic.\n",
        },
    )
    # Make a real change so changed_files_since returns something.
    _commit(repo, {"src/auth.py": "new JWT impl\n"}, "switch to JWT")

    selector_response = json.dumps({
        "to_update": [
            {"page_id": "auth", "priority": 1, "reason": "JWT"},
        ],
        "skipped_candidates": [],
        "summary": "JWT migration",
    })
    updater_response = json.dumps({
        "mode": "edits",
        "edits": [{
            "op": "replace_section_body",
            "heading_path": ["Tokens"],
            "new_body": "Now using JWT.",
        }],
        "summary": "Tokens → JWT",
    })
    calls = _stub_llm(monkeypatch, [selector_response, updater_response])

    job = await _create_job(store, repo_path=str(repo))
    await store.transition(job.job_id, JobStatus.RUNNING)
    fresh = await store.get_job(job.job_id)
    await handle_stale_update(fresh, store)

    # Selector + 1 updater = 2 LLM calls.
    assert len(calls) == 2

    # The page on disk now reflects the edit.
    new_content = wiki_storage.read_page(OWNER, REPO, REPO_TYPE, LANG, "auth")
    assert "Now using JWT." in new_content
    assert "old token logic" not in new_content


async def test_handle_caps_at_max_pages(repo, store, monkeypatch):
    base = _commit(repo, {
        "src/p1.py": "1\n", "src/p2.py": "2\n", "src/p3.py": "3\n",
        "src/p4.py": "4\n", "src/p5.py": "5\n", "src/p6.py": "6\n",
        "src/p7.py": "7\n",
    }, "init")
    pages_with_sources = {f"p{i}": [f"src/p{i}.py"] for i in range(1, 8)}
    pages_with_content = {f"p{i}": f"# P{i}\n\n## A\n\nbody\n" for i in range(1, 8)}
    _seed_wiki(baseline_sha=base, pages_with_sources=pages_with_sources,
               pages_with_content=pages_with_content)
    # Touch every source file so all 7 are candidates.
    _commit(repo, {f"src/p{i}.py": f"changed {i}\n" for i in range(1, 8)},
            "touch all")

    selector_resp = json.dumps({
        "to_update": [
            {"page_id": f"p{i}", "priority": i, "reason": "x"}
            for i in range(1, 8)
        ],
        "summary": "all 7 affected",
    })
    # Only the first 3 should fire updaters (max_pages=3).
    updater_resp = json.dumps({
        "mode": "edits",
        "edits": [{"op": "replace_section_body", "heading_path": ["A"],
                   "new_body": "x"}],
        "summary": "x",
    })
    calls = _stub_llm(monkeypatch, [selector_resp, updater_resp, updater_resp,
                                    updater_resp])

    job = await _create_job(store, repo_path=str(repo), max_pages=3)
    await store.transition(job.job_id, JobStatus.RUNNING)
    fresh = await store.get_job(job.job_id)
    await handle_stale_update(fresh, store)

    # 1 selector + 3 updaters.
    assert len(calls) == 4


# ---------------------------------------------------------------------------
# Handler — full_rewrite path
# ---------------------------------------------------------------------------

async def test_handle_full_rewrite_replaces_page_content(repo, store, monkeypatch):
    base = _commit(repo, {"src/auth.py": "old\n"}, "init")
    _seed_wiki(baseline_sha=base, pages_with_sources={"auth": ["src/auth.py"]},
               pages_with_content={"auth": "# Auth\n\nold body\n"})
    _commit(repo, {"src/auth.py": "totally new\n"}, "rewrite")

    selector_resp = json.dumps({
        "to_update": [{"page_id": "auth", "priority": 1, "reason": "rewrite"}],
        "summary": "rewrite",
    })
    updater_resp = json.dumps({
        "mode": "full_rewrite",
        "content": "# Auth\n\nWritten from scratch.\n",
        "summary": "full rewrite",
    })
    _stub_llm(monkeypatch, [selector_resp, updater_resp])

    job = await _create_job(store, repo_path=str(repo))
    await store.transition(job.job_id, JobStatus.RUNNING)
    await handle_stale_update(await store.get_job(job.job_id), store)

    new = wiki_storage.read_page(OWNER, REPO, REPO_TYPE, LANG, "auth")
    assert "Written from scratch" in new
    assert "old body" not in new


# ---------------------------------------------------------------------------
# Handler — selector empty result
# ---------------------------------------------------------------------------

async def test_handle_selector_returns_empty_advances_baseline(
    repo, store, monkeypatch,
):
    """Selector says 'nothing semantically affected'. Baseline advances
    so we don't re-investigate the same diff next tick."""
    base = _commit(repo, {"src/auth.py": "x\n"}, "init")
    _seed_wiki(baseline_sha=base, pages_with_sources={"auth": ["src/auth.py"]},
               pages_with_content={"auth": "# Auth\n\nbody\n"})
    _commit(repo, {"src/auth.py": "x  # cosmetic\n"}, "comment only")

    selector_resp = json.dumps({"to_update": [], "summary": "cosmetic only"})
    calls = _stub_llm(monkeypatch, [selector_resp])

    job = await _create_job(store, repo_path=str(repo))
    await store.transition(job.job_id, JobStatus.RUNNING)
    await handle_stale_update(await store.get_job(job.job_id), store)

    # Only selector ran; no updater calls.
    assert len(calls) == 1
    # Baseline advanced.
    new_head = _git(repo, "rev-parse", "HEAD").stdout.strip()
    assert _baseline_commit(REPO_TYPE, OWNER, REPO, LANG) == new_head


# ---------------------------------------------------------------------------
# Handler — error paths
# ---------------------------------------------------------------------------

async def test_handle_raises_when_local_path_missing(store):
    job = await store.create_job(
        job_type=JobType.STALE_UPDATE,
        repo_key=make_repo_key(REPO_TYPE, OWNER, REPO, LANG),
        trigger=TriggerType.MANUAL, priority=Priority.NORMAL,
        provider=PROVIDER,
        params={"owner": OWNER, "repo": REPO, "repo_type": REPO_TYPE,
                "language": LANG, "provider": PROVIDER},
    )
    await store.transition(job.job_id, JobStatus.RUNNING)
    fresh = await store.get_job(job.job_id)
    with pytest.raises(RuntimeError, match="local_path"):
        await handle_stale_update(fresh, store)


async def test_handle_raises_when_repo_path_not_a_git_repo(tmp_path, store):
    plain = tmp_path / "not_a_repo"
    plain.mkdir()
    _seed_wiki(baseline_sha="abc",
               pages_with_sources={"a": ["x.py"]},
               pages_with_content={"a": "# A\nbody\n"})
    job = await _create_job(store, repo_path=str(plain))
    await store.transition(job.job_id, JobStatus.RUNNING)
    fresh = await store.get_job(job.job_id)
    with pytest.raises(RuntimeError, match="git repo"):
        await handle_stale_update(fresh, store)


async def test_handle_raises_when_no_baseline_in_manifest(repo, store, monkeypatch):
    """No git block in manifest → baseline is None → handler raises."""
    _commit(repo, {"src/a.py": "x\n"}, "init")
    # Save a manifest WITHOUT git.commit.
    wiki_storage.ensure_storage_dir(OWNER, REPO, REPO_TYPE, LANG)
    wiki_storage.save_manifest(
        OWNER, REPO, REPO_TYPE, LANG,
        wiki_structure={"pages": []},
        repo_info={"owner": OWNER, "repo": REPO, "type": REPO_TYPE},
        git=None,
    )
    job = await _create_job(store, repo_path=str(repo))
    await store.transition(job.job_id, JobStatus.RUNNING)
    fresh = await store.get_job(job.job_id)
    with pytest.raises(RuntimeError, match="baseline commit"):
        await handle_stale_update(fresh, store)


# ---------------------------------------------------------------------------
# Handler — resume bookkeeping
# ---------------------------------------------------------------------------

async def test_handle_resume_skips_already_completed_pages(
    repo, store, monkeypatch,
):
    """Simulate a resumed run by pre-populating resume_context with
    pages_completed and selected. Updater should fire only for the
    remaining page."""
    base = _commit(repo, {"src/a.py": "old\n", "src/b.py": "old\n"}, "init")
    _seed_wiki(
        baseline_sha=base,
        pages_with_sources={"a": ["src/a.py"], "b": ["src/b.py"]},
        pages_with_content={
            "a": "# A\n\n## X\n\nold\n",
            "b": "# B\n\n## X\n\nold\n",
        },
    )
    _commit(repo, {"src/a.py": "new\n", "src/b.py": "new\n"}, "change both")

    # Pre-cache the selector result via resume_context — tests the
    # short-circuit path.
    job = await _create_job(store, repo_path=str(repo))
    selected = [
        {"page_id": "a", "priority": 1, "reason": ""},
        {"page_id": "b", "priority": 2, "reason": ""},
    ]
    await store.update_resume_context(job.job_id, {
        "phase": "updating",
        "selected": selected,
        "pages_completed": ["a"],   # simulating: page a was already updated last run
    })
    await store.transition(job.job_id, JobStatus.RUNNING)

    # Only one updater call expected (for page b).
    updater_resp = json.dumps({
        "mode": "edits",
        "edits": [{"op": "replace_section_body", "heading_path": ["X"],
                   "new_body": "new"}],
        "summary": "x",
    })
    calls = _stub_llm(monkeypatch, [updater_resp])

    fresh = await store.get_job(job.job_id)
    await handle_stale_update(fresh, store)

    # No selector call (cached); one updater call (for b only).
    assert len(calls) == 1
    # Page b was updated; page a was NOT touched in this run.
    assert "new" in wiki_storage.read_page(OWNER, REPO, REPO_TYPE, LANG, "b")
    assert "old" in wiki_storage.read_page(OWNER, REPO, REPO_TYPE, LANG, "a")


# ---------------------------------------------------------------------------
# DEFAULT_MAX_PAGES constant
# ---------------------------------------------------------------------------

def test_default_max_pages_is_10():
    assert DEFAULT_MAX_PAGES == 10


# ---------------------------------------------------------------------------
# git pull integration
# ---------------------------------------------------------------------------

async def test_pull_called_before_baseline(repo, store, monkeypatch):
    """pull() is called at the start of handler, before the baseline check."""
    import api.git_log as git_log_mod
    pull_calls = []

    def fake_pull(path):
        pull_calls.append(path)
        return True

    monkeypatch.setattr(git_log_mod, "pull", fake_pull)
    # Also patch import alias in stale_update module.
    import api.jobs.stale_update as su
    monkeypatch.setattr(su, "_git_pull", fake_pull)

    # Use same HEAD as baseline so handler exits early (no-op) after pull.
    sha = _commit(repo, {"src/auth.py": "x\n"}, "init")
    _seed_wiki(baseline_sha=sha,
               pages_with_sources={"auth": ["src/auth.py"]},
               pages_with_content={"auth": "# Auth\n\nbody\n"})
    job = await _create_job(store, repo_path=str(repo))
    await store.transition(job.job_id, JobStatus.RUNNING)
    _stub_llm(monkeypatch, [])

    await handle_stale_update(await store.get_job(job.job_id), store)

    assert len(pull_calls) == 1
    assert pull_calls[0] == str(repo)


async def test_pull_failure_does_not_block_run(repo, store, monkeypatch):
    """pull() returning False must not prevent the handler from proceeding."""
    import api.jobs.stale_update as su
    monkeypatch.setattr(su, "_git_pull", lambda path: False)

    base = _commit(repo, {"src/auth.py": "old\n"}, "init")
    _seed_wiki(
        baseline_sha=base,
        pages_with_sources={"auth": ["src/auth.py"]},
        pages_with_content={"auth": "# Auth\n\n## Body\n\nold content.\n"},
    )
    _commit(repo, {"src/auth.py": "new impl\n"}, "update auth")

    selector_resp = json.dumps({
        "to_update": [{"page_id": "auth", "priority": 1, "reason": "changed"}],
        "summary": "auth changed",
    })
    updater_resp = json.dumps({
        "mode": "edits",
        "edits": [{"op": "replace_section_body", "heading_path": ["Body"],
                   "new_body": "new content."}],
        "summary": "updated body",
    })
    _stub_llm(monkeypatch, [selector_resp, updater_resp])

    job = await _create_job(store, repo_path=str(repo))
    await store.transition(job.job_id, JobStatus.RUNNING)
    await handle_stale_update(await store.get_job(job.job_id), store)

    # Despite pull failing, the page update should have completed.
    content = wiki_storage.read_page(OWNER, REPO, REPO_TYPE, LANG, "auth")
    assert "new content." in content


# ---------------------------------------------------------------------------
# Phase C — cross-module page selection
# ---------------------------------------------------------------------------

async def test_phase_c_skipped_when_no_repo_pages_dir(repo, store, monkeypatch):
    """When there are no __repo__*.md files, Phase C must not fire an extra LLM call.
    The flow is: 1 selector call + 1 updater call = exactly 2 LLM calls."""
    base = _commit(repo, {"src/auth.py": "old\n"}, "init")
    _seed_wiki(
        baseline_sha=base,
        pages_with_sources={"auth": ["src/auth.py"]},
        pages_with_content={"auth": "# Auth\n\n## Body\n\nold.\n"},
    )
    _commit(repo, {"src/auth.py": "new\n"}, "change auth")

    selector_resp = json.dumps({
        "to_update": [{"page_id": "auth", "priority": 1, "reason": "changed"}],
        "summary": "auth changed",
    })
    updater_resp = json.dumps({
        "mode": "edits",
        "edits": [{"op": "replace_section_body", "heading_path": ["Body"],
                   "new_body": "new."}],
        "summary": "updated",
    })
    calls = _stub_llm(monkeypatch, [selector_resp, updater_resp])

    job = await _create_job(store, repo_path=str(repo))
    await store.transition(job.job_id, JobStatus.RUNNING)
    await handle_stale_update(await store.get_job(job.job_id), store)

    # Exactly 2 calls: selector + updater. Phase C cross-module selector not called.
    assert len(calls) == 2


async def test_phase_c_selector_called_when_repo_pages_exist(repo, store, monkeypatch):
    """When __repo__*.md synthesis pages exist in pages/, Phase C fires and
    the cross-module selector + updater are called — 4 LLM calls total.

    Storage note:
    - `_select_cross_module_pages` detects synthesis pages by looking for
      filenames matching `__repo__*.md` in `pages/`.
    - `read_page("__repo__arch")` resolves via `_resolve_multi_page_path` to
      `pages/arch.md` (strips the `__repo__` prefix).
    - `save_page("__repo__arch", new_md)` writes to `pages/repo__arch.md`
      (via `_safe_filename` which strips leading underscores).

    So we need BOTH files:
    - `pages/__repo__arch.md`  — triggers Phase C detection
    - `pages/arch.md`           — provides content for `read_page`
    And we assert the updated content ends up in `pages/repo__arch.md`.
    """
    import os
    from pathlib import Path

    base = _commit(repo, {"src/auth.py": "old auth\n"}, "init")
    _seed_wiki(
        baseline_sha=base,
        pages_with_sources={"auth": ["src/auth.py"]},
        pages_with_content={"auth": "# Auth\n\n## Body\n\nold.\n"},
    )
    _commit(repo, {"src/auth.py": "new auth\n"}, "change auth")

    storage_dir = wiki_storage.get_storage_dir(OWNER, REPO, REPO_TYPE, LANG)
    pages_dir = Path(storage_dir) / "pages"
    pages_dir.mkdir(parents=True, exist_ok=True)

    # File for `_select_cross_module_pages` detection (`__repo__*.md`).
    sentinel_path = pages_dir / "__repo__arch.md"
    sentinel_path.write_text("# Arch (sentinel)\n", encoding="utf-8")

    # File for `read_page("__repo__arch")` → `pages/arch.md`.
    content_path = pages_dir / "arch.md"
    content_path.write_text("# Arch\n\n## Overview\n\nold arch.\n", encoding="utf-8")

    selector_resp = json.dumps({
        "to_update": [{"page_id": "auth", "priority": 1, "reason": "changed"}],
        "summary": "auth changed",
    })
    updater_resp = json.dumps({
        "mode": "edits",
        "edits": [{"op": "replace_section_body", "heading_path": ["Body"],
                   "new_body": "new."}],
        "summary": "updated",
    })
    cross_selector_resp = json.dumps({
        "to_update": [
            {"page_id": "__repo__arch", "priority": 1, "reason": "arch change"},
        ],
        "summary": "update arch",
    })
    cross_updater_resp = json.dumps({
        "mode": "full_rewrite",
        "content": "# Arch\n\n## Overview\n\nnew arch.\n",
        "summary": "updated arch",
    })
    calls = _stub_llm(monkeypatch, [
        selector_resp, updater_resp, cross_selector_resp, cross_updater_resp,
    ])

    job = await _create_job(store, repo_path=str(repo))
    await store.transition(job.job_id, JobStatus.RUNNING)
    await handle_stale_update(await store.get_job(job.job_id), store)

    # 4 LLM calls: selector + updater(auth) + cross-module-selector + cross-updater(__repo__arch)
    assert len(calls) == 4

    # `save_page("__repo__arch", ...)` goes through `_safe_filename` which strips
    # leading underscores: "__repo__arch" → "repo__arch", so the file is repo__arch.md.
    updated_path = pages_dir / "repo__arch.md"
    assert updated_path.exists(), (
        f"expected {updated_path} to be written by save_page; "
        f"pages dir contains: {list(pages_dir.iterdir())}"
    )
    arch_content = updated_path.read_text(encoding="utf-8")
    assert "new arch." in arch_content


async def test_max_pages_param_from_job(repo, store, monkeypatch):
    """job.params['max_pages'] caps the number of updater calls.

    When the selector returns 3 pages but max_pages=2, only 2 updater
    calls should fire (not 3).
    """
    base = _commit(repo, {
        "src/p1.py": "1\n", "src/p2.py": "2\n", "src/p3.py": "3\n",
    }, "init")
    _seed_wiki(
        baseline_sha=base,
        pages_with_sources={f"p{i}": [f"src/p{i}.py"] for i in range(1, 4)},
        pages_with_content={f"p{i}": f"# P{i}\n\n## A\n\nbody\n" for i in range(1, 4)},
    )
    _commit(repo, {f"src/p{i}.py": f"changed {i}\n" for i in range(1, 4)}, "touch all")

    selector_resp = json.dumps({
        "to_update": [
            {"page_id": "p1", "priority": 1, "reason": "x"},
            {"page_id": "p2", "priority": 2, "reason": "x"},
            {"page_id": "p3", "priority": 3, "reason": "x"},
        ],
        "summary": "all 3 affected",
    })
    updater_resp = json.dumps({
        "mode": "edits",
        "edits": [{"op": "replace_section_body", "heading_path": ["A"],
                   "new_body": "updated"}],
        "summary": "updated",
    })
    # Provide only 2 updater responses; a 3rd would exhaust the stub.
    calls = _stub_llm(monkeypatch, [selector_resp, updater_resp, updater_resp])

    job = await _create_job(store, repo_path=str(repo), max_pages=2)
    await store.transition(job.job_id, JobStatus.RUNNING)
    await handle_stale_update(await store.get_job(job.job_id), store)

    # 1 selector + 2 updaters = 3 total (not 4 which would happen with max_pages=3)
    assert len(calls) == 3
