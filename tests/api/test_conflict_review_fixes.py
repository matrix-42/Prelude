"""Regression tests for the Codex-review fixes on the conflict feedback loop:
  1. page_id path-safety (intake 400 + handler guard) — traversal vector.
  2. same-page re-read in the reconcile run — a later fix must not clobber an
     earlier one written in the same run.
(The dedup-writes-no-event fix is covered in test_conflict_store.py.)
"""
import json
import os

import pytest

from api import wiki_storage
from api.conflict_model import is_safe_page_id
from api.job_model import JobType, Priority, TriggerType, make_repo_key

pytestmark = pytest.mark.api


@pytest.fixture
def store():
    from api.job_store import JobStore
    return JobStore()  # PRELUDE_DB_PATH is the tmp db (autouse _isolate_env)


SAFE_IDS = [
    "__repo__architecture-overview", "common__page-1", "nacos-cli__page-6",
    "architecture-overview", "a", "A_b-1",
]
UNSAFE_IDS = [
    "../evil", "a/b", "a\\b", "..", "", "mod__../../x", "a/..", "x/y/z",
    None, 123, "a b", "a.b", "with..dots", "/etc/passwd",
]


@pytest.mark.unit
@pytest.mark.parametrize("pid", SAFE_IDS)
def test_is_safe_page_id_accepts(pid):
    assert is_safe_page_id(pid) is True


@pytest.mark.unit
@pytest.mark.parametrize("pid", UNSAFE_IDS)
def test_is_safe_page_id_rejects(pid):
    assert is_safe_page_id(pid) is False


async def test_intake_rejects_unsafe_page_id(client, monkeypatch):
    import api.api as apimod
    key = "github__o__r__b-deadbeef__en"
    # Resolution would otherwise succeed — the page_id guard fires first.
    monkeypatch.setattr(apimod._ws, "find_key_by_repo_branch",
                        lambda repo, branch, subfolder=None: [key])
    monkeypatch.setattr(apimod._ws, "branch_for_key", lambda k: "main")
    monkeypatch.setattr(apimod._ws, "read_page", lambda *a, **kw: "# page")
    r = await client.post("/api/wiki/conflicts", json={
        "key": key, "page_id": "../../etc/passwd", "wiki_claim": "x"})
    assert r.status_code == 400
    # A safe page_id with the same stubs succeeds.
    r2 = await client.post("/api/wiki/conflicts", json={
        "key": key, "page_id": "common__page-1", "wiki_claim": "x"})
    assert r2.status_code == 200


async def test_same_page_second_fix_does_not_clobber_first(store, monkeypatch):
    """Two conflicts on the SAME page in one run: each fixes a different
    section. With the post-claim re-read, both fixes survive; without it the
    second would write from the stale pre-first snapshot and drop the first."""
    import api.jobs.conflict_reconcile as cr
    from api import wiki_llm
    from api.job_store import SENTINEL_CONFLICT_REPO_KEY

    owner, repo, rt, lang, branch = "o", "r", "local", "en", "main"
    key = make_repo_key(rt, owner, repo, lang, branch)
    storage_dir = wiki_storage.get_storage_dir(owner, repo, rt, lang, branch)
    page_id = "mod__page-1"
    page_path = wiki_storage._resolve_multi_page_path(storage_dir, page_id)
    os.makedirs(os.path.dirname(page_path), exist_ok=True)
    with open(page_path, "w", encoding="utf-8") as f:
        f.write("# Title\n\n## Section A\n\naaa-old\n\n## Section B\n\nbbb-old\n")

    ctx = (rt, owner, repo, lang, branch, storage_dir, None, None)
    monkeypatch.setattr(cr, "_wiki_context", lambda rk: ctx)

    c1, _ = await store.report_conflict(
        repo_key=key, page_id=page_id, wiki_claim="A wrong", source_ref="A")
    c2, _ = await store.report_conflict(
        repo_key=key, page_id=page_id, wiki_claim="B wrong", source_ref="B")

    # Each response edits a DISTINCT section, so the assertion is order-
    # independent: both markers can only coexist if the 2nd write built on the
    # 1st (re-read), not on the stale snapshot.
    fix_a = json.dumps({"verdict": "fix", "reason": "a", "mode": "edits",
                        "edits": [{"op": "replace_section_body",
                                   "heading_path": ["Section A"],
                                   "new_body": "AAA-FIXED"}]})
    fix_b = json.dumps({"verdict": "fix", "reason": "b", "mode": "edits",
                        "edits": [{"op": "replace_section_body",
                                   "heading_path": ["Section B"],
                                   "new_body": "BBB-FIXED"}]})
    responses = iter([fix_a, fix_b])

    async def fake_llm(provider, model, prompt, cwd=None, effort=None):
        return next(responses)

    monkeypatch.setattr(wiki_llm, "call_llm", fake_llm)

    job = await store.create_job(
        job_type=JobType.CONFLICT_RECONCILE, repo_key=SENTINEL_CONFLICT_REPO_KEY,
        trigger=TriggerType.SCHEDULED, priority=Priority.NORMAL,
        provider="claude-code-subscription", params={})
    await cr.handle_conflict_reconcile(job, store)

    final = wiki_storage.read_page(owner, repo, rt, lang, page_id, branch)
    assert "AAA-FIXED" in final and "BBB-FIXED" in final, final
    assert (await store.get_conflict(c1.id)).status.value == "resolved_fixed"
    assert (await store.get_conflict(c2.id)).status.value == "resolved_fixed"
