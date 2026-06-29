"""P6 — STALE_UPDATE + conflict scoping for subfolder-scoped wikis.

Covers docs/SUBFOLDER_WIKI_DESIGN.md "P6 plan" (§ at the end) + §8:

  * SCOPED STORAGE ISOLATION — a scoped stale-update reads its baseline from,
    and records `last_run_commit` into, the SCOPED storage dir
    (`get_storage_dir(..., subfolder)`), NEVER the whole-repo dir. Seed BOTH
    dirs with different baselines; assert only the scoped one's wiki_state
    advances (no corruption of the whole-repo wiki).
  * WHOLE-REPO UNCHANGED — a whole-repo stale run touches the plain branch dir
    and never the subfolder dir (golden no-op contract: byte-identical to
    pre-P6).
  * `--relative` — `changed_files_since` issues
    `git diff --name-only --relative ...` (golden git args), and at a subdir it
    yields SCOPE-relative paths (subfolder prefix stripped + filtered).
  * ROOT RESOLUTION — given repo_path == scope_root (remote-style) AND
    repo_path == clone_root (local-style), `repo_toplevel` + the derived
    scope_root both resolve to the right dirs (real tmp git repo + subfolder).
  * CONFLICT SCOPED — `_wiki_context` for a scoped repo_key resolves the SCOPED
    storage_dir + baseline (subfolder recovered via `subfolder_for_key`).

Mirrors the seeding in tests/api/test_stale_update.py (real tmp git repo, real
JobStore, stubbed wiki_llm.call_llm) and the scoped-dir seeding in
tests/api/test_subfolder_storage.py.
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from api import git_log, wiki_storage
from api.git_log import PullStatus
from api.job_model import (
    JobStatus,
    JobType,
    Priority,
    PreludeJob,
    TriggerType,
    make_repo_key,
    scope_id,
)
from api.job_store import JobStore
from api.jobs.stale_update import (
    _baseline_commit,
    _record_stale_run,
    handle_stale_update,
)
from api.jobs.conflict_reconcile import _wiki_context


pytestmark = pytest.mark.api


REPO_TYPE = "github"
OWNER = "acme-org"
REPO = "acme"
LANG = "en"
BRANCH = "main"
SUB = "fortincm"
PROVIDER = "claude-code-subscription"


# ---------------------------------------------------------------------------
# Helpers — real tmp git repo with a subfolder
# ---------------------------------------------------------------------------

def _git(repo, *args):
    return subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, check=True,
    )


@pytest.fixture
def clone(tmp_path):
    """A real git checkout (the clone_root / whole repo) with a `fortincm`
    subfolder (the scope_root)."""
    p = tmp_path / "clone_root"
    p.mkdir()
    _git(p, "init", "-q", "-b", BRANCH)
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


def _seed_wiki(baseline_sha: str, subfolder: str,
               pages_with_sources: dict, pages_with_content: dict,
               repo_path: str):
    """Write a manifest + generation.yaml + page files for a (possibly scoped)
    wiki. `subfolder=""` is the whole-repo wiki; a non-empty subfolder lands in
    the scoped storage dir."""
    wiki_storage.ensure_storage_dir(OWNER, REPO, REPO_TYPE, LANG, BRANCH, subfolder)
    pages = [
        {"id": pid, "filePaths": srcs, "title": pid}
        for pid, srcs in pages_with_sources.items()
    ]
    wiki_storage.save_manifest(
        OWNER, REPO, REPO_TYPE, LANG,
        wiki_structure={"id": REPO, "title": REPO, "pages": pages},
        repo_info={"owner": OWNER, "repo": REPO, "type": REPO_TYPE},
        git={"commit": baseline_sha, "branch": BRANCH},
        branch=BRANCH, subfolder=subfolder,
    )
    for pid, content in pages_with_content.items():
        wiki_storage.save_page(OWNER, REPO, REPO_TYPE, LANG, pid, content,
                               BRANCH, subfolder)
    # generation.yaml init carries repo_path (= scope_root for a scoped wiki),
    # branch, and subfolder — what _enrich/branch_for_key/subfolder_for_key read.
    storage_dir = wiki_storage.get_storage_dir(
        OWNER, REPO, REPO_TYPE, LANG, BRANCH, subfolder)
    wiki_storage.update_generation_yaml_safe(storage_dir, {
        "init": {"repo_path": repo_path, "branch": BRANCH,
                 "subfolder": subfolder},
        "git": {"commit_sha": baseline_sha, "branch": BRANCH},
    })


async def _create_job(store, *, repo_path: str, subfolder: str,
                      max_pages: int = 5) -> PreludeJob:
    params = {
        "owner": OWNER, "repo": REPO, "repo_type": REPO_TYPE, "language": LANG,
        "local_path": repo_path,
        "branch": BRANCH,
        "provider": PROVIDER,
        "max_pages": max_pages,
    }
    if subfolder:
        params["subfolder"] = subfolder
    return await store.create_job(
        job_type=JobType.STALE_UPDATE,
        repo_key=make_repo_key(REPO_TYPE, OWNER, REPO, LANG, BRANCH, subfolder),
        trigger=TriggerType.MANUAL,
        priority=Priority.NORMAL,
        provider=PROVIDER,
        params=params,
    )


def _stub_llm(monkeypatch, responses):
    calls = []
    queue = list(responses)

    async def fake_call_llm(provider, model, prompt, cwd=None, effort=None):
        calls.append({"provider": provider, "model": model,
                      "prompt": prompt, "cwd": cwd, "effort": effort})
        if not queue:
            raise RuntimeError("LLM stub exhausted")
        return queue.pop(0)

    from api import wiki_llm
    monkeypatch.setattr(wiki_llm, "call_llm", fake_call_llm)
    return calls


# ---------------------------------------------------------------------------
# A) Root resolution — repo_toplevel from clone_root AND scope_root
# ---------------------------------------------------------------------------

def test_repo_toplevel_from_clone_root_and_scope_root(clone):
    """repo_toplevel resolves the clone root whether handed clone_root
    (local-style local_path) or scope_root (remote-style, = init.repo_path)."""
    _commit(clone, {"fortincm/gui/a.py": "x\n"}, "init")
    scope_root = clone / SUB
    assert scope_root.is_dir()

    # repo_path == clone_root (local onboard)
    top_from_clone = git_log.repo_toplevel(str(clone))
    # repo_path == scope_root (remote onboard: _enrich fills from init.repo_path)
    top_from_scope = git_log.repo_toplevel(str(scope_root))

    assert os.path.realpath(top_from_clone) == os.path.realpath(str(clone))
    assert os.path.realpath(top_from_scope) == os.path.realpath(str(clone))

    # The derived scope_root from either is the same subfolder dir.
    for top in (top_from_clone, top_from_scope):
        derived = os.path.join(top, SUB)
        assert os.path.realpath(derived) == os.path.realpath(str(scope_root))


def test_whole_repo_scope_root_equals_clone_root(clone):
    """With subfolder=='' the derived scope_root IS the clone_root (no-op)."""
    _commit(clone, {"a.py": "x\n"}, "init")
    top = git_log.repo_toplevel(str(clone))
    subfolder = ""
    scope_root = os.path.join(top, subfolder) if subfolder else top
    assert os.path.realpath(scope_root) == os.path.realpath(str(clone))


# ---------------------------------------------------------------------------
# B) changed_files_since --relative — golden args + scope-relative output
# ---------------------------------------------------------------------------

def test_changed_files_since_passes_relative_flag(monkeypatch):
    """The git args must include --name-only AND --relative."""
    captured = {}

    def fake_run_git(repo_path, *args, timeout=30):
        captured["repo_path"] = repo_path
        captured["args"] = list(args)
        return "x.py\n"

    monkeypatch.setattr(git_log, "_run_git", fake_run_git)
    out = git_log.changed_files_since("/some/scope", since="base")
    assert out == ["x.py"]
    assert captured["args"][:3] == ["diff", "--name-only", "--relative"]
    assert captured["args"][-1] == "base..HEAD"


def test_changed_files_since_scope_relative_at_subdir(clone):
    """At scope_root, --relative yields ONLY files under the subfolder, with the
    subfolder prefix stripped (scope-relative)."""
    base = _commit(clone, {
        "fortincm/gui/a.py": "1\n",
        "other/b.py": "1\n",
    }, "init")
    _commit(clone, {
        "fortincm/gui/a.py": "2\n",        # under scope -> included, stripped
        "other/b.py": "2\n",               # outside scope -> excluded
    }, "edit both")

    scope_root = clone / SUB
    changed_scope = git_log.changed_files_since(str(scope_root), since=base)
    # Scope-relative: prefix stripped, outside-scope file filtered out.
    assert changed_scope == ["gui/a.py"]

    # At clone_root it is root-relative / sees everything (whole-repo behavior).
    changed_root = sorted(git_log.changed_files_since(str(clone), since=base))
    assert changed_root == ["fortincm/gui/a.py", "other/b.py"]


# ---------------------------------------------------------------------------
# C) _record_stale_run / _baseline_commit isolation (unit, no git)
# ---------------------------------------------------------------------------

def test_record_stale_run_writes_only_scoped_dir(clone):
    """_record_stale_run(subfolder=SUB) must advance ONLY the scoped dir's
    wiki_state, leaving the whole-repo dir's baseline untouched."""
    # Seed both dirs with the SAME starting baseline.
    _seed_wiki("whole-base", "", {"p": ["a.py"]}, {"p": "# P\n"}, str(clone))
    _seed_wiki("scope-base", SUB, {"p": ["x.py"]}, {"p": "# P\n"},
               str(clone / SUB))

    # Record a new baseline for the SCOPED wiki only (repo_path=clone_root).
    _record_stale_run(REPO_TYPE, OWNER, REPO, LANG, "scope-new", BRANCH, SUB,
                      repo_path=str(clone))

    scoped = _baseline_commit(REPO_TYPE, OWNER, REPO, LANG, BRANCH, SUB)
    whole = _baseline_commit(REPO_TYPE, OWNER, REPO, LANG, BRANCH, "")
    assert scoped == "scope-new"      # scoped advanced
    assert whole == "whole-base"      # whole-repo untouched (no corruption)


