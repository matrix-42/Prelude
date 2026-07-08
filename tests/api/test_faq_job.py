"""S5 tests — FAQ_MAINTENANCE job wiring, endpoints, and a full-pipeline smoke
with the LLM seams faked.

Contract: docs/FAQ_DESIGN.md §3.1-§3.2 (registration, sentinel, toggle,
run-now), §6 (the pipeline end to end), §10 (endpoints). The handler smoke
drives REAL stores (analytics intake API + faq.db + a throwaway git repo) and
fakes only the two LLM seams.
"""
import json
import os
import sqlite3
import subprocess
import uuid
from datetime import datetime, timezone

import pytest

pytestmark = pytest.mark.integration

NOW = datetime.now(timezone.utc)


# ---------------------------------------------------------------------------
# Wiring: enum, lock set, relevant params, scheduler skip, registration
# ---------------------------------------------------------------------------

def test_job_type_and_lock_membership():
    from api.job_model import JobType, _RELEVANT_BY_TYPE
    from api.jobs import LLM_JOB_TYPES
    assert JobType.FAQ_MAINTENANCE.value == "FAQ_MAINTENANCE"
    assert JobType.FAQ_MAINTENANCE in LLM_JOB_TYPES        # provider lock
    assert _RELEVANT_BY_TYPE[JobType.FAQ_MAINTENANCE] == frozenset()


def test_handler_registers():
    # Reload to replay the module's registration side effect: other suites
    # snapshot/restore JOB_HANDLERS, so a cached import may have been wiped.
    import importlib
    import api.jobs.faq_maintenance as m
    importlib.reload(m)
    from api.jobs import JOB_HANDLERS
    from api.job_model import JobType
    assert JOB_HANDLERS[JobType.FAQ_MAINTENANCE] is m.handle_faq_maintenance


def test_scheduler_enrichment_skip_covers_faq():
    import inspect
    from api import job_scheduler
    src = inspect.getsource(job_scheduler)
    assert "FAQ_MAINTENANCE" in src                        # repo-less skip


# ---------------------------------------------------------------------------
# Endpoints (in-process app)
# ---------------------------------------------------------------------------

async def test_settings_faq_toggle_roundtrip(client):
    r = await client.get("/api/settings/faq")
    assert r.status_code == 200
    r = await client.put("/api/settings/faq", json={"enabled": True})
    assert r.status_code == 200 and r.json()["enabled"] is True
    sid = r.json()["schedule_id"]
    r = await client.put("/api/settings/faq", json={"enabled": False})
    assert r.json() == {"enabled": False, "schedule_id": sid}
    r = await client.get("/api/settings/faq")
    assert r.json()["enabled"] is False                    # toggle persisted


async def test_run_now_creates_sentinel_job_idempotently(client):
    r = await client.post("/api/settings/faq/run-now")
    assert r.status_code == 200
    j1 = r.json()
    assert j1["job_id"] and not j1["attached_existing"]
    r = await client.post("/api/settings/faq/run-now")   # collapses (§3.1)
    j2 = r.json()
    assert j2["job_id"] == j1["job_id"] and j2["attached_existing"]


async def test_faq_read_endpoints_empty_store(client, tmp_path, monkeypatch):
    monkeypatch.setenv("PRELUDE_FAQ_DB_PATH", str(tmp_path / "nope.db"))
    rk = "github__o__r__b-0011223344556677__en"
    r = await client.get(f"/api/faq/{rk}")
    assert r.status_code == 200 and r.json()["clusters"] == []
    r = await client.get(f"/api/faq/{rk}/rankings")
    assert r.status_code == 200 and r.json()["windows"] == {}
    r = await client.post(f"/api/faq/{rk}/pin",
                          json={"cluster_id": "x", "pinned": True})
    assert r.status_code == 404                            # absent store


async def test_faq_pin_endpoint(client, tmp_path, monkeypatch):
    from api.faq_store import FAQStore
    from api.job_model import now_aware
    db = str(tmp_path / "faq.db")
    monkeypatch.setenv("PRELUDE_FAQ_DB_PATH", db)
    rk = "github__o__r__b-0011223344556677__en"
    fstore = FAQStore(db_path=db)
    cid = await fstore.create_cluster(rk, "pin me?", question="pin me?",
                                      event_id=None, run_id="r",
                                      now_iso=now_aware().isoformat())
    r = await client.post(f"/api/faq/{rk}/pin",
                          json={"cluster_id": cid, "pinned": True})
    assert r.status_code == 200
    r = await client.get(f"/api/faq/{rk}")
    assert r.json()["clusters"][0]["pinned"] is True
    # Wrong repo key → 404 (repo isolation).
    r = await client.post("/api/faq/github__x__y__b-9999999999999999__en/pin",
                          json={"cluster_id": cid, "pinned": False})
    assert r.status_code == 404


