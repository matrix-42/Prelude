"""Six-point P3: commit→FAQ auto-update TRIGGER chain, zero page LLM.

A real git commit changes a source file cited by a served FAQ page. The
full STALE_UPDATE handler (selector stubbed to no wiki work) must flag the
citing cluster 'stale', and the NEXT FAQ_MAINTENANCE selection must pick it
(codex requirement: assert selection, not just method invocation)."""
import json as _json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.integration

OW, RP, KEY_TYPE, LANG, BRANCH = "stale", "faqtrig", "github", "en", "main"


async def test_commit_triggers_faq_stale_flag_and_selection(
        tmp_path, db_path, llm_stub):
    from api import wiki_storage
    from api.faq_store import FAQStore, FaqConfig
    from api.job_model import (JobType, JobStatus, Priority, TriggerType,
                               make_repo_key, now_aware)
    from api.job_store import JobStore
    from api.jobs.faq_maintenance import _select_pages
    from api.jobs.stale_update import handle_stale_update

    repo = tmp_path / "faqtrig"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "core.py").write_text("VALUE = 1\n")
    (repo / "src" / "other.py").write_text("OTHER = 1\n")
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
    wiki_storage.save_manifest(
        OW, RP, KEY_TYPE, LANG,
        wiki_structure={"id": RP, "title": RP, "pages": [
            {"id": "p1", "filePaths": ["src/core.py"], "title": "p1"}]},
        repo_info={"owner": OW, "repo": RP, "type": KEY_TYPE},
        git={"commit": base, "branch": BRANCH}, branch=BRANCH)
    sd = wiki_storage.get_storage_dir(OW, RP, KEY_TYPE, LANG, BRANCH)
    pp = Path(wiki_storage._resolve_multi_page_path(sd, "p1"))
    pp.parent.mkdir(parents=True, exist_ok=True)
    pp.write_text("# p1\n\n" + "long enough body line\n" * 30)
    wiki_storage.update_generation_yaml_safe(sd, {
        "init": {"owner": OW, "repo": RP, "repo_type": KEY_TYPE,
                 "language": LANG, "branch": BRANCH, "subfolder": "",
                 "repo_path": str(repo)},
        "git": {"commit_sha": base, "branch": BRANCH}})

    # Served FAQ clusters: one cites the file about to change, one does not.
    fstore = FAQStore()
    now_iso = now_aware().isoformat()
    hit = await fstore.create_cluster(
        key, "How does core compute VALUE?",
        question="How does core compute VALUE?", event_id=None,
        run_id="seed", now_iso=now_iso)
    miss = await fstore.create_cluster(
        key, "What does other do?", question="What does other do?",
        event_id=None, run_id="seed", now_iso=now_iso)
    import sqlite3
    conn = sqlite3.connect(fstore._db_path)
    conn.execute("UPDATE clusters SET status='served', freshness=9,"
                 " cited_files=? WHERE id=?",
                 (_json.dumps(["src/core.py"]), hit))
    conn.execute("UPDATE clusters SET status='served', freshness=9,"
                 " cited_files=? WHERE id=?",
                 (_json.dumps(["src/other.py"]), miss))
    conn.commit(); conn.close()

    # The commit that touches ONLY core.py.
    (repo / "src" / "core.py").write_text("VALUE = 2\n")
    git("add", "-A")
    git("commit", "-q", "-m", "bump core")

    # Selector: nothing to update on the WIKI side — zero page generation.
    llm_stub.set_responses([_json.dumps({"to_update": [], "summary": "n"})])

    store = JobStore(db_path=str(db_path))
    job = await store.create_job(
        job_type=JobType.STALE_UPDATE, repo_key=key,
        trigger=TriggerType.MANUAL, priority=Priority.NORMAL,
        provider="claude-code-subscription",
        params={"owner": OW, "repo": RP, "repo_type": KEY_TYPE,
                "language": LANG, "local_path": str(repo),
                "branch": BRANCH})
    await store.transition(job.job_id, JobStatus.RUNNING)
    await handle_stale_update(await store.get_job(job.job_id), store)

    # 1) the citing cluster is flagged, the other is NOT.
    row_hit = await fstore.get_cluster(hit)
    row_miss = await fstore.get_cluster(miss)
    assert "stale" in _json.loads(row_hit["regen_reasons"])
    assert _json.loads(row_miss["regen_reasons"]) == []

    # 2) the NEXT FAQ maintenance selection picks it (kind='stale').
    sel = await _select_pages(
        fstore, key, SimpleNamespace(admissions=[]),
        {"missing_served": []}, FaqConfig())
    kinds = {s["cluster_id"]: s["kind"] for s in sel}
    assert kinds.get(hit) == "stale"
    assert miss not in kinds