def test_baseline_commit_reads_distinct_scoped_and_whole(clone):
    """_baseline_commit returns the right dir's baseline for each scope."""
    _seed_wiki("whole-base", "", {"p": ["a.py"]}, {"p": "# P\n"}, str(clone))
    _seed_wiki("scope-base", SUB, {"p": ["x.py"]}, {"p": "# P\n"},
               str(clone / SUB))
    assert _baseline_commit(REPO_TYPE, OWNER, REPO, LANG, BRANCH, "") == "whole-base"
    assert _baseline_commit(REPO_TYPE, OWNER, REPO, LANG, BRANCH, SUB) == "scope-base"


# ---------------------------------------------------------------------------
# D) End-to-end scoped stale-update — only the scoped wiki advances
# ---------------------------------------------------------------------------

async def test_scoped_stale_update_isolates_storage(clone, store, monkeypatch):
    """A scoped STALE_UPDATE reads/writes the SCOPED manifest/baseline/pages and
    NEVER the whole-repo wiki. Seed both; change a file under the subfolder; run
    the scoped job; assert only the scoped baseline + page changed."""
    base = _commit(clone, {
        "fortincm/gui/auth.py": "old\n",
        "other/unrelated.py": "x\n",
    }, "init")

    # Whole-repo wiki: baseline at `base`. Sources are repo-relative. Bare page
    # ids land in pages/<id>.md (read_page resolves them the same way).
    _seed_wiki(base, "",
               {"auth": ["fortincm/gui/auth.py"]},
               {"auth": "# WHOLE auth\n\nwhole body\n"},
               str(clone))
    # Scoped wiki (rooted at fortincm): sources are SCOPE-relative
    # (`gui/auth.py`), matching the `--relative` diff output at scope_root.
    _seed_wiki(base, SUB,
               {"auth": ["gui/auth.py"]},
               {"auth": "# SCOPED auth\n\nscoped body for tokens\n"},
               str(clone / SUB))

    # A real change UNDER the subfolder so the scope-relative diff is non-empty.
    _commit(clone, {"fortincm/gui/auth.py": "new JWT impl\n"}, "switch to JWT")

    selector = json.dumps({
        "to_update": [{"page_id": "auth", "priority": 1, "reason": "JWT"}],
        "summary": "JWT",
    })
    updater = json.dumps({
        "mode": "full_rewrite",
        "content": "# SCOPED auth\n\nNOW DOCUMENTS JWT (scoped edit)\n",
    })
    cross = json.dumps({"to_update": [], "summary": "none"})
    calls = _stub_llm(monkeypatch, [selector, updater, cross])

    job = await _create_job(store, repo_path=str(clone), subfolder=SUB)
    await store.transition(job.job_id, JobStatus.RUNNING)
    fresh = await store.get_job(job.job_id)
    await handle_stale_update(fresh, store)

    head = _git(clone, "rev-parse", "HEAD").stdout.strip()

    # Scoped baseline advanced to HEAD; whole-repo baseline still at `base`.
    assert _baseline_commit(REPO_TYPE, OWNER, REPO, LANG, BRANCH, SUB) == head
    assert _baseline_commit(REPO_TYPE, OWNER, REPO, LANG, BRANCH, "") == base

    # Scoped page rewritten; whole-repo page byte-identical (untouched).
    scoped_page = wiki_storage.read_page(
        OWNER, REPO, REPO_TYPE, LANG, "auth", BRANCH, SUB)
    whole_page = wiki_storage.read_page(
        OWNER, REPO, REPO_TYPE, LANG, "auth", BRANCH, "")
    assert "scoped edit" in scoped_page
    assert whole_page == "# WHOLE auth\n\nwhole body\n"

    # The LLM ran with cwd == scope_root (the subfolder), not the clone root.
    scope_root = os.path.realpath(str(clone / SUB))
    assert os.path.realpath(calls[0]["cwd"]) == scope_root
    assert os.path.realpath(calls[1]["cwd"]) == scope_root