# ---------------------------------------------------------------------------
# Full-pipeline smoke (real stores, fake LLM seams)
# ---------------------------------------------------------------------------

@pytest.fixture
def wiki_env(tmp_path, monkeypatch):
    """Real analytics + faq stores, a throwaway git clone, and a wiki dir the
    handler can resolve through _wiki_context (generation.yaml carries
    init.repo_path + branch)."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PRELUDE_FAQ_DB_PATH", str(tmp_path / "faq.db"))
    monkeypatch.setenv("PRELUDE_ANALYTICS_MAX_CLOCK_SKEW_DAYS", "365")
    from api.job_model import make_repo_key
    from api import wiki_storage
    rk = make_repo_key("github", "acme", "shop", "en", "main")
    clone = tmp_path / "clone"
    clone.mkdir()

    def git(*a):
        subprocess.run(["git", "-C", str(clone), *a], check=True,
                       capture_output=True)
    git("init", "-q"); git("config", "user.email", "t@t")
    git("config", "user.name", "t")
    (clone / "src").mkdir()
    (clone / "src" / "TaxService.java").write_text(
        "\n".join(f"line {i}" for i in range(1, 11)) + "\n")
    git("add", "."); git("commit", "-qm", "init")
    sd = wiki_storage.get_storage_dir_by_key(rk)
    os.makedirs(sd, exist_ok=True)
    with open(os.path.join(sd, "generation.yaml"), "w") as f:
        f.write(f"init:\n  repo: shop\n  owner: acme\n  repo_type: github\n"
                f"  language: en\n  branch: main\n  repo_path: {clone}\n")
    return {"rk": rk, "sd": sd, "clone": str(clone)}


class _FakeJobStore:
    def __init__(self):
        self.resume = {}
        self.resolved = []
        self.progress = []          # JobProgress snapshots, in order

    async def update_resume_context(self, job_id, ctx):
        self.resume = ctx

    async def update_progress(self, job_id, progress):
        self.progress.append(progress)

    async def get_conflict(self, cid):
        # Pending stub unless already resolved (HR #8 idempotency check).
        import types
        for done, status in self.resolved:
            if done == cid:
                return types.SimpleNamespace(status=status)
        return types.SimpleNamespace(status="pending")

    async def resolve_conflict(self, cid, **kw):
        self.resolved.append((cid, kw.get("status")))


def _job():
    from api.job_model import (JobStatus, JobType, PreludeJob, Priority,
                               TriggerType)
    return PreludeJob(
        job_id=f"faqjob-{uuid.uuid4().hex[:6]}",
        job_type=JobType.FAQ_MAINTENANCE,
        repo_key="__global__", params_hash="x",
        trigger=TriggerType.MANUAL, priority=Priority.NORMAL,
        status=JobStatus.RUNNING, provider="claude-code-subscription")


async def _ask(question, rk, session="s1"):
    from api import analytics
    astore = analytics._store()
    await astore.record_start({
        "event_id": str(uuid.uuid4()),
        "interaction_id": f"itx-{uuid.uuid4().hex[:8]}",
        "occurred_at": NOW.isoformat(),
        "identity": {"repo_key": rk, "repo_name": "shop",
                     "repo_owner": "acme", "branch": "main", "subfolder": "",
                     "session_id": session,
                     "session_provenance": "best_effort_local"},
        "question": question,
        "question_kind": "initial",
    })


async def test_full_pipeline_question_to_published_page(wiki_env, monkeypatch):
    """The §6 pipeline end to end: asked question → cluster (fake merge) →
    top-up admission → page generation (fake LLM, REAL citation gate against
    the throwaway repo) → staged publication → artifacts + revision."""
    import api.jobs.faq_maintenance as fm
    rk = wiki_env["rk"]
    for s in ("s1", "s2", "s3"):
        await _ask("How is tax computed?", rk, session=s)

    async def fake_merge_llm(provider, model, prompt, cwd=None, effort=None,
                             allowed_tools=None):
        assert allowed_tools == []                     # §7.1 no-tools
        qid = json.loads(prompt.split("## New questions")[1]
                         .split("## Actions")[0])[0]["question_id"]
        return json.dumps({"decisions": [{
            "action": "create_new_cluster", "question_id": qid,
            "canonical_question": "How is tax computed?"}]})

    async def fake_page_llm(*, provider, model, canonical, variants,
                            repo_path, head_sha):
        assert "tax" in canonical.lower()
        return ("# How is tax computed?\n\nThe rate table lives at "
                "src/TaxService.java:3 and is applied at "
                "src/TaxService.java:7. Short and source-cited by design.")

    import api.faq_merge as fmerge
    monkeypatch.setattr(fmerge, "call_llm", fake_merge_llm)
    monkeypatch.setattr(fm, "generate_faq_answer", fake_page_llm)

    store = _FakeJobStore()
    await fm.handle_faq_maintenance(_job(), store)

    # The run result must land on the job record (UI Progress showed "—").
    assert store.progress, "handler must write JobProgress"
    final = store.progress[-1]
    assert final.current_step.startswith("done — ")
    assert "1 pages" in final.current_step
    assert json.loads(final.summary)["promoted"] == 1

    from api.faq_store import FAQStore
    fstore = FAQStore()
    rows = await fstore.list_clusters(rk)
    assert len(rows) == 1 and rows[0]["status"] == "served"
    assert json.loads(rows[0]["cited_files"]) == ["src/TaxService.java"]
    pd = os.path.join(wiki_env["sd"], "modules", "prelude-faq", "pages")
    assert os.path.isfile(os.path.join(pd, "how-is-tax-computed.md"))
    assert os.path.isfile(os.path.join(pd, "index.md"))
    assert os.path.isfile(os.path.join(pd, "rankings.md"))
    import yaml
    gen = yaml.safe_load(open(os.path.join(wiki_env["sd"], "generation.yaml")))
    assert gen["faq"]["revision"]
    # Idle second run: no new questions → zero LLM calls (seams explode-free
    # because merge skips w/o pending rows and selection is empty).
    async def explode(*a, **kw):
        raise AssertionError("idle run must not call any LLM")
    monkeypatch.setattr(fmerge, "call_llm", explode)
    monkeypatch.setattr(fm, "generate_faq_answer", explode)
    await fm.handle_faq_maintenance(_job(), store)
    assert (await fstore.list_clusters(rk))[0]["status"] == "served"


async def test_pipeline_unanswerable_stays_latent(wiki_env, monkeypatch):
    import api.jobs.faq_maintenance as fm
    import api.faq_merge as fmerge
    rk = wiki_env["rk"]
    await _ask("What is the meaning of life?", rk, session="s1")

    async def fake_merge_llm(provider, model, prompt, cwd=None, effort=None,
                             allowed_tools=None):
        qid = json.loads(prompt.split("## New questions")[1]
                         .split("## Actions")[0])[0]["question_id"]
        return json.dumps({"decisions": [{
            "action": "create_new_cluster", "question_id": qid,
            "canonical_question": "What is the meaning of life?"}]})

    async def fake_page_llm(**kw):
        return "UNANSWERABLE"

    monkeypatch.setattr(fmerge, "call_llm", fake_merge_llm)
    monkeypatch.setattr(fm, "generate_faq_answer", fake_page_llm)
    store = _FakeJobStore()
    await fm.handle_faq_maintenance(_job(), store)
    from api.faq_store import FAQStore
    rows = await FAQStore().list_clusters(rk)
    assert rows[0]["status"] == "latent"                   # gate is the gate
    assert rows[0]["failed_regens"] == 1
    assert rows[0]["last_gen_attempt_at"]                  # top-up cooldown


async def test_pipeline_conflict_regen_resolves(wiki_env, monkeypatch):
    """§11: a handed-off conflict is resolved ONLY after a successful publish."""
    import api.jobs.faq_maintenance as fm
    from api.faq_store import FAQStore
    from api.faq_publish import faq_pages_dir
    from api.job_model import now_aware
    rk = wiki_env["rk"]
    fstore = FAQStore()
    cid = await fstore.create_cluster(rk, "How is tax computed?",
                                      question="How is tax computed?",
                                      event_id=None, run_id="seed",
                                      now_iso=now_aware().isoformat())
    # Manually mark served w/ an existing page + hand off a conflict.
    conn = sqlite3.connect(fstore._db_path)
    conn.execute("UPDATE clusters SET status='served' WHERE id=?", (cid,))
    conn.commit(); conn.close()
    pd = faq_pages_dir(wiki_env["sd"]); os.makedirs(pd, exist_ok=True)
    with open(os.path.join(pd, "how-is-tax-computed.md"), "w") as f:
        f.write("old page body src/TaxService.java:2 " + "x" * 60)
    await fstore.add_regen_reason(cid, "conflict", conflict_id=42)

    async def fake_page_llm(**kw):
        return ("# How is tax computed?\n\nCorrected: see "
                "src/TaxService.java:4. Padding for the floor guard xxxx.")
    monkeypatch.setattr(fm, "generate_faq_answer", fake_page_llm)
    store = _FakeJobStore()
    await fm.handle_faq_maintenance(_job(), store)
    from api.conflict_model import ConflictStatus
    assert (42, ConflictStatus.RESOLVED_FIXED) in store.resolved
    row = await fstore.get_cluster(cid)
    assert json.loads(row["pending_conflict_ids"]) == []
    assert json.loads(row["regen_reasons"]) == []


async def test_pipeline_false_report_never_demotes(wiki_env, monkeypatch):
    """r3 #2: repeated failed regens + STILL-VALID existing citations → page
    kept, conflict dismissed as unsubstantiated."""
    import api.jobs.faq_maintenance as fm
    from api.faq_store import FaqConfig, FAQStore
    from api.faq_publish import faq_pages_dir
    from api.job_model import now_aware
    rk = wiki_env["rk"]
    fstore = FAQStore()
    cid = await fstore.create_cluster(rk, "How is tax computed?",
                                      question="How is tax computed?",
                                      event_id=None, run_id="seed",
                                      now_iso=now_aware().isoformat())
    conn = sqlite3.connect(fstore._db_path)
    conn.execute("UPDATE clusters SET status='served', failed_regens=1"
                 " WHERE id=?", (cid,))   # one strike already
    conn.commit(); conn.close()
    pd = faq_pages_dir(wiki_env["sd"]); os.makedirs(pd, exist_ok=True)
    with open(os.path.join(pd, "how-is-tax-computed.md"), "w") as f:
        f.write("# Q\n\nValid answer citing src/TaxService.java:2. "
                + "padding " * 10)
    await fstore.add_regen_reason(cid, "conflict", conflict_id=77)

    async def fake_page_llm(**kw):
        return "UNANSWERABLE"                          # regen keeps failing
    monkeypatch.setattr(fm, "generate_faq_answer", fake_page_llm)
    store = _FakeJobStore()
    await fm.handle_faq_maintenance(_job(), store)
    from api.conflict_model import ConflictStatus
    assert (77, ConflictStatus.DISMISSED_FALSE_ALARM) in store.resolved
    row = await fstore.get_cluster(cid)
    assert row["status"] == "served"                   # page survived
    assert os.path.isfile(os.path.join(pd, "how-is-tax-computed.md"))


# ---------------------------------------------------------------------------
# HR sweep E1 — per-repo YAML config validation (S5R #8)
# ---------------------------------------------------------------------------

def test_faq_config_typed_all_or_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    from api.faq_config import faq_config_path, load_faq_config
    path = faq_config_path("github", "acme", "shop")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    # Valid overrides apply.
    with open(path, "w") as f:
        f.write("faq:\n  served_limit: 50\n  ignored_patterns: ['hello']\n")
    cfg = load_faq_config("github", "acme", "shop")
    assert cfg.served_limit == 50 and cfg.ignored_patterns == ["hello"]
    # A type-confused value (YAML string "false" is truthy!) rejects the WHOLE
    # file — no partial application (S5R #8).
    with open(path, "w") as f:
        f.write("faq:\n  served_limit: 50\n  enabled: 'false'\n")
    cfg = load_faq_config("github", "acme", "shop")
    assert cfg.enabled is True and cfg.served_limit == 100   # pure defaults
    # Unknown keys are ignored without rejecting valid ones.
    with open(path, "w") as f:
        f.write("faq:\n  not_a_key: 1\n  grace_days: 7\n")
    cfg = load_faq_config("github", "acme", "shop")
    assert cfg.grace_days == 7
    # Broken YAML → defaults.
    with open(path, "w") as f:
        f.write("faq: [unclosed\n")
    assert load_faq_config("github", "acme", "shop").served_limit == 100
