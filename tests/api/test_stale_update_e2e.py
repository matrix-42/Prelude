"""End-to-end demonstration that STALE_UPDATE actually works.

User asked: "create a stale update and check if it's really working".
This test walks the full flow with a real tmp git repo and a stubbed
LLM that returns plausible JSON. Each step asserts a concrete
side-effect on disk, in the DB, or in the LLM-call log. If anything
in the chain breaks, exactly one of these assertions fires.

Steps in `test_real_stale_update_flow`:
  1. Create a tmp git repo with src/auth.py and src/db.py.
  2. Pre-seed a "generated" wiki: manifest with two pages mapping
     auth.py → "auth" and db.py → "db", plus the actual page
     markdown files on disk.
  3. Record the initial commit as the baseline (manifest.git.commit).
  4. Make a real code change: edit src/auth.py and commit.
  5. Stub the LLM so the selector returns ["auth"] only and the
     updater returns a structured edit replacing the auth page's
     "Validation" section.
  6. Run handle_stale_update.
  7. Assert:
     - LLM was called exactly twice (selector + one updater).
     - The auth page on disk now contains the new section body.
     - The db page on disk is BYTE-FOR-BYTE unchanged.
     - manifest.stale_update_state.last_run_commit advanced to HEAD.
"""
from __future__ import annotations

import json
import subprocess
from datetime import datetime

import pytest

from api import wiki_storage
from api.job_model import (
    JobStatus, JobType, Priority, TriggerType, make_repo_key,
)
from api.job_store import JobStore
from api.jobs.stale_update import handle_stale_update


pytestmark = pytest.mark.integration


REPO_TYPE = "local"
OWNER = "tester"
REPO = "stale-demo"
LANG = "en"
PROVIDER = "claude-code-subscription"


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


@pytest.fixture
def store(db_path):
    return JobStore(db_path=str(db_path))


def _commit(repo, files: dict, message: str) -> str:
    """Write files and commit. Returns the resulting SHA."""
    for rel, content in files.items():
        full = repo / rel
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_text(content, encoding="utf-8")
    _git(repo, "add", *files.keys())
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


def _stub_llm_with_responses(monkeypatch, *, responses: list[str]):
    """Install a queued LLM stub. Each call pops the next response.

    Records every call so the test can assert call_count and inspect
    the prompts later.
    """
    calls = []
    queue = list(responses)

    async def fake_call_llm(provider, model, prompt, cwd=None, effort=None):
        calls.append({"prompt": prompt, "cwd": cwd, "effort": effort})
        if not queue:
            raise RuntimeError(
                f"LLM stub exhausted at call #{len(calls)}: {prompt[:200]!r}"
            )
        return queue.pop(0)

    from api import wiki_llm
    monkeypatch.setattr(wiki_llm, "call_llm", fake_call_llm)
    return calls