async def test_scoped_stale_update_out_of_scope_change_is_noop_but_advances(
    clone, store, monkeypatch,
):
    """A commit OUTSIDE the subfolder advances HEAD; the scoped wiki sees an
    empty scope-relative diff -> no LLM, but the SCOPED baseline still advances
    (the documented zero-edit-advances-baseline behavior) and the whole-repo
    wiki is untouched."""
    base = _commit(clone, {
        "fortincm/gui/a.py": "x\n",
        "other/b.py": "1\n",
    }, "init")
    _seed_wiki(base, "", {"p": ["fortincm/gui/a.py"]}, {"p": "# whole\n"},
               str(clone))
    _seed_wiki(base, SUB, {"a": ["gui/a.py"]}, {"a": "# scoped\n"},
               str(clone / SUB))

    # Change a file OUTSIDE the subfolder only.
    _commit(clone, {"other/b.py": "2\n"}, "edit outside scope")

    calls = _stub_llm(monkeypatch, [])  # no LLM expected — empty scoped diff
    job = await _create_job(store, repo_path=str(clone), subfolder=SUB)
    await store.transition(job.job_id, JobStatus.RUNNING)
    fresh = await store.get_job(job.job_id)
    await handle_stale_update(fresh, store)

    head = _git(clone, "rev-parse", "HEAD").stdout.strip()
    assert calls == []                                  # selector never fired
    assert _baseline_commit(REPO_TYPE, OWNER, REPO, LANG, BRANCH, SUB) == head
    assert _baseline_commit(REPO_TYPE, OWNER, REPO, LANG, BRANCH, "") == base


# ---------------------------------------------------------------------------
# E) Whole-repo unchanged — golden no-op contract (no subfolder anywhere)
# ---------------------------------------------------------------------------

