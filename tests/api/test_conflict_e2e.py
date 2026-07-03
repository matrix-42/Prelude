"""End-to-end test of the wiki<->source conflict-feedback loop.

Unlike `test_conflict_reconcile.py` (which monkeypatches `wiki_storage`), this
suite drives the WHOLE loop against a REAL throwaway git repo + a REAL wiki
written under the tmp wiki root the autouse `_isolate_env` fixture provisions:

  report a conflict over HTTP
    -> the CONFLICT_RECONCILE handler re-verifies against the SOURCE checked
       out at the wiki's BASELINE commit (via `git show`)
    -> the page on disk is edited (the heal) OR the report is dismissed
    -> the result is observable through the read API.

Plus: the downloadable skill package carries the conflict reporter, the
reporter is valid bash, and the intake gate can be disabled.

No real network, no real LLM — the LLM is the `llm_stub` fixture and the only
subprocesses are `git` against the local throwaway repo (no remote).
"""
from __future__ import annotations

import io
import json
import os
import subprocess
import zipfile
from pathlib import Path

import pytest

from api import wiki_storage
from api.conflict_model import ConflictStatus
from api.job_model import (
    JobType,
    Priority,
    TriggerType,
    branch_id,
    make_repo_key,
)
from api.job_store import SENTINEL_CONFLICT_REPO_KEY

pytestmark = pytest.mark.api


# ---------------------------------------------------------------------------
# Fixture identity. The WRONG claim is an underscore where the source has a
# hyphen; the heal flips it back.
# ---------------------------------------------------------------------------
REPO_TYPE = "local"
OWNER = "alice"
REPO = "queuesvc"
LANGUAGE = "en"
BRANCH = "main"

CORRECT_QUEUE = "topic-notification-message_queue"   # what the source really says
WRONG_QUEUE = "topic-notification_message_queue"     # what the wiki wrongly claims
SOURCE_FILE = "src/Sub.java"
PAGE_ID = "__repo__architecture-overview"
SECTION_HEADING = "Message Queues"
PROVIDER = "claude-code-subscription"


def _git(repo: Path, *args: str) -> str:
    out = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True, text=True, check=True,
    )
    return out.stdout.strip()


def _page_markdown(queue_name: str) -> str:
    return (
        "# Architecture Overview\n\n"
        "This service publishes domain events to a message broker.\n\n"
        f"## {SECTION_HEADING}\n\n"
        f"Subscribers consume from the `{queue_name}` queue, declared in "
        f"`{SOURCE_FILE}`.\n\n"
        "## Other Notes\n\n"
        "Nothing else of interest here.\n"
    )


@pytest.fixture
def wiki(tmp_path):
    """Build a real git repo + a real wiki on disk and return the handle.

    Returns an object exposing: key, storage_dir, repo_path, baseline,
    page_path, page_id. The wiki page documents the source but with a WRONG
    claim (underscore where the source has a hyphen).
    """
    # --- 1. Real git repo with the source file ---
    repo_path = tmp_path / "src_repo"
    (repo_path / "src").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", BRANCH, str(repo_path)], check=True)
    _git(repo_path, "config", "user.email", "t@example.com")
    _git(repo_path, "config", "user.name", "Test")
    _git(repo_path, "config", "commit.gpgsign", "false")

    (repo_path / SOURCE_FILE).write_text(
        "package demo;\n"
        "public class Sub {\n"
        f'    static final String QUEUE = "{CORRECT_QUEUE}";\n'
        "}\n",
        encoding="utf-8",
    )
    _git(repo_path, "add", "-A")
    _git(repo_path, "commit", "-q", "-m", "initial")
    baseline = _git(repo_path, "rev-parse", "HEAD")

    # --- 2. Compute the branch-aware wiki key ---
    key = make_repo_key(REPO_TYPE, OWNER, REPO, LANGUAGE, BRANCH)
    # Sanity: the key carries the hashed branch segment.
    assert branch_id(BRANCH) in key

    # --- 3. Write the wiki page (with the WRONG claim) on disk ---
    storage_dir = Path(
        wiki_storage.get_storage_dir(OWNER, REPO, REPO_TYPE, LANGUAGE, BRANCH)
    )
    page_path = Path(wiki_storage._resolve_multi_page_path(str(storage_dir), PAGE_ID))
    page_path.parent.mkdir(parents=True, exist_ok=True)
    page_path.write_text(_page_markdown(WRONG_QUEUE), encoding="utf-8")

    # round-trip: read_page must return exactly what we wrote
    rt = wiki_storage.read_page(OWNER, REPO, REPO_TYPE, LANGUAGE, PAGE_ID, BRANCH)
    assert rt == _page_markdown(WRONG_QUEUE), "page_id did not map under storage_dir"
    assert WRONG_QUEUE in rt and CORRECT_QUEUE not in rt

    # --- 4. generation.yaml so the server can resolve branch + baseline + repo ---
    wiki_storage.update_generation_yaml_safe(
        str(storage_dir),
        {
            "init": {
                "owner": OWNER,
                "repo": REPO,
                "repo_type": REPO_TYPE,
                "language": LANGUAGE,
                "branch": BRANCH,
                "repo_path": str(repo_path),
            },
            "git": {
                "branch": BRANCH,
                "commit_sha": baseline,
            },
        },
    )

    # VERIFY the fixture is correct: branch round-trips through the key.
    assert wiki_storage.branch_for_key(key) == BRANCH, (
        "branch_for_key must recover 'main' from generation.yaml; the key's "
        "b-<hex> segment must match branch_id('main')"
    )

    class _Wiki:
        pass

    w = _Wiki()
    w.key = key
    w.storage_dir = storage_dir
    w.repo_path = repo_path
    w.baseline = baseline
    w.page_path = page_path
    w.page_id = PAGE_ID
    return w


