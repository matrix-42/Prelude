"""THE step-11 acceptance gate (docs/STATISTICS_SPEC.md §8.5): the complete
Skill + Prelude story, end to end, with NOTHING faked at the boundary:

- a REAL git repository with a configured git identity,
- a REAL FastAPI backend served by uvicorn on an ephemeral port,
- the REAL packaged skill script (prelude.sh) talking to it over REAL HTTP,
- the REAL stale-update job handler (only the LLM is stubbed, as everywhere).

Story: question → interaction → sync(refreshed) → sync(no_change) → pages
used + source checked → conflict reported → finish(conflict_found, capped
answer) → the ordered event chain and every headline metric reconstruct
correctly; then a second commit → stale update → commits observed AND
incorporated, page updated — the operational story on the same timeline.
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path

import httpx
import pytest

pytestmark = pytest.mark.integration

TYPE, OWNER, REPO, LANG, BRANCH = "local", "e2e", "erepo", "en", "main"
SCRIPT_SRC = (Path(__file__).resolve().parents[2]
              / "api" / "skill_template" / "scripts" / "prelude.sh")


def _real_socket_class():
    guard = socket.socket
    if isinstance(guard, type):
        return guard
    for cell in guard.__closure__ or ():
        v = cell.cell_contents
        if isinstance(v, type) and issubclass(v, socket.SocketType):
            return v
    raise RuntimeError("could not recover the real socket class")


@pytest.fixture
def real_server(monkeypatch, app):
    """The actual FastAPI app on a real HTTP port (prelude.sh needs curl)."""
    import uvicorn
    monkeypatch.setattr(socket, "socket", _real_socket_class())
    config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error")
    server = uvicorn.Server(config)
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    assert server.started, "uvicorn failed to start"
    port = server.servers[0].sockets[0].getsockname()[1]
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    t.join(timeout=5)
    assert not t.is_alive(), "uvicorn thread failed to stop"


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True, check=True)


@pytest.fixture
def env(tmp_path, real_server):
    """Git repo + on-disk wiki + installed skill, all wired to the server."""
    from api import wiki_storage
    from api.job_model import make_repo_key

    repo = tmp_path / "erepo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "auth.py").write_text(
        "# auth entrypoint\nSERVICE_PORT = 8080\n")
    _git_init = subprocess.run(["git", "init", "-q", "-b", BRANCH, str(repo)],
                               check=True)
    _git(repo, "config", "user.name", "Jane Dev")
    _git(repo, "config", "user.email", "jane@corp.com")
    _git(repo, "config", "commit.gpgsign", "false")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")
    base_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()

    key = make_repo_key(TYPE, OWNER, REPO, LANG, BRANCH)
    wiki_storage.ensure_storage_dir(OWNER, REPO, TYPE, LANG, BRANCH)
    wiki_storage.save_manifest(
        OWNER, REPO, TYPE, LANG,
        wiki_structure={"id": REPO, "title": REPO, "pages": [
            {"id": "index", "filePaths": [], "title": "Index"},
            {"id": "auth", "filePaths": ["src/auth.py"], "title": "Auth"},
        ]},
        repo_info={"owner": OWNER, "repo": REPO, "type": TYPE},
        git={"commit": base_sha, "branch": BRANCH}, branch=BRANCH)
    sd = wiki_storage.get_storage_dir(OWNER, REPO, TYPE, LANG, BRANCH)
    pages = Path(sd) / "pages"
    pages.mkdir(parents=True, exist_ok=True)
    (pages / "index.md").write_text("# Index\n\n- auth\n")
    (pages / "auth.md").write_text(
        "# Auth\n\nThe service listens on port 9090.\n")   # WRONG on purpose
    wiki_storage.update_generation_yaml_safe(sd, {
        "init": {"owner": OWNER, "repo": REPO, "repo_type": TYPE,
                 "language": LANG, "branch": BRANCH, "subfolder": "",
                 "repo_path": str(repo)},
        "git": {"commit_sha": base_sha, "branch": BRANCH}})

    skill = repo / ".claude" / "skills" / "prelude"
    (skill / "scripts").mkdir(parents=True)
    shutil.copy(SCRIPT_SRC, skill / "scripts" / "prelude.sh")
    (skill / "config.env").write_text(
        f"PRELUDE_SOURCE={real_server}\n"
        f"PRELUDE_DEFAULT_KEY={key}\n"
        f"PRELUDE_REPO={REPO}\nPRELUDE_OWNER={OWNER}\n"
        f"PRELUDE_REPO_TYPE={TYPE}\nPRELUDE_BRANCH={BRANCH}\n"
        "PRELUDE_SUBFOLDER=\nPRELUDE_LANGUAGE=en\n"
        "export PRELUDE_SOURCE PRELUDE_DEFAULT_KEY PRELUDE_REPO PRELUDE_OWNER "
        "PRELUDE_REPO_TYPE PRELUDE_BRANCH PRELUDE_SUBFOLDER PRELUDE_LANGUAGE\n")
    return {"repo": repo, "skill": skill, "key": key, "base_sha": base_sha,
            "home": tmp_path / "home", "server": real_server}


def _sh(env, *args):
    return subprocess.run(
        ["bash", str(env["skill"] / "scripts" / "prelude.sh"), *args],
        capture_output=True, text=True, timeout=60,
        env={**os.environ, "HOME": str(env["home"])})


@pytest.fixture
def store(db_path):
    from api.job_store import JobStore
    return JobStore(db_path=str(db_path))


@pytest.mark.slow  # ~10.7s: full skill+analytics story over a real subprocess boundary
async def test_full_skill_and_prelude_story(env, store, llm_stub, monkeypatch):
    from api import wiki_storage
    from api.job_model import JobType, JobStatus, Priority, TriggerType
    from api.jobs.stale_update import handle_stale_update

    async with httpx.AsyncClient(base_url=env["server"], timeout=10) as api:
        # ---- 1. start: real question, real identity -----------------------
        r = _sh(env, "start", "--question", "How does auth work?")
        assert r.returncode == 0, r.stderr
        iid = r.stdout.strip()
        assert len(iid) == 36

        # ---- 2. sync twice: refreshed then no_change ----------------------
        assert _sh(env, "sync", "--interaction-id", iid).returncode == 0
        # Per-key layout (skill 2.3): each wiki lives under pages/<key>/.
        assert (env["skill"] / "pages" / env["key"] / "index.md").exists()
        assert (env["skill"] / "pages" / env["key"] / "auth.md").exists()
        assert _sh(env, "sync", "--interaction-id", iid).returncode == 0

        # ---- 3. report actual use + source verification -------------------
        assert _sh(env, "use", "--interaction-id", iid,
                   "--page", "auth",
                   "--source", "src/auth.py",
                   "--agreement", "conflict").returncode == 0
        assert _sh(env, "search", "--interaction-id", iid,
                   "--query", "service port", "--result-count", "0"
                   ).returncode == 0

        # ---- 4. the wiki contradicts the source → report the conflict -----
        assert _sh(env, "conflict", "--interaction-id", iid,
                   "--page", "auth",
                   "--claim", "service listens on port 9090",
                   "--source-truth", "SERVICE_PORT = 8080",
                   "--source-ref", "src/auth.py:2").returncode == 0

        # ---- 5. finish with a capped answer -------------------------------
        assert _sh(env, "finish", "--interaction-id", iid,
                   "--outcome", "conflict_found", "--context-assisted", "yes",
                   "--answer", "A" * 2500).returncode == 0

        # ---- 6. the interaction chain reconstructs, ordered ----------------
        r = await api.get(f"/api/stats/interactions/{iid}")
        assert r.status_code == 200, r.text
        data = r.json()
        it = data["interaction"]
        assert it["status"] == "conflict_found"
        assert it["question"] == "How does auth work?"
        assert len(it["final_answer"]) == 2000           # client-side cap
        assert it["context_assisted"] == 1
        assert it["pages_used_count"] == 1
        assert it["source_checks_count"] == 1
        assert it["conflicts_count"] == 1
        assert it["actor_id"] and it["installation_id"] and it["session_id"]
        types = [e["event_type"] for e in data["events"]]
        assert types[0] == "interaction.started"
        assert types[-1] == "interaction.finished"
        for t in ("sync.started", "sync.finished", "context.used",
                  "source.checked", "search.performed", "conflict.reported"):
            assert t in types, t
        sync_outcomes = [e["outcome"] for e in data["events"]
                        if e["event_type"] == "sync.finished"]
        assert sync_outcomes == ["refreshed", "no_change"]

        # ---- 7. headline metrics (skill story) -----------------------------
        m = (await api.get("/api/stats/headline")).json()["metrics"]
        assert m["available_wikis"] >= 1
        assert m["active_installations"] == 1
        assert m["active_actors"] == 1
        assert m["skill_interactions"] == 1
        assert m["successful_syncs"] == 2                # refreshed + no_change
        assert m["context_assisted_interactions"] == 1
        assert m["questions_captured"] == 1
        assert m["conflicts_reported"] == 1              # server-observed fact

        # ---- 8. delivery facts line up with the client story ---------------
        d = (await api.get("/api/stats/delivery")).json()
        assert d["sync_outcomes"] == {"refreshed": 1, "no_change": 1}
        assert d["deliveries"]["wiki.manifest_delivered"] >= 1
        assert d["deliveries"]["wiki.page_delivered"] >= 2
        assert d["pages_used_total"] == 1
        assert d["zero_result_searches"] == 1

        # ---- 9. Prelude story: 2nd commit → stale update -------------------
        (env["repo"] / "src" / "auth.py").write_text(
            "# auth entrypoint\nSERVICE_PORT = 8080\nUSE_JWT = True\n")
        _git(env["repo"], "add", "-A")
        _git(env["repo"], "commit", "-q", "-m", "add JWT flag")

        llm_stub.set_responses([
            json.dumps({"to_update": [
                {"page_id": "auth", "priority": 1, "reason": "JWT"}],
                "summary": "JWT"}),
            json.dumps({"mode": "full_rewrite",
                        "content": "# Auth\n\nPort 8080, now with JWT.\n"}),
            json.dumps({"to_update": [], "summary": "none"}),
        ])
        job = await store.create_job(
            job_type=JobType.STALE_UPDATE, repo_key=env["key"],
            trigger=TriggerType.MANUAL, priority=Priority.NORMAL,
            provider="claude-code-subscription",
            params={"owner": OWNER, "repo": REPO, "repo_type": TYPE,
                    "language": LANG, "local_path": str(env["repo"]),
                    "branch": BRANCH})
        await store.transition(job.job_id, JobStatus.RUNNING)
        await handle_stale_update(await store.get_job(job.job_id), store)

        page = wiki_storage.read_page(OWNER, REPO, TYPE, LANG, "auth", BRANCH)
        assert "JWT" in page                             # page really updated

        m = (await api.get("/api/stats/headline")).json()["metrics"]
        assert m["commits_observed"] == 1
        assert m["commits_incorporated"] == 1
        assert m["stale_updates_completed"] == 1

        ops = (await api.get("/api/stats/operations")).json()["operations"]
        assert ops["stale_update.completed"].get("updated") == 1
        assert ops["stale_update.page_updated"]["any"] == 1
        assert ops["commits.observed"]["any"] == 1
        assert ops["commits.incorporated"]["any"] == 1

        # ---- 10. tab payloads carry the cross-links -------------------------
        q = (await api.get("/api/stats/quality")).json()
        assert q["interaction_statuses"] == {"conflict_found": 1}
        assert q["recent_questions"][0]["question"] == "How does auth work?"
        repos = (await api.get("/api/stats/repos")).json()["repos"]
        row = next(x for x in repos if x["repo_key"] == env["key"])
        assert row["interactions"] == 1
        assert row["actors"] == 1
