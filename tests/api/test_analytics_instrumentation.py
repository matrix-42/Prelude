"""Server-side instrumentation tests (docs/STATISTICS_SPEC.md §4, steps 8-10).

One analytics event per durable domain action on the delivery endpoints +
conflict intake, correlation-header consumption, no-actor-on-package-download,
and the cardinal rule: an analytics failure NEVER changes a business outcome.

Job-handler instrumentation is asserted here too (real-env e2e coverage
review finding): the generation lifecycle (started / completed / failed /
rate-limit-is-not-failed) and every stale-update per-page terminal
classification (updated / unchanged / rejected / failed) — the step-11
acceptance test only exercises the updated happy path.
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


# --- Job-handler instrumentation ---------------------------------------------

@pytest.fixture
def gen_job_env(db_path):
    """A JobStore + a factory for RUNNING GENERATE_WIKI jobs."""
    from api.job_store import JobStore
    from api.job_model import (JobType, JobStatus, Priority, TriggerType,
                               make_repo_key)

    store = JobStore(db_path=str(db_path))

    async def make_job():
        key = make_repo_key(KEY_TYPE, OWNER, REPO, LANG, BRANCH)
        job = await store.create_job(
            job_type=JobType.GENERATE_WIKI, repo_key=key,
            trigger=TriggerType.MANUAL, priority=Priority.NORMAL,
            provider="claude-code-subscription",
            params={"owner": OWNER, "repo": REPO, "repo_type": KEY_TYPE,
                    "language": LANG, "branch": BRANCH})
        await store.transition(job.job_id, JobStatus.RUNNING)
        return await store.get_job(job.job_id), store

    return make_job


async def test_generation_completed_event(client, app, gen_job_env,
                                           monkeypatch):
    from api.jobs import generate_wiki as gw

    async def ok(*, params, progress_cb):
        return None

    monkeypatch.setattr(gw, "_generate_single_repo", ok)
    job, store = await gen_job_env()
    await gw.handle_generate_wiki(job, store)

    started = await _events(client, "generation.started")
    assert len(started) == 1 and started[0]["job_id"] == job.job_id
    import json as _json
    assert _json.loads(started[0]["detail"])["trigger"] == "MANUAL"
    done = await _events(client, "generation.completed")
    assert len(done) == 1
    assert done[0]["outcome"] == "ok"
    assert done[0]["duration_ms"] is not None
    assert await _events(client, "generation.failed") == []


async def test_generation_failed_event_on_terminal_error(client, app,
                                                         gen_job_env,
                                                         monkeypatch):
    from api.jobs import generate_wiki as gw

    async def boom(*, params, progress_cb):
        raise RuntimeError("pipeline exploded")

    monkeypatch.setattr(gw, "_generate_single_repo", boom)
    job, store = await gen_job_env()
    with pytest.raises(RuntimeError):
        await gw.handle_generate_wiki(job, store)

    failed = await _events(client, "generation.failed")
    assert len(failed) == 1 and failed[0]["job_id"] == job.job_id
    import json as _json
    assert "pipeline exploded" in _json.loads(failed[0]["detail"])["error"]
    assert await _events(client, "generation.completed") == []


async def test_generation_rate_limit_is_a_pause_not_a_failure(client, app,
                                                              gen_job_env,
                                                              monkeypatch):
    from api.jobs import generate_wiki as gw
    from api.job_model import RateLimitError

    async def limited(*, params, progress_cb):
        raise RateLimitError(provider="claude-code-subscription",
                             message="quota")

    monkeypatch.setattr(gw, "_generate_single_repo", limited)
    job, store = await gen_job_env()
    with pytest.raises(RateLimitError):
        await gw.handle_generate_wiki(job, store)

    # started is a fact; failed must NOT be — the run will resume.
    assert len(await _events(client, "generation.started")) == 1
    assert await _events(client, "generation.failed") == []
    assert await _events(client, "generation.completed") == []


async def test_stale_update_terminal_page_classifications(client, app,
                                                          tmp_path, db_path,
                                                          tmp_wiki_root,
                                                          llm_stub):
    """One stale run producing ALL four per-page outcomes: updated,
    unchanged (LLM returned identical content), rejected (shrink guard),
    failed (page missing on disk) — each must land as its own analytics
    fact, and stale_update.completed must carry the exact tallies."""
    import json as _json
    import subprocess
    from api import wiki_storage
    from api.job_store import JobStore
    from api.job_model import (JobType, JobStatus, Priority, TriggerType,
                               make_repo_key)
    from api.jobs.stale_update import handle_stale_update

    OW, RP = "stale", "srepo"
    repo = tmp_path / "srepo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "core.py").write_text("VALUE = 1\n")
    subprocess.run(["git", "init", "-q", "-b", BRANCH, str(repo)], check=True)

    def git(*a):
        subprocess.run(["git", "-C", str(repo), *a], check=True,
                       capture_output=True)

    git("config", "user.name", "T")
    git("config", "user.email", "t@t")
    git("config", "commit.gpgsign", "false")
    git("add", "-A")
    git("commit", "-q", "-m", "init")
    base = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                          capture_output=True, text=True).stdout.strip()

    key = make_repo_key(KEY_TYPE, OW, RP, LANG, BRANCH)
    wiki_storage.ensure_storage_dir(OW, RP, KEY_TYPE, LANG, BRANCH)
    page_ids = ["p-upd", "p-same", "p-shrunk", "p-gone"]
    wiki_storage.save_manifest(
        OW, RP, KEY_TYPE, LANG,
        wiki_structure={"id": RP, "title": RP, "pages": [
            {"id": p, "filePaths": ["src/core.py"], "title": p}
            for p in page_ids]},
        repo_info={"owner": OW, "repo": RP, "type": KEY_TYPE},
        git={"commit": base, "branch": BRANCH}, branch=BRANCH)
    sd = wiki_storage.get_storage_dir(OW, RP, KEY_TYPE, LANG, BRANCH)
    body = "filler line to make the page comfortably long\n" * 20
    for p in ["p-upd", "p-same", "p-shrunk"]:      # p-gone: NOT on disk
        pp = Path(wiki_storage._resolve_multi_page_path(sd, p))
        pp.parent.mkdir(parents=True, exist_ok=True)
        pp.write_text(f"# {p}\n\n{body}", encoding="utf-8")
    wiki_storage.update_generation_yaml_safe(sd, {
        "init": {"owner": OW, "repo": RP, "repo_type": KEY_TYPE,
                 "language": LANG, "branch": BRANCH, "subfolder": "",
                 "repo_path": str(repo)},
        "git": {"commit_sha": base, "branch": BRANCH}})

    (repo / "src" / "core.py").write_text("VALUE = 2\n")
    git("add", "-A")
    git("commit", "-q", "-m", "bump")

    same_md = f"# p-same\n\n{body}"
    llm_stub.set_responses([
        # explicit priorities: the selector sorts by (priority, page_id), so
        # this pins processing order to upd → same → shrunk → gone.
        _json.dumps({"to_update": [
            {"page_id": p, "priority": i, "reason": "r"}
            for i, p in enumerate(page_ids, start=1)],
            "summary": "all"}),
        # per-page calls, selection order, p-gone skipped (missing on disk):
        _json.dumps({"mode": "full_rewrite",
                     "content": f"# p-upd\n\nREWRITTEN\n\n{body}"}),
        _json.dumps({"mode": "full_rewrite", "content": same_md}),
        _json.dumps({"mode": "full_rewrite", "content": "# tiny\n"}),
        _json.dumps({"to_update": [], "summary": "none"}),
    ])

    store = JobStore(db_path=str(db_path))
    job = await store.create_job(
        job_type=JobType.STALE_UPDATE, repo_key=key,
        trigger=TriggerType.MANUAL, priority=Priority.NORMAL,
        provider="claude-code-subscription",
        params={"owner": OW, "repo": RP, "repo_type": KEY_TYPE,
                "language": LANG, "local_path": str(repo), "branch": BRANCH})
    await store.transition(job.job_id, JobStatus.RUNNING)
    await handle_stale_update(await store.get_job(job.job_id), store)

    async def one(event_type):
        ev = await _events(client, event_type)
        assert len(ev) == 1, f"{event_type}: {ev}"
        return ev[0]

    assert (await one("stale_update.page_updated"))["page_id"] == "p-upd"
    assert (await one("stale_update.page_unchanged"))["page_id"] == "p-same"
    assert (await one("stale_update.page_rejected"))["page_id"] == "p-shrunk"
    failed = await one("stale_update.page_failed")
    assert failed["page_id"] == "p-gone"
    assert _json.loads(failed["detail"])["error"] == "page_missing"

    done = await one("stale_update.completed")
    assert done["outcome"] == "updated"
    assert _json.loads(done["detail"]) == {
        "updated": 1, "unchanged": 1, "rejected": 1, "failed": 1}

    # The classifications must match what's actually on disk.
    assert "REWRITTEN" in wiki_storage.read_page(
        OW, RP, KEY_TYPE, LANG, "p-upd", BRANCH)
    assert wiki_storage.read_page(
        OW, RP, KEY_TYPE, LANG, "p-shrunk", BRANCH) == f"# p-shrunk\n\n{body}"