def _fix_response() -> str:
    """LLM verdict that heals the page: replace the section body so the queue
    name uses the hyphen the source actually shows."""
    return json.dumps({
        "verdict": "fix",
        "reason": "hyphen not underscore",
        "mode": "edits",
        "edits": [{
            "op": "replace_section_body",
            "heading_path": [SECTION_HEADING],
            "new_body": (
                f"Subscribers consume from the `{CORRECT_QUEUE}` queue, "
                f"declared in `{SOURCE_FILE}`."
            ),
        }],
    })


async def _make_reconcile_job(store):
    return await store.create_job(
        job_type=JobType.CONFLICT_RECONCILE,
        repo_key=SENTINEL_CONFLICT_REPO_KEY,
        trigger=TriggerType.SCHEDULED,
        priority=Priority.NORMAL,
        provider=PROVIDER,
        params={},
    )


# ===========================================================================
# 1. Full heal loop: report -> reconcile fixes the page -> verify via API
# ===========================================================================

async def test_full_heal_loop(client, wiki, llm_stub):
    from api.api import _get_store
    import api.jobs.conflict_reconcile as cr

    # --- report a conflict over HTTP ---
    r = await client.post("/api/wiki/conflicts", json={
        "key": wiki.key,
        "page_id": wiki.page_id,
        "wiki_claim": f"queue is {WRONG_QUEUE}",
        "source_truth": f"queue is {CORRECT_QUEUE}",
        "source_ref": f"{SOURCE_FILE}:1",
    })
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["was_new"] is True
    assert body["status"] == ConflictStatus.PENDING.value

    # --- run the reconcile handler against the SAME store the API used ---
    store = _get_store()
    llm_stub.set_response(_fix_response())
    job = await _make_reconcile_job(store)
    await cr.handle_conflict_reconcile(job, store)

    # The LLM was actually consulted with the repo as cwd (re-verify @ baseline).
    assert llm_stub.calls, "reconcile must call the LLM for a present page"
    assert llm_stub.calls[-1]["cwd"] == str(wiki.repo_path)

    # --- the page on disk is healed ---
    healed = wiki_storage.read_page(
        OWNER, REPO, REPO_TYPE, LANGUAGE, wiki.page_id, BRANCH)
    assert CORRECT_QUEUE in healed
    assert WRONG_QUEUE not in healed

    # --- the conflict is observable as resolved_fixed via the read API ---
    g = await client.get(f"/api/wiki/conflicts/{wiki.key}")
    assert g.status_code == 200, g.text
    conflicts = g.json()["conflicts"]
    assert len(conflicts) == 1
    assert conflicts[0]["status"] == ConflictStatus.RESOLVED_FIXED.value


# ===========================================================================
# 2. False alarm: source agrees with the page -> dismissed, page untouched
# ===========================================================================