async def test_whole_repo_stale_update_uses_plain_branch_dir(
    clone, store, monkeypatch,
):
    """A whole-repo (subfolder='') stale run advances the plain branch dir and
    never creates/touches any subfolder dir."""
    base = _commit(clone, {"src/auth.py": "old\n"}, "init")
    _seed_wiki(base, "", {"auth": ["src/auth.py"]},
               {"auth": "# Auth\n\n## Tokens\n\nold\n"}, str(clone))
    _commit(clone, {"src/auth.py": "new JWT\n"}, "JWT")

    selector = json.dumps({
        "to_update": [{"page_id": "auth", "priority": 1, "reason": "JWT"}],
        "summary": "JWT",
    })
    updater = json.dumps({"mode": "full_rewrite",
                          "content": "# Auth\n\nNOW JWT (whole)\n"})
    cross = json.dumps({"to_update": [], "summary": "none"})
    calls = _stub_llm(monkeypatch, [selector, updater, cross])

    job = await _create_job(store, repo_path=str(clone), subfolder="")
    await store.transition(job.job_id, JobStatus.RUNNING)
    fresh = await store.get_job(job.job_id)
    await handle_stale_update(fresh, store)

    head = _git(clone, "rev-parse", "HEAD").stdout.strip()
    # Plain branch dir baseline advanced.
    assert _baseline_commit(REPO_TYPE, OWNER, REPO, LANG, BRANCH, "") == head
    # No subfolder dir was ever created (golden: byte-identical to pre-P6).
    wikicache = Path(wiki_storage.get_prelude_root()) / "wikicache"
    whole_key = make_repo_key(REPO_TYPE, OWNER, REPO, LANG, BRANCH)
    dirs = {d.name for d in wikicache.iterdir() if d.is_dir()}
    assert dirs == {whole_key}     # the ONLY wiki dir is the plain branch key

    # The LLM ran with cwd == clone_root (scope_root == clone_root when empty).
    assert os.path.realpath(calls[0]["cwd"]) == os.path.realpath(str(clone))


# ---------------------------------------------------------------------------
# F) Conflict scoping — _wiki_context resolves the scoped dir + baseline
# ---------------------------------------------------------------------------

def test_wiki_context_scoped_resolves_scoped_dir(clone):
    """_wiki_context for a SCOPED repo_key recovers subfolder via
    subfolder_for_key and returns the SCOPED storage_dir + baseline — never the
    whole-repo wiki's."""
    base = _commit(clone, {"fortincm/x.py": "x\n"}, "init")
    _seed_wiki("whole-base", "", {"p": ["a.py"]}, {"p": "# whole\n"}, str(clone))
    _seed_wiki(base, SUB, {"a": ["x.py"]}, {"a": "# scoped\n"},
               str(clone / SUB))

    scoped_key = make_repo_key(REPO_TYPE, OWNER, REPO, LANG, BRANCH, SUB)
    ctx = _wiki_context(scoped_key)
    assert ctx is not None
    rt, ow, rp, lg, branch, storage_dir, repo_path, baseline, subfolder = ctx

    assert subfolder == SUB
    assert branch == BRANCH
    # storage_dir + baseline are the SCOPED ones, not whole-repo.
    expected_dir = wiki_storage.get_storage_dir(
        OWNER, REPO, REPO_TYPE, LANG, BRANCH, SUB)
    assert os.path.realpath(storage_dir) == os.path.realpath(expected_dir)
    assert scope_id(BRANCH, SUB) in os.path.basename(storage_dir)
    assert baseline == base                       # scoped baseline
    assert baseline != "whole-base"               # NOT the whole-repo baseline
    # repo_path comes from the scoped generation.yaml init (= scope_root).
    assert os.path.realpath(repo_path) == os.path.realpath(str(clone / SUB))


def test_wiki_context_whole_repo_unchanged(clone):
    """A whole-repo repo_key still yields subfolder='' and the plain branch dir
    (no behavior change)."""
    _seed_wiki("whole-base", "", {"p": ["a.py"]}, {"p": "# whole\n"}, str(clone))
    whole_key = make_repo_key(REPO_TYPE, OWNER, REPO, LANG, BRANCH)
    ctx = _wiki_context(whole_key)
    assert ctx is not None
    rt, ow, rp, lg, branch, storage_dir, repo_path, baseline, subfolder = ctx
    assert subfolder == ""
    expected_dir = wiki_storage.get_storage_dir(OWNER, REPO, REPO_TYPE, LANG, BRANCH)
    assert os.path.realpath(storage_dir) == os.path.realpath(expected_dir)
    assert baseline == "whole-base"


# ===========================================================================
# P6 round 2 — Codex fixes
# ===========================================================================

# ---------------------------------------------------------------------------
# Fix 1 (B/C) — scheduled scoped job recovers subfolder via _enrich
# ---------------------------------------------------------------------------

def test_enrich_scheduled_params_recovers_subfolder(clone):
    """A cron-fired scoped STALE_UPDATE carries NO params; _enrich must recover
    subfolder (+ branch + local_path) from the SCOPED key's generation.yaml, so
    the handler resolves its OWN scope instead of the whole-repo wiki."""
    from api.job_scheduler import _enrich_scheduled_params
    _seed_wiki("scope-base", SUB, {"a": ["gui/a.py"]}, {"a": "# scoped\n"},
               str(clone / SUB))
    scoped_key = make_repo_key(REPO_TYPE, OWNER, REPO, LANG, BRANCH, SUB)

    out = _enrich_scheduled_params(scoped_key, {})  # empty schedule params
    assert out["subfolder"] == SUB
    assert out["branch"] == BRANCH
    assert os.path.realpath(out["local_path"]) == os.path.realpath(str(clone / SUB))


def test_enrich_scheduled_params_whole_repo_stays_subfolder_less(clone):
    """Whole-repo wiki: init.subfolder absent/'' → params NEVER gains a
    subfolder key (byte-identical to pre-P6; keeps params_hash stable)."""
    from api.job_scheduler import _enrich_scheduled_params
    _seed_wiki("whole-base", "", {"p": ["a.py"]}, {"p": "# whole\n"}, str(clone))
    whole_key = make_repo_key(REPO_TYPE, OWNER, REPO, LANG, BRANCH)

    out = _enrich_scheduled_params(whole_key, {})
    assert "subfolder" not in out          # no phantom scope
    assert out["branch"] == BRANCH


