"""Server-side instrumentation tests (docs/STATISTICS_SPEC.md §4, steps 8-10).

One analytics event per durable domain action on the delivery endpoints +
conflict intake, correlation-header consumption, no-actor-on-package-download,
and the cardinal rule: an analytics failure NEVER changes a business outcome.
(Job-handler events — generation/stale-update/reconcile — are asserted
end-to-end in the step-11 acceptance test.)
"""
from __future__ import annotations

import uuid
from pathlib import Path

import pytest

pytestmark = pytest.mark.api

KEY_TYPE, OWNER, REPO, LANG, BRANCH = "github", "insta", "irepo", "en", "main"


@pytest.fixture
def wiki(tmp_wiki_root):
    """Seed a tiny single-module wiki on disk and return its 5-part key."""
    from api import wiki_storage
    from api.job_model import make_repo_key
    key = make_repo_key(KEY_TYPE, OWNER, REPO, LANG, BRANCH)
    wiki_storage.ensure_storage_dir(OWNER, REPO, KEY_TYPE, LANG, BRANCH)
    wiki_storage.save_manifest(
        OWNER, REPO, KEY_TYPE, LANG,
        wiki_structure={"id": REPO, "title": REPO,
                        "pages": [{"id": "__repo__overview",
                                   "filePaths": ["a.py"],
                                   "title": "Overview"}]},
        repo_info={"owner": OWNER, "repo": REPO, "type": KEY_TYPE},
        git={"commit": "deadbeef", "branch": BRANCH}, branch=BRANCH)
    sd = wiki_storage.get_storage_dir(OWNER, REPO, KEY_TYPE, LANG, BRANCH)
    pp = Path(wiki_storage._resolve_multi_page_path(sd, "__repo__overview"))
    pp.parent.mkdir(parents=True, exist_ok=True)
    pp.write_text("# Overview\n\nAuth flows here.\n", encoding="utf-8")
    wiki_storage.update_generation_yaml_safe(sd, {
        "init": {"owner": OWNER, "repo": REPO, "repo_type": KEY_TYPE,
                 "language": LANG, "branch": BRANCH, "subfolder": ""},
        "git": {"commit_sha": "deadbeef", "branch": BRANCH}})
    return key


async def _events(client, event_type):
    r = await client.get(f"/api/stats/events?event_type={event_type}")
    return r.json()["events"]


async def test_delivery_endpoints_emit_one_event_each(client, app, wiki):
    iid = f"itx-{uuid.uuid4()}"
    hdrs = {"X-Prelude-Interaction-ID": iid,
            "X-Prelude-Installation-ID": "inst-9"}

    assert (await client.get(f"/api/wiki/lookup/list/{wiki}",
                             headers=hdrs)).status_code == 200
    ev = await _events(client, "wiki.manifest_delivered")
    assert len(ev) == 1 and ev[0]["count_value"] == 1
    assert ev[0]["interaction_id"] == iid          # correlation consumed
    assert ev[0]["installation_id"] == "inst-9"
    assert ev[0]["observed_by"] == "server_observed"

    assert (await client.get(
        f"/api/wiki/lookup/page/{wiki}/__repo__overview",
        headers=hdrs)).status_code == 200
    ev = await _events(client, "wiki.page_delivered")
    assert len(ev) == 1 and ev[0]["page_id"] == "__repo__overview"
    assert ev[0]["bytes_value"] > 0

    assert (await client.get(
        f"/api/wiki/lookup/search/{wiki}?q=auth",
        headers=hdrs)).status_code == 200
    ev = await _events(client, "wiki.search_served")
    assert len(ev) == 1
    import json as _json
    assert _json.loads(ev[0]["detail"])["query"] == "auth"

    # 404 page delivery is also a fact (outcome=not_found).
    await client.get(f"/api/wiki/lookup/page/{wiki}/nope", headers=hdrs)
    ev = await _events(client, "wiki.page_delivered")
    assert {e["outcome"] for e in ev} == {"ok", "not_found"}


async def test_resolve_emits_outcomes(client, app, wiki):
    r = await client.get(f"/api/wiki/lookup/resolve?repo={REPO}&branch={BRANCH}")
    assert r.status_code == 200
    r = await client.get(f"/api/wiki/lookup/resolve?repo=ghost&branch={BRANCH}")
    assert r.status_code == 404
    ev = await _events(client, "wiki.resolve")
    assert {e["outcome"] for e in ev} == {"ok", "not_found"}


async def test_package_download_no_actor_attribution(client, app, wiki):
    r = await client.get(
        f"/api/wiki/skill-package/{wiki}?server_url=http://x")
    assert r.status_code == 200
    ev = await _events(client, "skill.package_downloaded")
    assert len(ev) == 1
    assert ev[0]["bytes_value"] > 0
    assert ev[0]["actor_id"] is None               # never claim an actor
    assert ev[0]["installation_id"] is None


async def test_conflict_intake_emits_authoritative_report(client, app, wiki,
                                                          monkeypatch):
    iid = f"itx-{uuid.uuid4()}"
    r = await client.post("/api/wiki/conflicts", json={
        "key": wiki, "page_id": "__repo__overview",
        "wiki_claim": "wrong claim"},
        headers={"X-Prelude-Interaction-ID": iid})
    assert r.status_code == 200, r.text
    ev = await _events(client, "conflict.reported")
    server_ev = [e for e in ev if e["observed_by"] == "server_observed"]
    assert len(server_ev) == 1
    assert server_ev[0]["conflict_id"] == r.json()["id"]
    assert server_ev[0]["interaction_id"] == iid
    import json as _json
    assert _json.loads(server_ev[0]["detail"])["was_new"] is True


async def test_analytics_failure_never_changes_business_outcome(client, app,
                                                                wiki,
                                                                monkeypatch):
    """The cardinal rule: break the recorder → endpoints behave identically."""
    from api import analytics as an

    async def boom(env):
        raise RuntimeError("analytics down")

    monkeypatch.setattr(an, "_store",
                        lambda: type("S", (), {"append_server_event":
                                               staticmethod(boom)})())
    r = await client.get(f"/api/wiki/lookup/list/{wiki}")
    assert r.status_code == 200                    # delivery unaffected
    r = await client.get(f"/api/wiki/lookup/page/{wiki}/__repo__overview")
    assert r.status_code == 200
    r = await client.post("/api/wiki/conflicts", json={
        "key": wiki, "page_id": "__repo__overview", "wiki_claim": "x"})
    assert r.status_code == 200                    # intake unaffected
