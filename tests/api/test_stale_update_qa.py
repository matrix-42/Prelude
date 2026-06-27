"""QA boundary tests for `api.jobs.stale_update` (slice 12b).

IMPL ships ~18 tests in `tests/api/test_stale_update.py` covering happy
paths, no-op cases, max_pages cap, resume, error paths.

These tests target the LLM-output normalization layer where regressions
are easy to introduce silently:
- Selector output: priority clamping ([1..5]), de-dup on page_id,
  malformed-entry skipping, sort by priority.
- Updater output: empty edits is a no-op (preserves disk byte-for-byte),
  unknown mode raises, full_rewrite with empty content raises.

These import private helpers (`_run_selector`, `_update_page_in_place`)
to test the orchestration logic without driving the full handler — their
contract is small and stable enough to test directly.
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
from api.jobs.stale_update import (
    _select_pages_to_update,
    _update_page_in_place,
)


pytestmark = pytest.mark.api


REPO_TYPE = "local"
OWNER = "alice"
REPO = "myrepo"
LANG = "en"
PROVIDER = "claude-code-subscription"


# ---------------------------------------------------------------------------
# Fixtures (mirror IMPL's test_stale_update.py)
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
    (p / "f.py").write_text("x\n")
    _git(p, "add", "f.py")
    _git(p, "commit", "-q", "-m", "init")
    return p


@pytest.fixture
def store(db_path):
    return JobStore(db_path=str(db_path))


def _stub_llm(monkeypatch, response_text: str) -> list[dict]:
    calls: list[dict] = []

    async def fake_call_llm(provider, model, prompt, cwd=None, effort=None):
        calls.append({"provider": provider, "model": model,
                      "prompt": prompt, "cwd": cwd, "effort": effort})
        return response_text

    from api import wiki_llm
    monkeypatch.setattr(wiki_llm, "call_llm", fake_call_llm)
    return calls


async def _make_job(store, repo_path: str) -> PreludeJob:
    return await store.create_job(
        job_type=JobType.STALE_UPDATE,
        repo_key=make_repo_key(REPO_TYPE, OWNER, REPO, LANG, "main"),
        trigger=TriggerType.MANUAL,
        priority=Priority.NORMAL,
        provider=PROVIDER,
        params={"owner": OWNER, "repo": REPO, "repo_type": REPO_TYPE,
                "language": LANG, "local_path": repo_path,
                "provider": PROVIDER, "max_pages": 5},
    )


# ---------------------------------------------------------------------------
# Selector: priority clamped to [1..5].
# ---------------------------------------------------------------------------

async def test_selector_clamps_priority_above_5(store, repo, monkeypatch):
    """Selector LLM may return priority > 5 (e.g. 99 — "very urgent").
    Handler must clamp to 5 so the sort comparator stays sane and the
    cap-at-max_pages logic doesn't behave unpredictably.
    """
    _stub_llm(monkeypatch, json.dumps({
        "to_update": [
            {"page_id": "p1", "priority": 99, "reason": "x"},
            {"page_id": "p2", "priority": 1, "reason": "y"},
        ],
        "summary": "test",
    }))
    job = await _make_job(store, str(repo))

    selected = await _select_pages_to_update(
        job=job, repo_path=str(repo), storage_dir="/tmp",
        candidate_pages={"p1": ["f.py"], "p2": ["f.py"]},
        commits=[], changed_files=["f.py"],
        since_sha="abc", head="def",
    )
    priorities = {entry["page_id"]: entry["priority"] for entry in selected}
    assert priorities["p1"] == 5
    assert priorities["p2"] == 1


async def test_selector_clamps_priority_below_1(store, repo, monkeypatch):
    """Priority 0 or negative is clamped up to 1."""
    _stub_llm(monkeypatch, json.dumps({
        "to_update": [
            {"page_id": "p1", "priority": 0, "reason": "x"},
            {"page_id": "p2", "priority": -3, "reason": "y"},
        ],
    }))
    job = await _make_job(store, str(repo))
    selected = await _select_pages_to_update(
        job=job, repo_path=str(repo), storage_dir="/tmp",
        candidate_pages={"p1": ["f.py"], "p2": ["f.py"]},
        commits=[], changed_files=["f.py"],
        since_sha="abc", head="def",
    )
    priorities = {entry["page_id"]: entry["priority"] for entry in selected}
    assert priorities["p1"] == 1
    assert priorities["p2"] == 1


# ---------------------------------------------------------------------------
# Selector: de-dup on page_id (keeps first occurrence).
# ---------------------------------------------------------------------------

async def test_selector_dedupes_repeated_page_id(store, repo, monkeypatch):
    """If the LLM emits the same page_id twice (e.g. priority 1 then 3),
    the page is in the output once — the FIRST occurrence wins per impl.
    """
    _stub_llm(monkeypatch, json.dumps({
        "to_update": [
            {"page_id": "auth", "priority": 1, "reason": "first"},
            {"page_id": "auth", "priority": 3, "reason": "duplicate"},
            {"page_id": "db", "priority": 2, "reason": "ok"},
        ],
    }))
    job = await _make_job(store, str(repo))
    selected = await _select_pages_to_update(
        job=job, repo_path=str(repo), storage_dir="/tmp",
        candidate_pages={"auth": ["f.py"], "db": ["f.py"]},
        commits=[], changed_files=["f.py"],
        since_sha="abc", head="def",
    )
    auth_entries = [e for e in selected if e["page_id"] == "auth"]
    assert len(auth_entries) == 1, (
        f"de-dup failed; got {len(auth_entries)} entries for 'auth'"
    )
    assert auth_entries[0]["reason"] == "first", (
        "de-dup kept later occurrence; impl should keep first"
    )


# ---------------------------------------------------------------------------
# Selector: malformed entries skipped without aborting the batch.
# ---------------------------------------------------------------------------

async def test_selector_skips_malformed_entries(store, repo, monkeypatch):
    """Defensive: an LLM hallucinating a string instead of a dict, or a
    missing page_id, must be skipped — not blow up the whole selector run.
    Other valid entries continue.
    """
    _stub_llm(monkeypatch, json.dumps({
        "to_update": [
            "this is not a dict",       # not a dict
            {"priority": 1},             # missing page_id
            {"page_id": 42},             # page_id not a string
            {"page_id": "good", "priority": 2, "reason": "real"},
        ],
    }))
    job = await _make_job(store, str(repo))
    selected = await _select_pages_to_update(
        job=job, repo_path=str(repo), storage_dir="/tmp",
        candidate_pages={"good": ["f.py"]},
        commits=[], changed_files=["f.py"],
        since_sha="abc", head="def",
    )
    assert len(selected) == 1
    assert selected[0]["page_id"] == "good"


# ---------------------------------------------------------------------------
# Selector: output sorted by priority ascending (1 first), then page_id.
# ---------------------------------------------------------------------------

async def test_selector_sorts_by_priority_then_page_id(store, repo, monkeypatch):
    _stub_llm(monkeypatch, json.dumps({
        "to_update": [
            {"page_id": "z", "priority": 3, "reason": ""},
            {"page_id": "b", "priority": 1, "reason": ""},
            {"page_id": "a", "priority": 1, "reason": ""},
            {"page_id": "y", "priority": 2, "reason": ""},
        ],
    }))
    job = await _make_job(store, str(repo))
    selected = await _select_pages_to_update(
        job=job, repo_path=str(repo), storage_dir="/tmp",
        candidate_pages={pid: ["f.py"] for pid in "azby"},
        commits=[], changed_files=["f.py"],
        since_sha="abc", head="def",
    )
    assert [e["page_id"] for e in selected] == ["a", "b", "y", "z"]


# ---------------------------------------------------------------------------
# Updater: empty `edits` list is a no-op — preserves the page byte-identical.
# ---------------------------------------------------------------------------

async def test_updater_empty_edits_returns_input_unchanged(store, repo, monkeypatch):
    """When the LLM emits `mode=edits` with an empty edits list, the
    handler logs and returns the original markdown verbatim. The page on
    disk MUST NOT be rewritten — even one re-encoded newline would dirty
    git on every STALE_UPDATE poll.
    """
    _stub_llm(monkeypatch, json.dumps({
        "mode": "edits",
        "edits": [],
        "summary": "no changes needed",
    }))
    job = await _make_job(store, str(repo))
    original = "# Page\n\nbody\n"
    out = await _update_page_in_place(
        job=job, page_id="p1",
        page_path="pages/p1.md",
        existing_md=original,
        page_sources=["f.py"],
        page_diff="(diff)",
        commits=[],
        repo_path=str(repo),
        wiki_root="/tmp",
        since_sha="abc",
        head="def",
    )
    assert out == original, (
        f"empty-edits perturbed the markdown. expected {original!r}, got {out!r}"
    )


# ---------------------------------------------------------------------------
# Updater: unknown `mode` raises RuntimeError.
# ---------------------------------------------------------------------------

async def test_updater_unknown_mode_raises(store, repo, monkeypatch):
    """If the LLM returns `mode=something_else`, the handler must surface
    a RuntimeError — never silently leave the page unchanged or attempt
    to apply unknown ops.
    """
    _stub_llm(monkeypatch, json.dumps({
        "mode": "weird_new_mode",
        "summary": "what",
    }))
    job = await _make_job(store, str(repo))
    with pytest.raises(RuntimeError, match="unknown updater mode"):
        await _update_page_in_place(
            job=job, page_id="p1",
            page_path="pages/p1.md",
            existing_md="# x\n",
            page_sources=["f.py"],
            page_diff="",
            commits=[],
            repo_path=str(repo),
            wiki_root="/tmp",
            since_sha="abc", head="def",
        )


# ---------------------------------------------------------------------------
# Updater: `full_rewrite` mode with empty `content` raises.
# ---------------------------------------------------------------------------

async def test_updater_full_rewrite_empty_content_raises(store, repo, monkeypatch):
    """`full_rewrite` with content="" or whitespace-only must raise rather
    than zero out the page on disk. Defends against an LLM emitting a
    truncated response that would silently destroy the wiki page.
    """
    for empty in ("", "   ", "\n\n"):
        _stub_llm(monkeypatch, json.dumps({
            "mode": "full_rewrite",
            "content": empty,
        }))
        job = await _make_job(store, str(repo))
        with pytest.raises(RuntimeError):
            await _update_page_in_place(
                job=job, page_id="p1",
                page_path="pages/p1.md",
                existing_md="# Original\n\nbody\n",
                page_sources=["f.py"],
                page_diff="",
                commits=[],
                repo_path=str(repo),
                wiki_root="/tmp",
                since_sha="abc", head="def",
            )