async def test_scheduled_scoped_stale_update_targets_own_scope(
    clone, store, monkeypatch,
):
    """End-to-end: a SCHEDULED (params-less) scoped job, after _enrich, runs a
    STALE_UPDATE that advances only the SCOPED baseline (proves the recovered
    subfolder threads all the way through)."""
    from api.job_scheduler import _enrich_scheduled_params
    base = _commit(clone, {"fortincm/gui/a.py": "old\n"}, "init")
    _seed_wiki(base, "", {"p": ["fortincm/gui/a.py"]}, {"p": "# whole\n"},
               str(clone))
    _seed_wiki(base, SUB, {"a": ["gui/a.py"]}, {"a": "# scoped\n"},
               str(clone / SUB))
    _commit(clone, {"fortincm/gui/a.py": "new\n"}, "edit")

    selector = json.dumps({
        "to_update": [{"page_id": "a", "priority": 1, "reason": "x"}],
        "summary": "x"})
    updater = json.dumps({"mode": "full_rewrite",
                          "content": "# scoped\n\nUPDATED scoped\n"})
    cross = json.dumps({"to_update": [], "summary": "none"})
    _stub_llm(monkeypatch, [selector, updater, cross])

    scoped_key = make_repo_key(REPO_TYPE, OWNER, REPO, LANG, BRANCH, SUB)
    # Simulate the scheduler path: empty params -> enrich -> create_job.
    enriched = _enrich_scheduled_params(scoped_key, {"provider": PROVIDER})
    job = await store.create_job(
        job_type=JobType.STALE_UPDATE, repo_key=scoped_key,
        trigger=TriggerType.SCHEDULED, priority=Priority.NORMAL,
        provider=PROVIDER, params=enriched)
    await store.transition(job.job_id, JobStatus.RUNNING)
    fresh = await store.get_job(job.job_id)
    await handle_stale_update(fresh, store)

    head = _git(clone, "rev-parse", "HEAD").stdout.strip()
    assert _baseline_commit(REPO_TYPE, OWNER, REPO, LANG, BRANCH, SUB) == head
    assert _baseline_commit(REPO_TYPE, OWNER, REPO, LANG, BRANCH, "") == base


def test_enrich_scheduled_params_key_mismatch_leaves_subfolder_unset(
    clone, monkeypatch,
):
    """If the recovered init.subfolder does NOT hash back to the scoped key's
    segment (corrupt metadata), _enrich must NOT set subfolder → the handler's
    scope guard then fails loudly instead of silently corrupting whole-repo."""
    import api.job_scheduler as js
    _seed_wiki("scope-base", SUB, {"a": ["gui/a.py"]}, {"a": "# scoped\n"},
               str(clone / SUB))
    scoped_key = make_repo_key(REPO_TYPE, OWNER, REPO, LANG, BRANCH, SUB)

    # Corrupt generation.yaml so init.subfolder is a DIFFERENT value that won't
    # validate against the key's segment (scope_id(branch,'wrong') != segment).
    storage_dir = wiki_storage.get_storage_dir(
        OWNER, REPO, REPO_TYPE, LANG, BRANCH, SUB)
    wiki_storage.update_generation_yaml_safe(storage_dir, {
        "init": {"repo_path": str(clone / SUB), "branch": BRANCH,
                 "subfolder": "wrong"}})

    out = js._enrich_scheduled_params(scoped_key, {"provider": PROVIDER})
    assert "subfolder" not in out          # invalid scope → NOT set (fail-closed)
    # branch/local_path are still recovered (they don't depend on the scope hash).
    assert out["branch"] == BRANCH


def test_enrich_scheduled_params_empty_param_does_not_suppress_recovery(clone):
    """A scoped key whose params carry an EMPTY subfolder must still trigger
    recovery (an empty value must not suppress recovery for a scoped key)."""
    from api.job_scheduler import _enrich_scheduled_params
    _seed_wiki("scope-base", SUB, {"a": ["gui/a.py"]}, {"a": "# scoped\n"},
               str(clone / SUB))
    scoped_key = make_repo_key(REPO_TYPE, OWNER, REPO, LANG, BRANCH, SUB)

    out = _enrich_scheduled_params(
        scoped_key, {"provider": PROVIDER, "subfolder": ""})
    assert out["subfolder"] == SUB         # empty value did not block recovery


# ---------------------------------------------------------------------------
# Fix 2 (E) — conflict baseline-source git show uses <subfolder>/<path>
# ---------------------------------------------------------------------------

async def test_conflict_baseline_source_prefixes_subfolder(clone, monkeypatch):
    """`git show <commit>:<path>` is git-ROOT-relative, so a scoped conflict's
    scope-relative citation must be prefixed with the subfolder. Assert the path
    handed to read_file_at_commit is `<subfolder>/<citation>`."""
    import api.jobs.conflict_reconcile as cr
    base = _commit(clone, {"fortincm/gui/auth.py": "real source\n"}, "init")
    _seed_wiki(base, SUB, {"a": ["gui/auth.py"]}, {"a": "# scoped\n"},
               str(clone / SUB))
    scoped_key = make_repo_key(REPO_TYPE, OWNER, REPO, LANG, BRANCH, SUB)
    ctx = _wiki_context(scoped_key)

    seen = {}

    def fake_read(repo_path, commit, rel_path, **kw):
        seen["repo_path"] = repo_path
        seen["commit"] = commit
        seen["rel_path"] = rel_path
        return "real source\n"

    # _verify_and_fix imports read_file_at_commit from api.git_log locally, so
    # patch it at the source module.
    monkeypatch.setattr("api.git_log.read_file_at_commit", fake_read)

    captured = {}

    async def fake_llm(provider, model, prompt, cwd=None, effort=None):
        captured["baseline_source_in_prompt"] = "real source" in prompt
        return json.dumps({"verdict": "no_discrepancy", "reason": "ok"})

    from api import wiki_llm
    monkeypatch.setattr(wiki_llm, "call_llm", fake_llm)

    class _Conflict:
        page_id = "a"
        source_ref = "gui/auth.py:12"        # SCOPE-relative citation
        wiki_claim = "claims X"
        source_truth = "truth Y"
        note = None

    class _Job:
        provider = PROVIDER
        def params_dict(self):
            return {}

    await cr._verify_and_fix(_Job(), _Conflict(), ctx, "# scoped\n")

    # The path handed to git show is CLONE-relative (subfolder prefixed).
    assert seen["rel_path"] == f"{SUB}/gui/auth.py"
    assert seen["commit"] == base
    assert captured["baseline_source_in_prompt"] is True