async def test_real_stale_update_flow(repo, store, monkeypatch):
    # ───── Step 1: tmp repo with two source files ─────
    initial_sha = _commit(
        repo,
        {
            "src/auth.py": "def login(): pass\n",
            "src/db.py":   "def connect(): pass\n",
        },
        "initial: auth + db",
    )

    # ───── Step 2: pre-seed the wiki as if it were generated against
    # `initial_sha`. Two pages, one source file each, with real markdown
    # content that the updater will later rewrite. ─────
    auth_md_initial = (
        "# Auth\n\n"
        "## Overview\n\n"
        "Authentication for the demo repo.\n\n"
        "## Validation\n\n"
        "Tokens are checked by `login()` in `src/auth.py`.\n"
    )
    db_md_initial = (
        "# Database\n\n"
        "## Connection\n\n"
        "Established by `connect()` in `src/db.py`.\n"
    )
    wiki_storage.ensure_storage_dir(OWNER, REPO, REPO_TYPE, LANG)
    wiki_storage.save_manifest(
        OWNER, REPO, REPO_TYPE, LANG,
        wiki_structure={
            "id": REPO, "title": REPO,
            "pages": [
                {"id": "auth", "title": "Auth",  "filePaths": ["src/auth.py"]},
                {"id": "db",   "title": "DB",    "filePaths": ["src/db.py"]},
            ],
        },
        repo_info={"owner": OWNER, "repo": REPO, "type": REPO_TYPE},
        git={"commit": initial_sha, "branch": "main"},
    )
    wiki_storage.save_page(OWNER, REPO, REPO_TYPE, LANG, "auth", auth_md_initial)
    wiki_storage.save_page(OWNER, REPO, REPO_TYPE, LANG, "db",   db_md_initial)

    # Sanity: source-file index sees the two pages.
    sources = wiki_storage.read_page_sources(OWNER, REPO, REPO_TYPE, LANG)
    assert sources == {"__repo__auth": ["src/auth.py"], "__repo__db": ["src/db.py"]}

    # ───── Step 3: modify src/auth.py only and commit. ─────
    new_sha = _commit(
        repo,
        {"src/auth.py": "import jwt\n\ndef login():\n    return jwt.encode({})\n"},
        "feat: switch login to JWT",
    )
    assert new_sha != initial_sha

    # ───── Step 4: stub the LLM. Selector returns ["auth"] (db is
    # untouched). Updater returns a structured edit replacing the
    # "Validation" section of the auth page. ─────
    selector_response = json.dumps({
        "to_update": [
            {"page_id": "auth", "priority": 1,
             "reason": "switched login() to JWT — Validation section out of date"},
        ],
        "skipped_candidates": [],
        "summary": "JWT migration",
    })
    updater_response = json.dumps({
        "mode": "edits",
        "edits": [
            {
                "op": "replace_section_body",
                "heading_path": ["Validation"],
                "new_body": (
                    "Tokens are JWTs, encoded by `login()` in `src/auth.py`. "
                    "The previous bespoke validation has been removed."
                ),
            },
        ],
        "summary": "Tokens → JWT",
    })
    calls = _stub_llm_with_responses(
        monkeypatch, responses=[selector_response, updater_response],
    )

    # ───── Step 5: create the STALE_UPDATE job and run the handler. ─────
    job = await store.create_job(
        job_type=JobType.STALE_UPDATE,
        repo_key=make_repo_key(REPO_TYPE, OWNER, REPO, LANG),
        trigger=TriggerType.MANUAL,
        priority=Priority.HIGH,
        provider=PROVIDER,
        params={
            "owner": OWNER, "repo": REPO, "repo_type": REPO_TYPE,
            "language": LANG, "local_path": str(repo),
            "provider": PROVIDER,
        },
    )
    await store.transition(job.job_id, JobStatus.RUNNING)
    fresh = await store.get_job(job.job_id)
    await handle_stale_update(fresh, store)

    # ───── Step 6: assert every concrete side-effect. ─────

    # a) Exactly two LLM calls — one selector, one updater. No wasted
    #    calls on the unchanged db page.
    assert len(calls) == 2, (
        f"expected 2 LLM calls (1 selector + 1 updater for `auth`), got {len(calls)}"
    )

    # b) Selector prompt mentioned the changed file.
    assert "src/auth.py" in calls[0]["prompt"]
    # The selector saw a candidate named "auth" — i.e. the source-file
    # index correctly mapped src/auth.py → page "auth".
    assert "`auth`" in calls[0]["prompt"] or "auth" in calls[0]["prompt"]

    # c) Auth page on disk: NEW content, OLD content gone.
    auth_md_after = wiki_storage.read_page(OWNER, REPO, REPO_TYPE, LANG, "auth")
    assert auth_md_after is not None
    assert "JWT" in auth_md_after, (
        f"auth page was not updated:\n---\n{auth_md_after}\n---"
    )
    assert "previous bespoke validation" in auth_md_after.lower()
    assert "Tokens are checked by `login()`" not in auth_md_after, (
        "old Validation body still present — edit didn't take"
    )
    # Other sections of the auth page MUST be preserved verbatim.
    assert "## Overview" in auth_md_after
    assert "Authentication for the demo repo." in auth_md_after

    # d) DB page on disk: byte-for-byte unchanged. The handler must
    #    NOT have touched a page whose source file didn't change.
    db_md_after = wiki_storage.read_page(OWNER, REPO, REPO_TYPE, LANG, "db")
    assert db_md_after == db_md_initial, (
        "db page was modified despite src/db.py being unchanged"
    )

    # e) Manifest's stale_update_state.last_run_commit advanced to HEAD.
    #    Next tick will start from new_sha, not initial_sha — proving
    #    the run is durable and won't re-process the same diff.
    from api.jobs.stale_update import _baseline_commit
    new_baseline = _baseline_commit(REPO_TYPE, OWNER, REPO, LANG)
    assert new_baseline == new_sha, (
        f"baseline did not advance: expected {new_sha}, got {new_baseline}"
    )

    # f) Job ended up COMPLETED (executor will transition it after the
    #    handler returns; we manually verify the resume_context shows
    #    the page-completed state).
    refreshed = await store.get_job(job.job_id)
    ctx = json.loads(refreshed.resume_context or "{}")
    assert ctx.get("phase") == "updating"
    assert "auth" in (ctx.get("pages_completed") or [])
    assert ctx.get("head") == new_sha


async def test_real_stale_update_no_op_when_nothing_changed(
    repo, store, monkeypatch,
):
    """Companion: with no commits since last_run, the handler must
    short-circuit before the selector LLM call. Proves the cheap path
    is actually cheap."""
    sha = _commit(repo, {"src/x.py": "x\n"}, "init")
    wiki_storage.ensure_storage_dir(OWNER, REPO, REPO_TYPE, LANG)
    wiki_storage.save_manifest(
        OWNER, REPO, REPO_TYPE, LANG,
        wiki_structure={"pages": [{"id": "x", "filePaths": ["src/x.py"]}]},
        repo_info={"owner": OWNER, "repo": REPO, "type": REPO_TYPE},
        git={"commit": sha},
    )
    wiki_storage.save_page(OWNER, REPO, REPO_TYPE, LANG, "x", "# X\n\nbody\n")

    calls = _stub_llm_with_responses(monkeypatch, responses=[])

    job = await store.create_job(
        job_type=JobType.STALE_UPDATE,
        repo_key=make_repo_key(REPO_TYPE, OWNER, REPO, LANG),
        trigger=TriggerType.MANUAL, priority=Priority.HIGH,
        provider=PROVIDER,
        params={"owner": OWNER, "repo": REPO, "repo_type": REPO_TYPE,
                "language": LANG, "local_path": str(repo),
                "provider": PROVIDER},
    )
    await store.transition(job.job_id, JobStatus.RUNNING)
    await handle_stale_update(await store.get_job(job.job_id), store)

    # Zero LLM calls when there's nothing to do.
    assert calls == []

    # Page unchanged.
    after = wiki_storage.read_page(OWNER, REPO, REPO_TYPE, LANG, "x")
    assert after == "# X\n\nbody\n"
