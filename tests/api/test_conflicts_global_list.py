"""Global conflict list + gate (Phase B, §4.4)."""
from __future__ import annotations

import pytest

from api.job_model import make_repo_key
from api.job_store import JobStore

pytestmark = pytest.mark.api


@pytest.fixture
def store(db_path):
    return JobStore(db_path=str(db_path))


async def _seed(store, repo, page):
    await store.report_conflict(
        repo_key=make_repo_key("github", "o", repo, "en", "main"),
        page_id=page, wiki_claim="wiki says A", source_truth="source says B",
        source_ref=None, note=None, page_hash="abc1234567890def")


async def test_global_list_spans_repos(client, app, store):
    app.state.store = store
    await _seed(store, "r1", "intro")
    await _seed(store, "r2", "arch")
    r = await client.get("/api/wiki/conflicts")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["count"] == 2
    assert {c["page_id"] for c in body["conflicts"]} == {"intro", "arch"}


async def test_global_list_gated_when_token_set(client, app, store, monkeypatch):
    app.state.store = store
    monkeypatch.setenv("PRELUDE_DIAG_TOKEN", "tok")
    r = await client.get("/api/wiki/conflicts")
    assert r.status_code == 403
    r2 = await client.get("/api/wiki/conflicts",
                          headers={"X-Prelude-Diag-Token": "tok"})
    assert r2.status_code == 200


async def test_summary_gated(client, app, store, monkeypatch):
    app.state.store = store
    monkeypatch.setenv("PRELUDE_DIAG_TOKEN", "tok")
    r = await client.get("/api/wiki/conflicts/summary")
    assert r.status_code == 403