async def test_conflict_baseline_source_whole_repo_no_prefix(clone, monkeypatch):
    """Whole-repo conflict: citation handed to git show UNCHANGED (no prefix)."""
    import api.jobs.conflict_reconcile as cr
    base = _commit(clone, {"src/auth.py": "x\n"}, "init")
    _seed_wiki(base, "", {"a": ["src/auth.py"]}, {"a": "# whole\n"}, str(clone))
    whole_key = make_repo_key(REPO_TYPE, OWNER, REPO, LANG, BRANCH)
    ctx = _wiki_context(whole_key)

    seen = {}

    def fake_read(repo_path, commit, rel_path, **kw):
        seen["rel_path"] = rel_path
        return "x\n"
    monkeypatch.setattr("api.git_log.read_file_at_commit", fake_read)

    async def fake_llm(provider, model, prompt, cwd=None, effort=None):
        return json.dumps({"verdict": "no_discrepancy", "reason": "ok"})
    from api import wiki_llm
    monkeypatch.setattr(wiki_llm, "call_llm", fake_llm)

    class _Conflict:
        page_id = "a"
        source_ref = "src/auth.py:5"
        wiki_claim = "x"
        source_truth = "y"
        note = None

    class _Job:
        provider = PROVIDER
        def params_dict(self):
            return {}

    await cr._verify_and_fix(_Job(), _Conflict(), ctx, "# whole\n")
    assert seen["rel_path"] == "src/auth.py"      # byte-identical, no prefix


# ---------------------------------------------------------------------------
# Fix 3b (G) — conflict subfolder recovery FAILS CLOSED
# ---------------------------------------------------------------------------

def test_wiki_context_scoped_fails_closed_when_subfolder_unrecoverable(
    clone, monkeypatch,
):
    """A provably-scoped key whose subfolder can't be recovered/validated must
    return None (skip → dismissed_invalid), NEVER fall back to the whole-repo
    wiki."""
    import api.jobs.conflict_reconcile as cr
    base = _commit(clone, {"fortincm/x.py": "x\n"}, "init")
    _seed_wiki(base, SUB, {"a": ["x.py"]}, {"a": "# scoped\n"}, str(clone / SUB))
    scoped_key = make_repo_key(REPO_TYPE, OWNER, REPO, LANG, BRANCH, SUB)

    # branch_for_key still works (returns BRANCH) but subfolder_for_key is
    # broken to simulate a lost/corrupt init.subfolder → recovery returns "".
    monkeypatch.setattr(cr.wiki_storage, "subfolder_for_key", lambda k: "")

    ctx = cr._wiki_context(scoped_key)
    assert ctx is None     # fail-closed: refuses to target whole-repo


def test_wiki_context_scoped_fails_closed_when_subfolder_mismatches(
    clone, monkeypatch,
):
    """A recovered subfolder that does NOT hash back to the key segment is
    rejected (cross-check, mirroring P4)."""
    import api.jobs.conflict_reconcile as cr
    base = _commit(clone, {"fortincm/x.py": "x\n"}, "init")
    _seed_wiki(base, SUB, {"a": ["x.py"]}, {"a": "# scoped\n"}, str(clone / SUB))
    scoped_key = make_repo_key(REPO_TYPE, OWNER, REPO, LANG, BRANCH, SUB)

    # Return a DIFFERENT subfolder → scope_id(branch, "wrong") != key segment.
    monkeypatch.setattr(cr.wiki_storage, "subfolder_for_key", lambda k: "wrong")
    ctx = cr._wiki_context(scoped_key)
    assert ctx is None


def test_wiki_context_whole_repo_ignores_corrupt_nonempty_subfolder(
    clone, monkeypatch,
):
    """Whole-repo key (segment == branch_id): a corrupt non-empty recovered
    subfolder must be IGNORED (forced to '') so the conflict reads the
    whole-repo dir, never a scoped dir. Closes the whole-repo direction of the
    cross-check."""
    import api.jobs.conflict_reconcile as cr
    _seed_wiki("whole-base", "", {"a": ["a.py"]}, {"a": "# whole\n"}, str(clone))
    whole_key = make_repo_key(REPO_TYPE, OWNER, REPO, LANG, BRANCH)

    # Corrupt: subfolder_for_key returns a stray non-empty value for a key whose
    # segment is the bare branch_id (whole repo).
    monkeypatch.setattr(cr.wiki_storage, "subfolder_for_key", lambda k: "evil")
    ctx = cr._wiki_context(whole_key)
    assert ctx is not None
    rt, ow, rp, lg, branch, storage_dir, repo_path, baseline, subfolder = ctx
    assert subfolder == ""      # stray value ignored
    expected_dir = wiki_storage.get_storage_dir(OWNER, REPO, REPO_TYPE, LANG, BRANCH)
    assert os.path.realpath(storage_dir) == os.path.realpath(expected_dir)
    assert baseline == "whole-base"


# ---------------------------------------------------------------------------
# _sources_to_repo_relative — reverted to pre-P6 always-prefix (Codex D)
# ---------------------------------------------------------------------------

