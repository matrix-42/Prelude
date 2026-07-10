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
from api.git_log import PullStatus
from api.job_model import (
    JobStatus,
    JobType,
    Priority,
    PreludeJob,
    RetryableError,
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
    wiki_storage.ensure_storage_dir(OWNER, REPO, REPO_TYPE, LANG, "main")
    pages = [
        {"id": pid, "filePaths": srcs, "title": pid}
        for pid, srcs in pages_with_sources.items()
    ]
    wiki_storage.save_manifest(
        OWNER, REPO, REPO_TYPE, LANG,
        wiki_structure={"id": REPO, "title": REPO, "pages": pages},
        repo_info={"owner": OWNER, "repo": REPO, "type": REPO_TYPE},
        git={"commit": baseline_sha, "branch": "main"}, branch="main",
    )
    for pid, content in pages_with_content.items():
        wiki_storage.save_page(OWNER, REPO, REPO_TYPE, LANG, pid, content, "main")


async def _create_job(store, *, repo_path: str, max_pages: int = 5) -> PreludeJob:
    return await store.create_job(
        job_type=JobType.STALE_UPDATE,
        repo_key=make_repo_key(REPO_TYPE, OWNER, REPO, LANG, "main"),
        trigger=TriggerType.MANUAL,
        priority=Priority.NORMAL,
        provider=PROVIDER,
        params={
            "owner": OWNER, "repo": REPO, "repo_type": REPO_TYPE, "language": LANG,
            "local_path": repo_path,
            "branch": "main",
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


def test_parse_llm_json_handles_trailing_prose():
    """LLM sometimes emits the JSON then a trailing explanation (whose own
    braces broke the old first-{/last-} fallback with 'Extra data'). The
    first JSON value must still be recovered. (Live conflict-reconcile bug.)
    """
    text = '{"verdict": "fix", "mode": "replace"}\n\nNote: I changed {this} section.'
    out = _parse_llm_json(text)
    assert out == {"verdict": "fix", "mode": "replace"}


def test_parse_llm_json_handles_preamble_and_trailing():
    text = 'Here is the result:\n{"verdict": "no_discrepancy"}\nDone.'
    assert _parse_llm_json(text) == {"verdict": "no_discrepancy"}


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
    wiki_storage.ensure_storage_dir(OWNER, REPO, REPO_TYPE, LANG, "main")
    wiki_storage.save_manifest(
        OWNER, REPO, REPO_TYPE, LANG,
        wiki_structure={"pages": []},
        repo_info={"owner": OWNER, "repo": REPO, "type": REPO_TYPE},
        git={"commit": "original-sha"}, branch="main",
    )
    # Write stale_update_state into generation.yaml (the authoritative store).
    storage_dir = wiki_storage.get_storage_dir(OWNER, REPO, REPO_TYPE, LANG, "main")
    wiki_storage.save_wiki_state(
        storage_dir,
        {"last_run_commit": "newer-sha", "last_run_at": "..."},
    )
    assert _baseline_commit(REPO_TYPE, OWNER, REPO, LANG, "main") == "newer-sha"


def test_baseline_commit_falls_back_to_generation_commit():
    wiki_storage.ensure_storage_dir(OWNER, REPO, REPO_TYPE, LANG, "main")
    wiki_storage.save_manifest(
        OWNER, REPO, REPO_TYPE, LANG,
        wiki_structure={"pages": []},
        repo_info={"owner": OWNER, "repo": REPO, "type": REPO_TYPE},
        git={"commit": "original-sha"}, branch="main",
    )
    assert _baseline_commit(REPO_TYPE, OWNER, REPO, LANG, "main") == "original-sha"


def test_baseline_commit_none_when_no_manifest():
    assert _baseline_commit(REPO_TYPE, OWNER, REPO, LANG, "main") is None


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
    new_baseline = _baseline_commit(REPO_TYPE, OWNER, REPO, LANG, "main")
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
    new_content = wiki_storage.read_page(OWNER, REPO, REPO_TYPE, LANG, "auth", "main")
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

    new = wiki_storage.read_page(OWNER, REPO, REPO_TYPE, LANG, "auth", "main")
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
    assert _baseline_commit(REPO_TYPE, OWNER, REPO, LANG, "main") == new_head


# ---------------------------------------------------------------------------
# Handler — error paths
# ---------------------------------------------------------------------------

async def test_handle_raises_when_local_path_missing(store):
    job = await store.create_job(
        job_type=JobType.STALE_UPDATE,
        repo_key=make_repo_key(REPO_TYPE, OWNER, REPO, LANG, "main"),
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
    wiki_storage.ensure_storage_dir(OWNER, REPO, REPO_TYPE, LANG, "main")
    wiki_storage.save_manifest(
        OWNER, REPO, REPO_TYPE, LANG,
        wiki_structure={"pages": []},
        repo_info={"owner": OWNER, "repo": REPO, "type": REPO_TYPE},
        git=None, branch="main",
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
    assert "new" in wiki_storage.read_page(OWNER, REPO, REPO_TYPE, LANG, "b", "main")
    assert "old" in wiki_storage.read_page(OWNER, REPO, REPO_TYPE, LANG, "a", "main")


# ---------------------------------------------------------------------------
# DEFAULT_MAX_PAGES constant
# ---------------------------------------------------------------------------

def test_default_max_pages_is_30():
    assert DEFAULT_MAX_PAGES == 30


def test_shrink_guard_rejects_halved_page():
    """An update that shrinks a page >50% is rejected (original kept).
    Live finding: the cross-module updater full_rewrote the repo index to
    ONLY the new module's section (41.7KB → 2.3KB), destroying 7 sections."""
    from api.jobs.stale_update import _shrink_guard
    existing = "x" * 1000
    # >50% shrink → rejected, original returned
    assert _shrink_guard("j", "p", existing, "y" * 400) == existing
    # modest shrink (legit deletion) → accepted
    assert _shrink_guard("j", "p", existing, "y" * 600) == "y" * 600
    # growth → accepted
    assert _shrink_guard("j", "p", existing, "y" * 1500) == "y" * 1500


def test_sources_to_repo_relative_prefixes_module_pages():
    """Module pages store MODULE-relative filePaths; they must be prefixed
    with the module subdir to intersect repo-relative git diffs. Without
    this, multi-module per-page diffs are always empty and the updater
    emits "no edits" for everything (a 7.6-branch live finding)."""
    from api.jobs.stale_update import _sources_to_repo_relative
    # module page → prefixed with "<module>/"
    assert _sources_to_repo_relative(
        "lib__page-5", ["redis/src/main/java/Foo.java"],
    ) == ["lib/redis/src/main/java/Foo.java"]
    # module name may contain a hyphen (split on first "__" only)
    assert _sources_to_repo_relative(
        "nacos-cli__page-9", ["src/Main.java"],
    ) == ["nacos-cli/src/Main.java"]
    # repo-level synthesis pages are already repo-relative — untouched
    assert _sources_to_repo_relative(
        "__repo__index", ["common/src/A.java"],
    ) == ["common/src/A.java"]
    # un-namespaced (flat wiki) id — left as-is
    assert _sources_to_repo_relative("page-1", ["a/b.java"]) == ["a/b.java"]


# ---------------------------------------------------------------------------
# git pull integration
# ---------------------------------------------------------------------------

async def test_pull_called_before_baseline(repo, store, monkeypatch):
    """pull() is called at the start of handler, before the baseline check."""
    import api.git_log as git_log_mod
    pull_calls = []

    def fake_pull(path, *, token=None, repo_type="github"):
        pull_calls.append(path)
        return PullStatus.OK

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


async def test_stale_update_reuses_onboarding_token_from_secret_store(repo, store, monkeypatch):
    """CRITICAL (branch-identity + token-in-loop): the GitHub token entered at
    onboarding is stored ENCRYPTED under the wiki's 5-part repo_key, and the
    STALE_UPDATE run MUST reuse THAT token for the private `git pull` — looked
    up by the SAME 5-part repo_key. A key mismatch (the bug class the rm-4-part
    change closes) would silently drop the token and break private pulls.

    Verifies: token stored at generate-time under make_repo_key(...,branch) is
    decrypted from the secret store and handed to the pull at stale-update time,
    even though the STALE_UPDATE job params carry NO token.
    """
    from cryptography.fernet import Fernet
    monkeypatch.setenv("PRELUDE_SECRET_KEY", Fernet.generate_key().decode())
    from api import secret_store

    ONBOARD_TOKEN = "ghp_onboarding_secret_xyz"
    # Onboarding/generate stores the token encrypted under the 5-part repo_key.
    repo_key = make_repo_key(REPO_TYPE, OWNER, REPO, LANG, "main")
    await store.put_secret_ct(repo_key, "token", secret_store.encrypt(ONBOARD_TOKEN))

    # Capture the token actually handed to the pull.
    seen: dict = {}

    def fake_pull(path, *, token=None, repo_type="github"):
        seen["token"] = token
        return PullStatus.OK

    monkeypatch.setattr(su_mod, "_git_pull", fake_pull)

    sha = _commit(repo, {"src/auth.py": "x\n"}, "init")
    _seed_wiki(baseline_sha=sha,
               pages_with_sources={"auth": ["src/auth.py"]},
               pages_with_content={"auth": "# Auth\n\nbody\n"})
    # _create_job uses repo_key == the 5-part key above and carries NO token in params.
    job = await _create_job(store, repo_path=str(repo))
    await store.transition(job.job_id, JobStatus.RUNNING)
    _stub_llm(monkeypatch, [])

    await handle_stale_update(await store.get_job(job.job_id), store)

    # The exact onboarding token was decrypted from the secret store (under the
    # matching 5-part repo_key) and passed to the pull — NOT None.
    assert seen.get("token") == ONBOARD_TOKEN, (
        "STALE_UPDATE did not reuse the onboarding token from the secret store "
        f"(got {seen.get('token')!r}); private-repo pulls would fail"
    )


async def test_pull_failure_does_not_block_run(repo, store, monkeypatch):
    """A FAILED pull must not block the run when there ARE new local commits
    (HEAD != baseline) — we still update what's on disk."""
    import api.jobs.stale_update as su
    monkeypatch.setattr(su, "_git_pull", lambda path, **_kw: PullStatus.FAILED)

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
    content = wiki_storage.read_page(OWNER, REPO, REPO_TYPE, LANG, "auth", "main")
    assert "new content." in content


async def test_pull_failed_and_no_new_commits_raises_retryable(repo, store, monkeypatch):
    """Regression guard for the 6-day silent-staleness bug: when the pull FAILS
    (network/VPN down) and HEAD is still at baseline, the handler must NOT report
    a clean 'up to date' — it cannot prove the repo is current. It must raise
    RetryableError so the failure surfaces and retries instead of silently
    advancing the cycle."""
    import api.jobs.stale_update as su
    monkeypatch.setattr(su, "_git_pull", lambda path, **_kw: PullStatus.FAILED)

    # HEAD == baseline (no new local commits), and the pull can't reach the remote.
    sha = _commit(repo, {"src/auth.py": "x\n"}, "init")
    _seed_wiki(baseline_sha=sha,
               pages_with_sources={"auth": ["src/auth.py"]},
               pages_with_content={"auth": "# Auth\n\nbody\n"})
    job = await _create_job(store, repo_path=str(repo))
    await store.transition(job.job_id, JobStatus.RUNNING)
    _stub_llm(monkeypatch, [])

    with pytest.raises(RetryableError):
        await handle_stale_update(await store.get_job(job.job_id), store)


async def test_pull_auth_and_no_new_commits_raises_retryable_with_token_hint(
        repo, store, monkeypatch):
    """Danger zone D1 (token-expiry design, danger-zone registry): AUTH_OR_PERMISSION must run
    the SAME refuse-false-up-to-date guard as FAILED — an expired token must
    never let the run report a clean 'up to date' — and its error message must
    point at the token (it surfaces on the jobs page / stats issues panel).
    A token IS stored here — the message blames the stored credential."""
    from cryptography.fernet import Fernet
    monkeypatch.setenv("PRELUDE_SECRET_KEY", Fernet.generate_key().decode())
    from api import secret_store
    import api.jobs.stale_update as su
    monkeypatch.setattr(su, "_git_pull",
                        lambda path, **_kw: PullStatus.AUTH_OR_PERMISSION)

    repo_key = make_repo_key(REPO_TYPE, OWNER, REPO, LANG, "main")
    await store.put_secret_ct(repo_key, "token",
                              secret_store.encrypt("ghp_expired_tok"))

    sha = _commit(repo, {"src/auth.py": "x\n"}, "init")
    _seed_wiki(baseline_sha=sha,
               pages_with_sources={"auth": ["src/auth.py"]},
               pages_with_content={"auth": "# Auth\n\nbody\n"})
    job = await _create_job(store, repo_path=str(repo))
    await store.transition(job.job_id, JobStatus.RUNNING)
    _stub_llm(monkeypatch, [])

    with pytest.raises(RetryableError) as ei:
        await handle_stale_update(await store.get_job(job.job_id), store)
    msg = str(ei.value).lower()
    assert "token" in msg and "expired" in msg     # actionable wording
    assert "update the token" in msg


async def test_pull_auth_without_stored_token_says_no_token(
        repo, store, monkeypatch):
    """Honest wording (provider-diff review C2): the same AUTH guard with NO
    stored token must say a credential is missing — never blame a stored
    token that does not exist."""
    import api.jobs.stale_update as su
    monkeypatch.setattr(su, "_git_pull",
                        lambda path, **_kw: PullStatus.AUTH_OR_PERMISSION)

    sha = _commit(repo, {"src/auth.py": "x\n"}, "init")
    _seed_wiki(baseline_sha=sha,
               pages_with_sources={"auth": ["src/auth.py"]},
               pages_with_content={"auth": "# Auth\n\nbody\n"})
    job = await _create_job(store, repo_path=str(repo))
    await store.transition(job.job_id, JobStatus.RUNNING)
    _stub_llm(monkeypatch, [])

    with pytest.raises(RetryableError) as ei:
        await handle_stale_update(await store.get_job(job.job_id), store)
    msg = str(ei.value).lower()
    assert "no token is stored" in msg
    assert "store a token" in msg
    assert "likely expired" not in msg


async def test_pull_auth_bumps_counter_and_ok_resets_it(repo, store, monkeypatch):
    """Consecutive-AUTH bookkeeping (token-expiry design section 4): each
    AUTH_OR_PERMISSION pull increments auth_fail_count on the stored secret
    row (1, then 2); a later successful pull resets it to 0. The AUTH runs
    still raise RetryableError (refuse-false-up-to-date) — the bookkeeping
    lands BEFORE the raise."""
    from cryptography.fernet import Fernet
    monkeypatch.setenv("PRELUDE_SECRET_KEY", Fernet.generate_key().decode())
    from api import secret_store

    repo_key = make_repo_key(REPO_TYPE, OWNER, REPO, LANG, "main")
    await store.put_secret_ct(repo_key, "token",
                              secret_store.encrypt("ghp_expiring_tok"))

    sha = _commit(repo, {"src/auth.py": "x\n"}, "init")
    _seed_wiki(baseline_sha=sha,
               pages_with_sources={"auth": ["src/auth.py"]},
               pages_with_content={"auth": "# Auth\n\nbody\n"})
    job = await _create_job(store, repo_path=str(repo))
    await store.transition(job.job_id, JobStatus.RUNNING)
    _stub_llm(monkeypatch, [])

    # Two AUTH runs → counter climbs 1, 2.
    monkeypatch.setattr(su_mod, "_git_pull",
                        lambda path, **_kw: PullStatus.AUTH_OR_PERMISSION)
    for expected in (1, 2):
        with pytest.raises(RetryableError):
            await handle_stale_update(await store.get_job(job.job_id), store)
        meta = await store.get_secret_meta(repo_key, "token")
        assert meta["auth_fail_count"] == expected

    # A network failure leaves the counter ALONE (neither bump nor reset).
    monkeypatch.setattr(su_mod, "_git_pull",
                        lambda path, **_kw: PullStatus.FAILED)
    with pytest.raises(RetryableError):
        await handle_stale_update(await store.get_job(job.job_id), store)
    meta = await store.get_secret_meta(repo_key, "token")
    assert meta["auth_fail_count"] == 2

    # A successful pull (clean up-to-date run) resets the counter to 0.
    monkeypatch.setattr(su_mod, "_git_pull", lambda path, **_kw: PullStatus.OK)
    await handle_stale_update(await store.get_job(job.job_id), store)
    meta = await store.get_secret_meta(repo_key, "token")
    assert meta["auth_fail_count"] == 0


async def test_no_stored_token_means_no_probe_call(repo, store, monkeypatch):
    """Danger zone D4, BEHAVIORAL pin (replaces the old source-text scan in
    test_pull_auth_classification.py): a run with NO token — none in params,
    none in the secret store — must never call probe_expiry. The counter-pole
    (token present → exactly one probe) proves the spy wiring isn't vacuous.
    """
    # Arm the real probe path: the conftest autouse kill-switch would make
    # the helper return before reaching probe_expiry, hiding a regression.
    monkeypatch.delenv("PRELUDE_TOKEN_PROBE_DISABLED", raising=False)
    import api.git_token_probe as gtp
    probe_calls: list = []

    def spy_probe(token, repo_type, remote_url=None):
        probe_calls.append((token, repo_type, remote_url))
        return ("2099-01-01", None)

    monkeypatch.setattr(gtp, "probe_expiry", spy_probe)
    monkeypatch.setattr(su_mod, "_git_pull", lambda path, **_kw: PullStatus.OK)

    sha = _commit(repo, {"src/auth.py": "x\n"}, "init")
    _seed_wiki(baseline_sha=sha,
               pages_with_sources={"auth": ["src/auth.py"]},
               pages_with_content={"auth": "# Auth\n\nbody\n"})
    job = await _create_job(store, repo_path=str(repo))  # params carry NO token
    await store.transition(job.job_id, JobStatus.RUNNING)
    _stub_llm(monkeypatch, [])

    await handle_stale_update(await store.get_job(job.job_id), store)
    assert probe_calls == []          # no token → zero probe calls

    # Counter-pole: WITH a stored token the same run probes exactly once.
    from cryptography.fernet import Fernet
    monkeypatch.setenv("PRELUDE_SECRET_KEY", Fernet.generate_key().decode())
    from api import secret_store
    await store.put_secret_ct(job.repo_key, "token",
                              secret_store.encrypt("ghp_probe_me"))
    await handle_stale_update(await store.get_job(job.job_id), store)
    assert len(probe_calls) == 1
    assert probe_calls[0][0] == "ghp_probe_me"


async def test_pull_skipped_no_new_commits_reports_up_to_date(repo, store, monkeypatch):
    """Counterpart: a SKIPPED pull (no remote / dirty / diverged — remote WAS
    reachable, just nothing to fast-forward) with HEAD == baseline is a genuine
    'up to date' and must complete cleanly, NOT raise."""
    import api.jobs.stale_update as su
    monkeypatch.setattr(su, "_git_pull", lambda path, **_kw: PullStatus.SKIPPED)

    sha = _commit(repo, {"src/auth.py": "x\n"}, "init")
    _seed_wiki(baseline_sha=sha,
               pages_with_sources={"auth": ["src/auth.py"]},
               pages_with_content={"auth": "# Auth\n\nbody\n"})
    job = await _create_job(store, repo_path=str(repo))
    await store.transition(job.job_id, JobStatus.RUNNING)
    _stub_llm(monkeypatch, [])

    # Must not raise; completes as a clean no-op.
    await handle_stale_update(await store.get_job(job.job_id), store)


# ---------------------------------------------------------------------------
# Phase C — cross-module page selection
# ---------------------------------------------------------------------------

async def test_phase_c_skipped_when_no_repo_pages_dir(repo, store, monkeypatch):
    """Phase C is skipped when there is no modules/ dir (single-module / legacy wikis).
    _seed_wiki creates a legacy flat layout without modules/, so Phase C should not fire.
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
    """When __repo__ synthesis pages are registered in the source-file index,
    Phase C fires and the cross-module selector + updater are called — 4 LLM
    calls total.

    Detection uses the source-file index (repo-level manifest.json with
    __repo__ prefix), NOT filename scanning. This avoids false positives from
    bare-ID pages (like "auth") that also land in pages/.

    read_page("__repo__arch") resolves via _resolve_multi_page_path to
    pages/arch.md (strips the __repo__ prefix). The handler writes the updated
    content back to the same path.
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

    storage_dir = wiki_storage.get_storage_dir(OWNER, REPO, REPO_TYPE, LANG, "main")
    pages_dir = Path(storage_dir) / "pages"
    pages_dir.mkdir(parents=True, exist_ok=True)

    # Simulate a real multi-module wiki by creating a modules/ directory.
    # Phase C skips wikis that lack a modules/ dir (single-module / legacy).
    modules_dir = Path(storage_dir) / "modules" / REPO
    modules_dir.mkdir(parents=True, exist_ok=True)

    # Content file: read_page("__repo__arch") → pages/arch.md.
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

    # Handler writes directly to _resolve_multi_page_path("__repo__arch") = pages/arch.md.
    updated_path = pages_dir / "arch.md"
    assert updated_path.exists(), (
        f"expected {updated_path} to be written; "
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


# ---------------------------------------------------------------------------
# 2026-06-10 fixes: edit retry, page containment, git refresh, fallback diff
# ---------------------------------------------------------------------------

async def test_edit_error_retries_once_with_actual_headings(repo, store, monkeypatch):
    """#7: a bad heading_path triggers ONE retry whose prompt carries the
    page's real heading list; the corrected second response applies."""
    base = _commit(repo, {"src/a.py": "old\n"}, "init")
    _seed_wiki(base, {"a": ["src/a.py"]},
               {"a": "# A\n\n## Real Section\n\nbody\n"})
    _commit(repo, {"src/a.py": "new\n"}, "change a")

    selector = json.dumps({"to_update": [{"page_id": "a", "priority": 1,
                                          "reason": "a changed"}],
                           "summary": "s"})
    bad = json.dumps({"mode": "edits", "edits": [
        {"op": "replace_section_body",
         "heading_path": ["No Such Heading"], "new_body": "x"}],
        "summary": "s"})
    good = json.dumps({"mode": "edits", "edits": [
        {"op": "replace_section_body",
         "heading_path": ["Real Section"], "new_body": "updated body"}],
        "summary": "s"})
    calls = _stub_llm(monkeypatch, [selector, bad, good])

    job = await _create_job(store, repo_path=str(repo))
    await store.transition(job.job_id, JobStatus.RUNNING)
    await handle_stale_update(await store.get_job(job.job_id), store)

    assert len(calls) == 3  # selector + attempt 1 + retry
    retry_prompt = calls[2]["prompt"]
    assert "PREVIOUS ATTEMPT FAILED" in retry_prompt
    assert "## Real Section" in retry_prompt  # actual heading inventory
    content = wiki_storage.read_page(OWNER, REPO, REPO_TYPE, LANG, "a", "main")
    assert "updated body" in content


async def test_content_error_is_page_scoped_not_job_fatal(repo, store, monkeypatch):
    """#8a: a content error on one page (unparseable LLM output) leaves
    that page unchanged and the run continues to the next page."""
    base = _commit(repo, {"src/a.py": "a0\n", "src/b.py": "b0\n"}, "init")
    _seed_wiki(base,
               {"a": ["src/a.py"], "b": ["src/b.py"]},
               {"a": "# A\n\n## S\n\noriginal a\n",
                "b": "# B\n\n## S\n\noriginal b\n"})
    _commit(repo, {"src/a.py": "a1\n", "src/b.py": "b1\n"}, "change both")

    selector = json.dumps({"to_update": [
        {"page_id": "a", "priority": 1, "reason": "r"},
        {"page_id": "b", "priority": 2, "reason": "r"}],
        "summary": "s"})
    garbage = "this is not json at all {{{"
    good = json.dumps({"mode": "edits", "edits": [
        {"op": "replace_section_body", "heading_path": ["S"],
         "new_body": "updated b"}], "summary": "s"})
    _stub_llm(monkeypatch, [selector, garbage, good])

    job = await _create_job(store, repo_path=str(repo))
    await store.transition(job.job_id, JobStatus.RUNNING)
    # Must NOT raise — the bad page is contained.
    await handle_stale_update(await store.get_job(job.job_id), store)

    assert "original a" in wiki_storage.read_page(OWNER, REPO, REPO_TYPE, LANG, "a", "main")
    assert "updated b" in wiki_storage.read_page(OWNER, REPO, REPO_TYPE, LANG, "b", "main")


async def test_rate_limit_error_still_bubbles_job_level(repo, store, monkeypatch):
    """#8b: RateLimitError must NOT be contained per-page — it pauses the
    whole run (executor → RATE_LIMITED → auto-resume)."""
    from api.job_model import RateLimitError
    from api import wiki_llm

    base = _commit(repo, {"src/a.py": "a0\n"}, "init")
    _seed_wiki(base, {"a": ["src/a.py"]}, {"a": "# A\n\n## S\n\nbody\n"})
    _commit(repo, {"src/a.py": "a1\n"}, "change")

    selector = json.dumps({"to_update": [{"page_id": "a", "priority": 1,
                                          "reason": "r"}], "summary": "s"})
    state = {"n": 0}

    async def fake_call_llm(provider, model, prompt, cwd=None, effort=None):
        state["n"] += 1
        if state["n"] == 1:
            return selector
        raise RateLimitError(provider=provider, retry_at=None,
                             scope="provider", message="quota")

    monkeypatch.setattr(wiki_llm, "call_llm", fake_call_llm)

    job = await _create_job(store, repo_path=str(repo))
    await store.transition(job.job_id, JobStatus.RUNNING)
    with pytest.raises(RateLimitError):
        await handle_stale_update(await store.get_job(job.job_id), store)


def test_record_stale_run_refreshes_git_block(repo, monkeypatch, tmp_path):
    """#10: with repo_path given, _record_stale_run refreshes the
    generation.yaml `git:` block (commit info + generated_at) so the
    home-page card and sync signature advance with the baseline."""
    import yaml
    from api.jobs.stale_update import _record_stale_run
    from api import git_info as gi_mod

    wiki_storage.ensure_storage_dir(OWNER, REPO, REPO_TYPE, LANG, "main")
    fake_git = {"branch": "main", "commit_sha": "f" * 40,
                "commit_short": "f" * 10, "commit_subject": "fresh subject",
                "commit_author": "Fresh Author", "commit_date": "2026-06-10T12:00:00-07:00",
                "dirty": False, "remote_url": None,
                "generated_at": "2026-06-10T19:00:00-07:00",
                "generator_version": "prelude-1.0.0"}
    monkeypatch.setattr(gi_mod, "capture_git_info", lambda p, **kw: fake_git)

    _record_stale_run(REPO_TYPE, OWNER, REPO, LANG, "f" * 40, "main",
                      repo_path=str(repo))

    sd = wiki_storage.get_storage_dir(OWNER, REPO, REPO_TYPE, LANG, "main")
    gen = yaml.safe_load(open(f"{sd}/generation.yaml"))
    assert gen["git"]["commit_sha"] == "f" * 40
    assert gen["git"]["commit_subject"] == "fresh subject"
    assert gen["git"]["generated_at"] == "2026-06-10T19:00:00-07:00"
    assert gen["stale_update_state"]["last_run_commit"] == "f" * 40


def test_page_diff_with_fallback_module_scope_and_repo_pages(repo):
    """#6: empty/non-matching page sources → module-scoped fallback diff
    with an explanatory scope; __repo__ pages get no fallback."""
    from api.jobs.stale_update import _page_diff_with_fallback

    base = _commit(repo, {"mod/x.py": "x0\n", "other/y.py": "y0\n"}, "init")
    _commit(repo, {"mod/x.py": "x1\n"}, "change mod")
    changed = ["mod/x.py"]

    # module page with EMPTY sources → fallback to module diff
    diff, scope = _page_diff_with_fallback(str(repo), base, "mod__p1", [], changed)
    assert "x.py" in diff
    assert scope.startswith("MODULE-scoped fallback")

    # module page whose sources match → primary path
    diff2, scope2 = _page_diff_with_fallback(str(repo), base, "mod__p1",
                                             ["mod/x.py"], changed)
    assert "x.py" in diff2
    assert scope2 == "this page's source files"

    # __repo__ page with empty sources → no fallback, investigate note
    diff3, scope3 = _page_diff_with_fallback(str(repo), base, "__repo__index",
                                             [], changed)
    assert diff3 == ""
    assert "investigate" in scope3


def test_format_commit_log_char_backstop_keeps_newest_with_note():
    """#4b: the formatted commit log is bounded by chars (not a count cap);
    oldest lines drop first and the omission is stated explicitly."""
    from api.jobs.stale_update import _format_commit_log

    class C:
        def __init__(self, i):
            self.short_sha = f"{i:07x}"
            self.author = "a"
            self.subject = "x" * 60

    commits = [C(i) for i in range(5000)]
    out = _format_commit_log(commits, max_chars=10_000)
    assert len(out) <= 10_000 + 100  # note line on top
    assert out.splitlines()[0].startswith("(…")
    assert "earlier commits omitted" in out
    # newest commit survived; oldest did not
    assert f"{4999:07x}" in out
    assert f"{0:07x}" not in out
    # small logs pass through untouched
    small = _format_commit_log(commits[:3])
    assert "omitted" not in small


def test_selector_prompt_carries_deanchor_and_coverage_markers():
    """#5: the selector template warns about candidate-list recall and
    requires the theme coverage check (the de-anchoring fix)."""
    from api import wiki_prompts
    t = wiki_prompts.load("stale_update_selector")
    assert "poor recall" in t
    assert "Coverage check" in t
    assert "hint, not a constraint" in t


async def test_updater_prompt_carries_reason_and_diff_scope(repo, store, monkeypatch):
    """#6b: the selector's per-page reason and the diff scope label are
    forwarded into the updater prompt (previously parsed then dropped)."""
    base = _commit(repo, {"src/a.py": "a0\n"}, "init")
    _seed_wiki(base, {"a": ["src/a.py"]}, {"a": "# A\n\n## S\n\nbody\n"})
    _commit(repo, {"src/a.py": "a1\n"}, "change")

    # NOTE: the real selector echoes the NAMESPACED ids it sees in its
    # candidate block — read_page_sources prefixes flat-wiki pages as
    # `__repo__<id>`. A bare "a" here would miss the source index and
    # silently exercise the empty-diff path (as the older stub tests do).
    selector = json.dumps({"to_update": [
        {"page_id": "__repo__a", "priority": 1,
         "reason": "the gizmo API gained a frobnicate method"}],
        "summary": "s"})
    noop = json.dumps({"mode": "edits", "edits": [], "summary": "current"})
    calls = _stub_llm(monkeypatch, [selector, noop])

    job = await _create_job(store, repo_path=str(repo))
    await store.transition(job.job_id, JobStatus.RUNNING)
    await handle_stale_update(await store.get_job(job.job_id), store)

    updater_prompt = calls[1]["prompt"]
    assert "the gizmo API gained a frobnicate method" in updater_prompt
    assert "this page's source files" in updater_prompt  # diff_scope label

