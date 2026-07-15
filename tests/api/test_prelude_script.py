"""Shell tests for the unified skill script prelude.sh (skill v2, step 4).

Drives the REAL bash script as a subprocess against an in-test stub HTTP
server. Covers the telemetry contract: stdout discipline, identity/state
files, session reuse, outbox spool + flush retry, fail-open exit codes,
answer capping, and the analytics kill switch.

The conftest `_block_network` monkeypatch only affects THIS process —
the bash/curl subprocess is unaffected; the stub server restores the real
socket class (socket.SocketType keeps the original reference).
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

pytestmark = pytest.mark.integration

SCRIPT_SRC = (Path(__file__).resolve().parents[2]
              / "api" / "skill_template" / "scripts" / "prelude.sh")


class _Recorder(BaseHTTPRequestHandler):
    records: list  # (path, body_dict) — assigned per server instance
    gets: list     # (path, headers_dict) — recorded GETs (sync traffic)
    wiki: dict     # path -> (status, bytes) routes for the wiki lookup API

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length)
        try:
            body = json.loads(raw)
        except Exception:
            body = {"_raw": raw.decode("utf-8", "replace")}
        self.server.records.append((self.path, body))  # type: ignore[attr-defined]
        if self.path == "/api/wiki/conflicts":
            code = getattr(self.server, "conflict_status", 200)
            payload = json.dumps({"id": 7, "was_new": True}).encode()
        else:
            code = 201 if self.path.endswith("/start") else 202
            payload = json.dumps({"accepted": True, "duplicate": False}).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):  # noqa: N802 — serves the wiki lookup API for sync
        self.server.gets.append(  # type: ignore[attr-defined]
            (self.path, dict(self.headers)))
        status, payload = self.server.wiki.get(  # type: ignore[attr-defined]
            self.path, (404, b"not found"))
        self.send_response(status)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *a):  # silence
        pass


def _real_socket_class():
    """Recover the REAL socket.socket wrapper class from under the conftest
    `_block_network` guard. The guard function closes over the original class;
    `socket.SocketType` is NOT usable (it's the raw `_socket.socket` C class,
    which lacks makefile() and crashes http.server handler threads)."""
    guard = socket.socket
    if isinstance(guard, type):
        return guard          # guard not installed (running standalone)
    for cell in guard.__closure__ or ():
        v = cell.cell_contents
        if isinstance(v, type) and issubclass(v, socket.SocketType):
            return v
    raise RuntimeError("could not recover the real socket class")


@pytest.fixture
def stub_server(monkeypatch):
    """Record-everything intake stub on an ephemeral port (real socket)."""
    monkeypatch.setattr(socket, "socket", _real_socket_class())  # undo net-block
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Recorder)
    srv.records = []  # type: ignore[attr-defined]
    srv.gets = []     # type: ignore[attr-defined]
    srv.wiki = {}     # type: ignore[attr-defined]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield srv
    srv.shutdown()


KEY = "github__o__r__b-deadbeefdeadbeef__en"


def _arm_wiki(srv, generated_at="2026-07-01T00:00:00Z"):
    """Serve a 2-page wiki through the lookup API routes sync uses."""
    manifest = json.dumps({
        "generated_at": generated_at, "multi_module": False,
        "wiki_structure": {"pages": [{"id": "index"}, {"id": "auth"}]},
    }).encode()
    srv.wiki = {
        f"/api/wiki/lookup/list/{KEY}": (200, manifest),
        f"/api/wiki/lookup/page/{KEY}/index": (200, b"# Index\n"),
        f"/api/wiki/lookup/page/{KEY}/auth": (200, b"# Auth\n"),
    }


@pytest.fixture
def skill(tmp_path):
    """A skill install inside a git repo with a configured identity."""
    repo = tmp_path / "repo"
    sk = repo / ".claude" / "skills" / "prelude"
    (sk / "scripts").mkdir(parents=True)
    shutil.copy(SCRIPT_SRC, sk / "scripts" / "prelude.sh")
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Jane"],
                   check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email",
                    "jane@x.com"], check=True)
    home = tmp_path / "home"
    home.mkdir()
    return {"dir": sk, "home": home, "tmp": tmp_path}


def _config(skill, port):
    (skill["dir"] / "config.env").write_text(
        f"PRELUDE_SOURCE=http://127.0.0.1:{port}\n"
        "PRELUDE_DEFAULT_KEY=github__o__r__b-deadbeefdeadbeef__en\n"
        "PRELUDE_REPO=r\nPRELUDE_OWNER=o\nPRELUDE_REPO_TYPE=github\n"
        "PRELUDE_BRANCH=main\nPRELUDE_SUBFOLDER=\nPRELUDE_LANGUAGE=en\n"
        "export PRELUDE_SOURCE PRELUDE_DEFAULT_KEY PRELUDE_REPO PRELUDE_OWNER "
        "PRELUDE_REPO_TYPE PRELUDE_BRANCH PRELUDE_SUBFOLDER PRELUDE_LANGUAGE\n")


def _run(skill, *args, env_extra=None):
    env = {**os.environ, "HOME": str(skill["home"])}
    env.update(env_extra or {})
    return subprocess.run(
        ["bash", str(skill["dir"] / "scripts" / "prelude.sh"), *args],
        capture_output=True, text=True, timeout=30, env=env)


def test_start_prints_only_uuid_and_reports_identity(skill, stub_server):
    _config(skill, stub_server.server_address[1])
    r = _run(skill, "start", "--question", "How does auth work?")
    assert r.returncode == 0, r.stderr
    iid = r.stdout.strip()
    assert len(iid.splitlines()) == 1 and len(iid) == 36   # bare uuid only
    assert len(stub_server.records) == 1
    path, body = stub_server.records[0]
    assert path == "/api/analytics/interactions/start"
    assert body["interaction_id"] == iid
    assert body["question"] == "How does auth work?"
    ident = body["identity"]
    assert ident["git_name"] == "Jane"
    assert ident["git_email"] == "jane@x.com"
    assert len(ident["actor_id"]) == 64                    # sha256 hex
    assert ident["repo_key"] == "github__o__r__b-deadbeefdeadbeef__en"
    assert ident["skill_version"]
    assert ident["session_provenance"] == "best_effort_local"


def test_installation_id_stable_and_fresh_in_copied_dir(skill, stub_server):
    _config(skill, stub_server.server_address[1])
    _run(skill, "start", "--question", "q1")
    _run(skill, "start", "--question", "q2")
    ids = {r[1]["identity"]["installation_id"] for r in stub_server.records}
    assert len(ids) == 1                                   # stable across runs
    # A COPY of the skill without its state dir = a new installation.
    sk2 = skill["dir"].parent / "prelude-copy"
    shutil.copytree(skill["dir"], sk2)
    shutil.rmtree(sk2 / ".prelude-state")
    r = subprocess.run(
        ["bash", str(sk2 / "scripts" / "prelude.sh"), "start",
         "--question", "q3"],
        capture_output=True, text=True, timeout=30,
        env={**os.environ, "HOME": str(skill["home"])})
    assert r.returncode == 0
    new_id = stub_server.records[-1][1]["identity"]["installation_id"]
    assert new_id not in ids                               # fresh install id
    # machine_id is HOME-scoped → shared across both installs.
    machines = {r[1]["identity"]["machine_id"] for r in stub_server.records}
    assert len(machines) == 1


def test_use_search_finish_events(skill, stub_server):
    _config(skill, stub_server.server_address[1])
    iid = _run(skill, "start", "--question", "q").stdout.strip()
    assert _run(skill, "use", "--interaction-id", iid,
                "--page", "p1", "--page", "p2",
                "--source", "a.py", "--agreement", "agreed").returncode == 0
    assert _run(skill, "search", "--interaction-id", iid,
                "--query", "auth", "--result-count", "3",
                "--selected-page", "p1").returncode == 0
    assert _run(skill, "finish", "--interaction-id", iid,
                "--outcome", "completed", "--context-assisted", "yes",
                "--answer", "It uses OAuth.").returncode == 0
    by_path: dict = {}
    for path, body in stub_server.records:
        by_path.setdefault(path.rsplit("/", 1)[-1], []).append(body)
    events = [e for _, b in stub_server.records
              for e in ([b] if "event_type" in b else b.get("events", []))]
    types = [e.get("event_type") for e in events if e.get("event_type")]
    assert "context.used" in types and "source.checked" in types
    assert "search.performed" in types
    used = next(e for e in events if e.get("event_type") == "context.used")
    assert used["detail"]["page_ids"] == ["p1", "p2"]
    fin = by_path["finish"][0]
    assert fin["outcome"] == "completed"
    assert fin["final_answer"] == "It uses OAuth."
    assert fin["summary"]["context_assisted"] is True


def test_finish_answer_capped_client_side(skill, stub_server):
    _config(skill, stub_server.server_address[1])
    iid = _run(skill, "start", "--question", "q").stdout.strip()
    long_answer = "x" * 3000
    r = _run(skill, "finish", "--interaction-id", iid, "--outcome",
             "completed", "--answer", long_answer,
             env_extra={"PRELUDE_MAX_ANSWER_CHARS": "2000"})
    assert r.returncode == 0
    fin = [b for p, b in stub_server.records if p.endswith("/finish")][0]
    assert len(fin["final_answer"]) == 2000


def test_fail_open_offline_then_flush_delivers(skill, stub_server):
    # Point at a DEAD port: everything spools, exit 0, uuid printed.
    _config(skill, 1)   # port 1 — nothing listens
    r = _run(skill, "start", "--question", "offline q")
    assert r.returncode == 0 and len(r.stdout.strip()) == 36
    iid = r.stdout.strip()
    assert _run(skill, "use", "--interaction-id", iid,
                "--page", "p1").returncode == 0
    outbox = skill["dir"] / ".prelude-state" / "outbox"
    assert len(list(outbox.glob("*.json"))) == 2           # start + use spooled
    # Server comes back: flush drains the spool in order.
    _config(skill, stub_server.server_address[1])
    assert _run(skill, "flush").returncode == 0
    assert len(list(outbox.glob("*.json"))) == 0
    paths = [p for p, _ in stub_server.records]
    assert paths[0].endswith("/start")
    assert paths[1].endswith(f"/{iid}/events")


def test_session_reused_within_idle_window(skill, stub_server):
    _config(skill, stub_server.server_address[1])
    _run(skill, "start", "--question", "q1")
    _run(skill, "start", "--question", "q2")
    sessions = {r[1]["identity"]["session_id"] for r in stub_server.records}
    assert len(sessions) == 1                              # same session
    iids = {r[1]["interaction_id"] for r in stub_server.records}
    assert len(iids) == 2                                  # fresh interactions


def test_arg_errors_exit_2(skill, stub_server):
    _config(skill, stub_server.server_address[1])
    assert _run(skill, "use", "--interaction-id", "x").returncode == 2
    assert _run(skill, "finish", "--interaction-id", "x",
                "--outcome", "nope").returncode == 2
    assert _run(skill, "bogus").returncode == 2
    assert len(stub_server.records) == 0                   # nothing sent


def _events_of(stub_server, etype):
    out = []
    for _, b in stub_server.records:
        for e in ([b] if "event_type" in b else b.get("events", [])):
            if e.get("event_type") == etype:
                out.append(e)
    return out


@pytest.mark.slow  # ~4.3s: drives the real prelude.sh skill against a stub server
def test_sync_refreshed_then_no_change(skill, stub_server):
    _config(skill, stub_server.server_address[1])
    _arm_wiki(stub_server)
    iid = _run(skill, "start", "--question", "q").stdout.strip()
    r = _run(skill, "sync", "--interaction-id", iid)
    assert r.returncode == 0, r.stderr
    # Per-key layout (skill 2.3): each wiki lives under pages/<key>/.
    assert (skill["dir"] / "pages" / KEY / "index.md").exists()
    assert (skill["dir"] / "pages" / KEY / "auth.md").exists()
    fin = _events_of(stub_server, "sync.finished")
    assert fin and fin[-1]["detail"]["sync_outcome"] == "refreshed"
    assert fin[-1]["detail"]["pages_downloaded"] == 2
    # Second sync: manifest signature unchanged → no_change fast path.
    r = _run(skill, "sync", "--interaction-id", iid)
    assert r.returncode == 0
    fin = _events_of(stub_server, "sync.finished")
    assert fin[-1]["detail"]["sync_outcome"] == "no_change"
    # sync.started emitted once per sync run.
    assert len(_events_of(stub_server, "sync.started")) == 2


def test_sync_correlation_headers_on_lookup_calls(skill, stub_server):
    _config(skill, stub_server.server_address[1])
    _arm_wiki(stub_server)
    iid = _run(skill, "start", "--question", "q").stdout.strip()
    _run(skill, "sync", "--interaction-id", iid)
    lookup_gets = [h for p, h in stub_server.gets if "/api/wiki/lookup/" in p]
    assert lookup_gets
    for headers in lookup_gets:
        assert headers.get("X-Prelude-Interaction-ID") == iid
        assert headers.get("X-Prelude-Installation-ID")


def test_sync_stale_cache_and_failed_no_cache(skill, stub_server):
    # No cache + dead server → exit 1.
    _config(skill, 1)
    r = _run(skill, "sync")
    assert r.returncode == 1
    # Build a cache from the live server first.
    _config(skill, stub_server.server_address[1])
    _arm_wiki(stub_server)
    assert _run(skill, "sync").returncode == 0
    # Server dies → stale cache is still usable → exit 0 with WARN.
    _config(skill, 1)
    r = _run(skill, "sync")
    assert r.returncode == 0
    assert "stale local cache" in r.stderr


def test_bare_sync_emits_no_telemetry(skill, stub_server):
    _config(skill, stub_server.server_address[1])
    _arm_wiki(stub_server)
    assert _run(skill, "sync").returncode == 0     # no --interaction-id
    assert (skill["dir"] / "pages" / KEY / "index.md").exists()
    assert stub_server.records == []               # zero intake POSTs


def test_missing_option_value_exits_2_not_hang(skill, stub_server):
    """Codex cp2 #2: `--question` with NO value used to make `shift 2` fail
    and the parse loop spin forever. Must exit 2 promptly (the 30s subprocess
    timeout turns a regression into a hard test failure)."""
    _config(skill, stub_server.server_address[1])
    assert _run(skill, "start", "--question").returncode == 2
    assert _run(skill, "finish", "--interaction-id").returncode == 2
    # conflict keeps its best-effort contract: skip with exit 0, no request.
    r = _run(skill, "conflict", "--page")
    assert r.returncode == 0
    assert not [p for p, _ in stub_server.records if "conflicts" in p]


def test_use_sends_one_batched_request(skill, stub_server):
    """Codex cp2 #4: pages + sources = TWO events but ONE flush → one batched
    POST (a dead endpoint costs at most one budget per command)."""
    _config(skill, stub_server.server_address[1])
    iid = _run(skill, "start", "--question", "q").stdout.strip()
    stub_server.records.clear()
    _run(skill, "use", "--interaction-id", iid,
         "--page", "p1", "--source", "a.py")
    event_posts = [b for p, b in stub_server.records if p.endswith("/events")]
    assert len(event_posts) == 1
    assert {e["event_type"] for e in event_posts[0]["events"]} == {
        "context.used", "source.checked"}


def test_batch_reject_falls_back_to_individual_sends(skill, stub_server):
    """Codex cp2 #1: a batch 4xx ingested NOTHING server-side (transactional)
    — the flush must retry events individually, not drop the whole batch."""
    _config(skill, stub_server.server_address[1])
    iid = "11111111-2222-3333-4444-555555555555"
    outbox = skill["dir"] / ".prelude-state" / "outbox"
    outbox.mkdir(parents=True, exist_ok=True)
    good = {"event_id": "e-good", "event_type": "search.performed",
            "identity": {}, "detail": {"query": "q", "result_count": 1}}
    poison = {"event_id": "e-poison", "event_type": "search.performed",
              "identity": {}, "detail": {"query": "p", "result_count": 2}}
    (outbox / f"1.events.{iid}.a.json").write_text(json.dumps(good))
    (outbox / f"2.events.{iid}.b.json").write_text(json.dumps(poison))
    # First flush: the BATCH request is rejected (422) → individual retries.
    stub_server.batch_reject_once = True

    class _Once(_Recorder):
        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length))
            self.server.records.append((self.path, body))
            if "events" in body and getattr(self.server, "batch_reject_once", False):
                self.server.batch_reject_once = False
                payload = b'{"detail": "bad batch"}'
                self.send_response(422)
            elif body.get("event_id") == "e-poison":
                payload = b'{"detail": "bad event"}'
                self.send_response(422)
            else:
                payload = b'{"accepted": true}'
                self.send_response(202)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    stub_server.RequestHandlerClass = _Once
    r = _run(skill, "flush")
    assert r.returncode == 0
    # good delivered individually (202) and removed; poison dropped (422).
    assert not list(outbox.glob("*.json")), list(outbox.glob("*"))
    individual = [b for p, b in stub_server.records
                  if p.endswith("/events") and "events" not in b]
    assert {b["event_id"] for b in individual} == {"e-good", "e-poison"}


def test_conflict_telemetry_only_on_persisted_report(skill, stub_server):
    """Codex cp2 #5: conflict.reported telemetry mirrors REALITY — emitted
    only when the server persisted the report, carrying conflict_id/was_new."""
    _config(skill, stub_server.server_address[1])
    iid = _run(skill, "start", "--question", "q").stdout.strip()
    # Failure case: server 500s the conflict POST → NO telemetry event.
    stub_server.conflict_status = 500
    stub_server.records.clear()
    _run(skill, "conflict", "--interaction-id", iid,
         "--page", "p1", "--claim", "c")
    events = [e for p, b in stub_server.records if p.endswith("/events")
              for e in ([b] if "event_type" in b else b.get("events", []))]
    assert not [e for e in events if e["event_type"] == "conflict.reported"]
    # Success case: 200 with id/was_new → telemetry carries them.
    stub_server.conflict_status = 200
    stub_server.records.clear()
    _run(skill, "conflict", "--interaction-id", iid,
         "--page", "p1", "--claim", "c")
    events = [e for p, b in stub_server.records if p.endswith("/events")
              for e in ([b] if "event_type" in b else b.get("events", []))]
    rep = [e for e in events if e["event_type"] == "conflict.reported"]
    assert rep and rep[0]["detail"]["conflict_id"] == 7
    assert rep[0]["detail"]["was_new"] is True


def test_kill_switch_env_beats_config(skill, stub_server):
    """Real-env e2e C3 regression: config.env ships ANALYTICS_ENABLED=1 —
    the ENVIRONMENT override =0 must still win (env > config > default)."""
    _config(skill, stub_server.server_address[1])
    with open(skill["dir"] / "config.env", "a") as f:
        f.write("PRELUDE_ANALYTICS_ENABLED=1\n"
                "export PRELUDE_ANALYTICS_ENABLED\n")
    r = _run(skill, "start", "--question", "q",
             env_extra={"PRELUDE_ANALYTICS_ENABLED": "0"})
    assert r.returncode == 0
    assert len(r.stdout.strip()) == 36
    assert len(stub_server.records) == 0


def test_kill_switch_disables_telemetry(skill, stub_server):
    _config(skill, stub_server.server_address[1])
    r = _run(skill, "start", "--question", "q",
             env_extra={"PRELUDE_ANALYTICS_ENABLED": "0"})
    assert r.returncode == 0
    assert len(r.stdout.strip()) == 36                     # id still printed
    assert len(stub_server.records) == 0                   # nothing sent
    outbox = skill["dir"] / ".prelude-state" / "outbox"
    assert not list(outbox.glob("*.json")) if outbox.exists() else True


def test_page_id_path_form_normalized(skill, stub_server):
    """Real-agent e2e regression: agents pass the READ path
    ('webservice/page-9', 'pages/webservice/page-9.md') — both use and
    conflict must normalize to the server's '<module>__<page>' id form."""
    _config(skill, stub_server.server_address[1])
    iid = _run(skill, "start", "--question", "q").stdout.strip()
    _run(skill, "use", "--interaction-id", iid,
         "--page", "pages/webservice/page-9.md", "--page", "auth")
    events = [e for _, b in stub_server.records
              for e in ([b] if "event_type" in b else b.get("events", []))]
    used = next(e for e in events if e.get("event_type") == "context.used")
    assert used["detail"]["page_ids"] == ["webservice__page-9", "auth"]
    _run(skill, "conflict", "--interaction-id", iid,
         "--page", "webservice/page-9", "--claim", "c")
    conflict = [b for p, b in stub_server.records if p == "/api/wiki/conflicts"][0]
    assert conflict["page_id"] == "webservice__page-9"