def test_sources_to_repo_relative_real_module_prefixes():
    """Real module page (`<mod>__<stem>`): the module name is prefixed so the
    module-relative source becomes root-relative and intersects the diff. This
    is the scoped MULTI-MODULE case (real dirs like fortincm/gui) and is the
    pre-P6 behavior, unchanged."""
    from api.jobs.stale_update import _sources_to_repo_relative
    assert _sources_to_repo_relative("gui__auth", ["auth.py"]) == ["gui/auth.py"]


def test_sources_to_repo_relative_repo_and_flat_pages_unchanged():
    """__repo__ and un-namespaced (flat) pages keep their stored paths."""
    from api.jobs.stale_update import _sources_to_repo_relative
    assert _sources_to_repo_relative("__repo__overview", ["a.py"]) == ["a.py"]
    assert _sources_to_repo_relative("auth", ["src/auth.py"]) == ["src/auth.py"]


def test_sources_to_repo_relative_synthetic_root_gap_documented():
    """KNOWN pre-existing gap (NOT introduced by P6): a synthetic-root page's
    sources are stored relative to the analysis ROOT, but the mapper still
    prefixes the slug → the result does NOT match a root-relative changed path.
    Asserted here so the documented gap is pinned (whole-repo AND scoped behave
    identically; the updater falls back to agentic investigation)."""
    from api.jobs.stale_update import _sources_to_repo_relative
    # slug `acme`, source already root-relative `gui/a.py` → slug-prefixed.
    assert _sources_to_repo_relative("acme__overview", ["gui/a.py"]) == [
        "acme/gui/a.py"]   # would NOT intersect a real `gui/a.py` change


# ---------------------------------------------------------------------------
# Remote-style handler (repo_path == scope_root) + clone-root git ops
# ---------------------------------------------------------------------------

async def test_handler_remote_style_repo_path_is_scope_root(
    clone, store, monkeypatch,
):
    """Remote onboard: _enrich sets local_path = init.repo_path = scope_root.
    repo_toplevel must recover clone_root from it; git-metadata (HEAD) runs at
    clone_root; analysis (diff + LLM cwd) at scope_root; baseline scoped."""
    base = _commit(clone, {"fortincm/gui/a.py": "old\n"}, "init")
    _seed_wiki(base, SUB, {"a": ["gui/a.py"]}, {"a": "# scoped\n"},
               str(clone / SUB))
    _commit(clone, {"fortincm/gui/a.py": "new\n"}, "edit")

    selector = json.dumps({
        "to_update": [{"page_id": "a", "priority": 1, "reason": "x"}],
        "summary": "x"})
    updater = json.dumps({"mode": "full_rewrite", "content": "# scoped\n\nNEW\n"})
    cross = json.dumps({"to_update": [], "summary": "none"})
    calls = _stub_llm(monkeypatch, [selector, updater, cross])

    head_calls = []
    real_head = git_log.head_sha

    def spy_head(p):
        head_calls.append(os.path.realpath(p))
        return real_head(p)
    monkeypatch.setattr("api.jobs.stale_update.head_sha", spy_head)

    pull_calls = []

    def spy_pull(p, **kw):
        pull_calls.append(os.path.realpath(p))
        return PullStatus.SKIPPED
    monkeypatch.setattr("api.jobs.stale_update._git_pull", spy_pull)

    # local_path == scope_root (the subfolder), NOT clone_root — remote style.
    job = await _create_job(store, repo_path=str(clone / SUB), subfolder=SUB)
    await store.transition(job.job_id, JobStatus.RUNNING)
    fresh = await store.get_job(job.job_id)
    await handle_stale_update(fresh, store)

    head = _git(clone, "rev-parse", "HEAD").stdout.strip()
    # Scoped baseline advanced (resolved its own scope despite scope_root path).
    assert _baseline_commit(REPO_TYPE, OWNER, REPO, LANG, BRANCH, SUB) == head
    # Git-metadata ran at CLONE_ROOT (resolved via repo_toplevel).
    clone_real = os.path.realpath(str(clone))
    assert pull_calls == [clone_real]
    assert all(h == clone_real for h in head_calls), head_calls
    # LLM ran with cwd == SCOPE_ROOT.
    scope_real = os.path.realpath(str(clone / SUB))
    assert os.path.realpath(calls[0]["cwd"]) == scope_real


# ---------------------------------------------------------------------------
# Fix: whole-repo skips repo_toplevel (no extra git call)
# ---------------------------------------------------------------------------

async def test_whole_repo_skips_repo_toplevel(clone, store, monkeypatch):
    """For subfolder='' the handler must NOT call repo_toplevel (byte-identical
    no-op: clone_root == scope_root == repo_path)."""
    base = _commit(clone, {"src/a.py": "x\n"}, "init")
    _seed_wiki(base, "", {"a": ["src/a.py"]}, {"a": "# whole\n"}, str(clone))
    # No new commit → up-to-date no-op path (still must not call repo_toplevel).
    _stub_llm(monkeypatch, [])

    called = {"n": 0}

    def boom(p):
        called["n"] += 1
        raise AssertionError("repo_toplevel must NOT be called for whole-repo")
    monkeypatch.setattr("api.jobs.stale_update.git_log_repo_toplevel", boom)

    job = await _create_job(store, repo_path=str(clone), subfolder="")
    await store.transition(job.job_id, JobStatus.RUNNING)
    fresh = await store.get_job(job.job_id)
    await handle_stale_update(fresh, store)
    assert called["n"] == 0


# ---------------------------------------------------------------------------
# Fix 3c (G) — scope_root existence check
# ---------------------------------------------------------------------------