async def test_false_alarm_dismissed_and_page_unchanged(client, wiki, llm_stub):
    from api.api import _get_store
    import api.jobs.conflict_reconcile as cr

    before = wiki.page_path.read_text(encoding="utf-8")

    r = await client.post("/api/wiki/conflicts", json={
        "key": wiki.key,
        "page_id": wiki.page_id,
        "wiki_claim": "spurious complaint about a correct page",
        "source_truth": "actually it is fine",
        "source_ref": f"{SOURCE_FILE}:1",
    })
    assert r.status_code == 200, r.text

    store = _get_store()
    llm_stub.set_response(json.dumps({
        "verdict": "no_discrepancy",
        "reason": "the page already matches the source",
    }))
    job = await _make_reconcile_job(store)
    await cr.handle_conflict_reconcile(job, store)

    # Page byte-for-byte unchanged.
    assert wiki.page_path.read_text(encoding="utf-8") == before

    g = await client.get(f"/api/wiki/conflicts/{wiki.key}")
    conflicts = g.json()["conflicts"]
    assert len(conflicts) == 1
    assert conflicts[0]["status"] == \
        ConflictStatus.DISMISSED_ALREADY_CORRECT.value


# ===========================================================================
# 3. Skill package carries the reporter
# ===========================================================================

async def test_skill_package_carries_reporter(client, wiki):
    r = await client.get(
        f"/api/wiki/skill-package/{wiki.key}",
        params={"server_url": "http://x"},
    )
    assert r.status_code == 200, r.text
    assert r.headers["content-type"] == "application/zip"

    with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
        names = set(zf.namelist())
        # Skill v2: ONE unified script; the legacy pair is gone.
        assert "prelude/scripts/prelude.sh" in names
        assert "prelude/scripts/report-conflict.sh" not in names
        assert "prelude/scripts/sync.sh" not in names
        skill_md = zf.read("prelude/SKILL.md").decode("utf-8")
    assert "prelude.sh" in skill_md
    assert "conflict" in skill_md


# ===========================================================================
# 4. The bundled script is valid bash (syntax check, no execution)
# ===========================================================================

def test_report_conflict_helper_is_valid_bash():
    repo_root = Path(__file__).resolve().parents[2]
    script = repo_root / "api" / "skill_template" / "scripts" / "prelude.sh"
    assert script.is_file(), script
    proc = subprocess.run(
        ["bash", "-n", str(script)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr


# ===========================================================================
# 5. Report intake gate end-to-end: server-disabled -> 503
# ===========================================================================

async def test_intake_gate_disabled_returns_503(client, wiki, monkeypatch):
    monkeypatch.setenv("PRELUDE_CONFLICT_INTAKE_DISABLED", "1")
    r = await client.post("/api/wiki/conflicts", json={
        "key": wiki.key,
        "page_id": wiki.page_id,
        "wiki_claim": f"queue is {WRONG_QUEUE}",
        "source_ref": f"{SOURCE_FILE}:1",
    })
    assert r.status_code == 503, r.text


async def test_conflict_report_on_subfolder_scoped_wiki(client, tmp_wiki_root):
    """Live finding 2026-07-03 (real-agent corpus): the conflict endpoint
    recomputed the storage dir WITHOUT the subfolder (it is folded into the
    key hash), 404'd every report from a subfolder-scoped wiki, and
    fail-open silently dropped two genuine agent conflict reports."""
    from api import wiki_storage
    from api.job_model import make_repo_key

    OW, RP, RT, LG, BR, SUB = "sfo", "sfr", "github", "en", "dev", "scope/x"
    key = make_repo_key(RT, OW, RP, LG, BR, SUB)
    wiki_storage.ensure_storage_dir(OW, RP, RT, LG, BR, SUB)
    wiki_storage.save_manifest(
        OW, RP, RT, LG,
        wiki_structure={"id": RP, "title": RP,
                        "pages": [{"id": "m1__page-1", "filePaths": [],
                                   "title": "P1"}]},
        repo_info={"owner": OW, "repo": RP, "type": RT},
        git={"commit": "cafe", "branch": BR}, branch=BR, subfolder=SUB)
    sd = wiki_storage.get_storage_dir(OW, RP, RT, LG, BR, SUB)
    import os
    from pathlib import Path
    pp = Path(sd) / "modules" / "m1" / "pages" / "page-1.md"
    pp.parent.mkdir(parents=True, exist_ok=True)
    pp.write_text("# P1\n\nclaims X.\n")
    wiki_storage.update_generation_yaml_safe(sd, {
        "init": {"owner": OW, "repo": RP, "repo_type": RT, "language": LG,
                 "branch": BR, "subfolder": SUB},
        "git": {"commit_sha": "cafe", "branch": BR}})

    r = await client.post("/api/wiki/conflicts", json={
        "key": key, "page_id": "m1__page-1",
        "wiki_claim": "claims X", "source_truth": "source shows Y",
        "source_ref": "a.java:1"})
    assert r.status_code == 200, r.text
    assert r.json()["id"] > 0