async def test_scoped_stale_update_fails_when_scope_root_missing(
    clone, store, monkeypatch,
):
    """If the subfolder doesn't exist in the checkout (moved/deleted upstream),
    a scoped run fails with a clear error instead of silently advancing."""
    base = _commit(clone, {"other/x.py": "x\n"}, "init")   # NO `gone/` dir
    gone = "gone-subdir"
    _seed_wiki(base, gone, {"a": ["x.py"]}, {"a": "# scoped\n"},
               str(clone / gone))
    _stub_llm(monkeypatch, [])

    job = await _create_job(store, repo_path=str(clone), subfolder=gone)
    await store.transition(job.job_id, JobStatus.RUNNING)
    fresh = await store.get_job(job.job_id)
    with pytest.raises(RuntimeError) as ei:
        await handle_stale_update(fresh, store)
    assert "scope root does not exist" in str(ei.value).lower()


async def test_scoped_stale_update_fails_when_pull_deletes_scope(
    clone, store, monkeypatch,
):
    """Post-pull guard: the subfolder EXISTS at start (pre-pull check passes) but
    the pull removes it upstream → the post-pull check fails with the clear
    diagnostic instead of diffing a missing dir and advancing the baseline."""
    import shutil
    base = _commit(clone, {"fortincm/gui/a.py": "x\n"}, "init")
    _seed_wiki(base, SUB, {"a": ["gui/a.py"]}, {"a": "# scoped\n"},
               str(clone / SUB))
    _stub_llm(monkeypatch, [])

    scope_dir = clone / SUB

    def deleting_pull(p, **kw):
        # Simulate a pull that removed the subfolder from the checkout.
        shutil.rmtree(scope_dir)
        return PullStatus.OK
    monkeypatch.setattr("api.jobs.stale_update._git_pull", deleting_pull)

    job = await _create_job(store, repo_path=str(clone), subfolder=SUB)
    await store.transition(job.job_id, JobStatus.RUNNING)
    fresh = await store.get_job(job.job_id)
    with pytest.raises(RuntimeError) as ei:
        await handle_stale_update(fresh, store)
    msg = str(ei.value).lower()
    assert "scope root does not exist" in msg
    assert "after the pull" in msg
    # Baseline must NOT have advanced (still the seeded base).
    assert _baseline_commit(REPO_TYPE, OWNER, REPO, LANG, BRANCH, SUB) == base


# ---------------------------------------------------------------------------
# Authoritative handler scope guard — fail CLOSED, never silently whole-repo
# ---------------------------------------------------------------------------

async def test_scoped_key_with_empty_params_subfolder_fails_closed(
    clone, store, monkeypatch,
):
    """A STALE job whose repo_key is SCOPED but whose params carry NO subfolder
    (e.g. _enrich left it unset because recovery didn't validate) must FAIL with
    a scope-mismatch — it must NOT fall through to reading/writing the WHOLE-REPO
    wiki. This is the authoritative handler guard (independent of _enrich)."""
    base = _commit(clone, {"fortincm/gui/a.py": "x\n"}, "init")
    # Seed the WHOLE-REPO wiki so a fail-OPEN bug would find storage to corrupt.
    _seed_wiki(base, "", {"a": ["gui/a.py"]}, {"a": "# whole\n"}, str(clone))
    _stub_llm(monkeypatch, [])

    # Scoped repo_key, but params deliberately OMIT subfolder.
    scoped_key = make_repo_key(REPO_TYPE, OWNER, REPO, LANG, BRANCH, SUB)
    job = await store.create_job(
        job_type=JobType.STALE_UPDATE, repo_key=scoped_key,
        trigger=TriggerType.MANUAL, priority=Priority.NORMAL, provider=PROVIDER,
        params={"owner": OWNER, "repo": REPO, "repo_type": REPO_TYPE,
                "language": LANG, "local_path": str(clone), "branch": BRANCH},
    )
    await store.transition(job.job_id, JobStatus.RUNNING)
    fresh = await store.get_job(job.job_id)
    with pytest.raises(RuntimeError) as ei:
        await handle_stale_update(fresh, store)
    assert "scope mismatch" in str(ei.value).lower()
    # The whole-repo wiki's baseline is untouched (never advanced by the scoped job).
    assert _baseline_commit(REPO_TYPE, OWNER, REPO, LANG, BRANCH, "") == base


async def test_scoped_key_with_wrong_params_subfolder_fails_closed(
    clone, store, monkeypatch,
):
    """A non-empty but WRONG params.subfolder (e.g. a stale schedule value that
    bypassed _enrich validation) that doesn't reconstruct the key segment also
    fails closed rather than mis-scoping."""
    base = _commit(clone, {"fortincm/gui/a.py": "x\n", "other/b.py": "y\n"}, "init")
    _stub_llm(monkeypatch, [])
    scoped_key = make_repo_key(REPO_TYPE, OWNER, REPO, LANG, BRANCH, SUB)  # "fortincm"
    job = await store.create_job(
        job_type=JobType.STALE_UPDATE, repo_key=scoped_key,
        trigger=TriggerType.MANUAL, priority=Priority.NORMAL, provider=PROVIDER,
        params={"owner": OWNER, "repo": REPO, "repo_type": REPO_TYPE,
                "language": LANG, "local_path": str(clone), "branch": BRANCH,
                "subfolder": "other"},   # wrong: key was built with "fortincm"
    )
    await store.transition(job.job_id, JobStatus.RUNNING)
    fresh = await store.get_job(job.job_id)
    with pytest.raises(RuntimeError) as ei:
        await handle_stale_update(fresh, store)
    assert "scope mismatch" in str(ei.value).lower()
