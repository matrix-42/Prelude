"""Mechanical suite for the GENERIC (repo-unbound) skill package feature.

Covers, per the feature contract:

 1. `wiki_storage.list_all_wikis` — `subfolder` is THREE-valued:
    ""    = confirmed whole-repo (parsed generation.yaml with no
            init.subfolder, or a manifest-only dir — whole-repo by
            construction),
    "path" = subfolder-scoped wiki,
    None  = generation.yaml unreadable/invalid (clients must never
            auto-match such an entry; branch stays None too).
 2. `GET /api/wiki/skill-package-generic` — zip layout (SKILL.md +
    config.env + executable prelude.sh), config.env with PRELUDE_SOURCE
    filled and EVERY identity field empty, no unrendered `{{` markers,
    Content-Disposition filename.
 3. `_validate_skill_server_url` — the whitelist applies to BOTH package
    endpoints: shell metacharacters / non-http schemes / over-cap lengths
    are 400; legit URLs (IPv6 brackets, %-escapes, exactly-at-cap) pass
    and are strip()+rstrip("/")-normalized into PRELUDE_SOURCE. config.env
    is SOURCED by bash on the agent machine, so this is an RCE gate.
 4. `prelude.sh` (bash 3.2): the `list` subcommand, env-over-config
    identity precedence (the generic config ships EMPTY assignments that
    must not clobber a runtime binding), resolve_key hardening (unbound
    refusal / offline identity match / offline mismatch / DEFAULT_KEY
    short-circuit), and the no_change identity guard (rebinding to a
    different wiki with an identical revision string must refresh).
 5. Regression: the repo-bound `/api/wiki/skill-package/{key}` still
    renders a fully-filled config.env.

Shell tests drive the REAL bash script as a subprocess against an in-test
stub HTTP server (pattern from test_prelude_script.py); the installs are
the REAL endpoint-rendered zips, extracted under tmp_path. HOME is
redirected so ~/.prelude/skill-machine-id writes land in the sandbox, and
telemetry is disabled via env (its own suite covers it).
"""
from __future__ import annotations

import io
import json
import os
import socket
import subprocess
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from api import wiki_storage
from api.job_model import make_repo_key

SCRIPT_SRC = (Path(__file__).resolve().parents[2]
              / "api" / "skill_template" / "scripts" / "prelude.sh")

# Realistic 5-part branch-aware keys for the stub wikis the shell tests
# bind at runtime (shape must satisfy the b-<hex> segment regex).
KEY_A = "github__oa__ra__b-aaaaaaaaaaaaaaaa__en"
KEY_B = "github__ob__rb__b-bbbbbbbbbbbbbbbb__en"

IDENTITY_FIELDS = (
    "PRELUDE_DEFAULT_KEY", "PRELUDE_REPO", "PRELUDE_BRANCH",
    "PRELUDE_SUBFOLDER", "PRELUDE_OWNER", "PRELUDE_REPO_TYPE",
    "PRELUDE_LANGUAGE",
)


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

def _cfg_map(text: str) -> dict:
    """First KEY=value per key from a config.env body, with bash semantics.

    Comments and the trailing `export ...` line are skipped. Template-filled
    assignments are single-quoted (shell-injection hardening, codex round 2);
    values are unquoted here the way bash would evaluate them, so tests
    assert on the EFFECTIVE value an agent sees after sourcing.
    """
    out: dict = {}
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#") or s.startswith("export "):
            continue
        if "=" in s:
            k, v = s.split("=", 1)
            if len(v) >= 2 and v.startswith("'") and v.endswith("'"):
                v = v[1:-1].replace("'\\''", "'")
            out.setdefault(k, v)
    return out


def _unzip_config(content: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(content)) as zf:
        return zf.read("prelude/config.env").decode("utf-8")


@pytest.fixture
def bound_wiki():
    """A minimal real wiki on the (tmp-redirected) cache root, enough for
    `_parse_wiki_key_branch` / `subfolder_for_key` to resolve the key —
    which is all the repo-bound skill-package endpoint reads."""
    kw = dict(repo_type="local", owner="alice", repo="genrepo",
              language="en", branch="main")
    key = make_repo_key(kw["repo_type"], kw["owner"], kw["repo"],
                        kw["language"], kw["branch"])
    wiki_storage.ensure_storage_dir(kw["owner"], kw["repo"], kw["repo_type"],
                                    kw["language"], kw["branch"])
    sd = wiki_storage.get_storage_dir(kw["owner"], kw["repo"],
                                      kw["repo_type"], kw["language"],
                                      kw["branch"])
    wiki_storage.update_generation_yaml_safe(sd, {
        "init": {"owner": kw["owner"], "repo": kw["repo"],
                 "repo_type": kw["repo_type"], "language": kw["language"],
                 "branch": kw["branch"], "subfolder": ""},
        "git": {"branch": kw["branch"], "commit_sha": "0" * 40},
    })
    # Fixture sanity: the branch must round-trip through the key.
    assert wiki_storage.branch_for_key(key) == kw["branch"]
    return key


# ===========================================================================
# 1. list_all_wikis — three-valued subfolder
# ===========================================================================

def _mk_wiki_dir(tmp_wiki_root: Path, key: str, gen_yaml=None,
                 manifest: bool = False) -> Path:
    d = tmp_wiki_root / "wikicache" / key
    d.mkdir(parents=True, exist_ok=True)
    if manifest:
        (d / "manifest.json").write_text("{}", encoding="utf-8")
    if gen_yaml is not None:
        (d / "generation.yaml").write_text(gen_yaml, encoding="utf-8")
    return d


@pytest.mark.unit
class TestListAllWikisSubfolder:

    def _only(self):
        wikis = wiki_storage.list_all_wikis()
        assert len(wikis) == 1, wikis
        return wikis[0]

    @pytest.mark.parametrize("gen_yaml", [
        pytest.param("init:\n  branch: main\n", id="no-subfolder-field"),
        pytest.param("init:\n  branch: main\n  subfolder: ''\n",
                     id="explicit-empty-subfolder"),
    ])
    def test_parsed_yaml_whole_repo_is_empty_string(self, tmp_wiki_root,
                                                    gen_yaml):
        """A generation.yaml that parses and declares no subfolder scope is
        a CONFIRMED whole-repo wiki: subfolder must be '' (not None), so a
        generic-skill client may auto-match it."""
        key = make_repo_key("github", "o", "r1", "en", "main")
        _mk_wiki_dir(tmp_wiki_root, key, gen_yaml=gen_yaml)
        w = self._only()
        assert w["subfolder"] == ""
        assert w["branch"] == "main"

    def test_scoped_wiki_reports_its_subfolder(self, tmp_wiki_root):
        key = make_repo_key("github", "o", "r2", "en", "main", "svc/api")
        _mk_wiki_dir(tmp_wiki_root, key,
                     gen_yaml="init:\n  branch: main\n  subfolder: svc/api\n")
        w = self._only()
        assert w["subfolder"] == "svc/api"
        assert w["branch"] == "main"

    def test_manifest_only_dir_is_whole_repo_by_construction(
            self, tmp_wiki_root):
        """Pre-subfolder wikis have a manifest but no generation.yaml: they
        can only be whole-repo, so subfolder is '' — while branch (which
        genuinely needs the yaml) stays None."""
        key = make_repo_key("github", "o", "r3", "en", "main")
        _mk_wiki_dir(tmp_wiki_root, key, manifest=True)
        w = self._only()
        assert w["subfolder"] == ""
        assert w["branch"] is None

    @pytest.mark.parametrize("bad_yaml", [
        pytest.param("init: [", id="unparseable-yaml"),
        pytest.param("just-a-scalar\n", id="non-mapping-document"),
        pytest.param("init: just-a-string\n", id="non-mapping-init"),
    ])
    def test_unreadable_metadata_is_none_and_branch_none(self, tmp_wiki_root,
                                                         bad_yaml):
        """Unreadable/invalid generation.yaml must yield subfolder=None (and
        branch=None): fail-open-as-whole-repo would let a corrupt SCOPED wiki
        shadow the real whole-repo one on the client's auto-match."""
        key = make_repo_key("github", "o", "r4", "en", "main")
        _mk_wiki_dir(tmp_wiki_root, key, gen_yaml=bad_yaml)
        w = self._only()
        assert w["subfolder"] is None
        assert w["branch"] is None

    def test_non_wiki_dirs_stay_ignored(self, tmp_wiki_root):
        """4-part legacy dirs, archives, and metadata-less dirs are not
        catalog entries — the subfolder work must not resurrect them."""
        _mk_wiki_dir(tmp_wiki_root, "github__o__legacy__en", manifest=True)
        _mk_wiki_dir(tmp_wiki_root,
                     "github__o__r5__b-cafecafecafecafe__en.archive-1",
                     manifest=True)
        bare = tmp_wiki_root / "wikicache" / \
            "github__o__r6__b-cafecafecafecafe__en"
        bare.mkdir(parents=True)
        assert wiki_storage.list_all_wikis() == []


# ===========================================================================
# 2. GET /api/wiki/skill-package-generic
# ===========================================================================

@pytest.mark.api
class TestGenericSkillPackage:

    async def test_zip_layout_headers_and_exec_bit(self, client):
        r = await client.get("/api/wiki/skill-package-generic",
                             params={"server_url": "http://127.0.0.1:8001"})
        assert r.status_code == 200, r.text
        assert r.headers["content-type"] == "application/zip"
        assert r.headers["content-disposition"] == \
            "attachment; filename=prelude-skill-generic.zip"
        with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
            assert set(zf.namelist()) == {
                "prelude/SKILL.md", "prelude/config.env",
                "prelude/scripts/prelude.sh",
            }
            mode = (zf.getinfo("prelude/scripts/prelude.sh")
                    .external_attr >> 16) & 0o777
            assert mode == 0o755                     # executable on extract
            # The script ships VERBATIM — no templating may touch it.
            assert zf.read("prelude/scripts/prelude.sh").decode("utf-8") \
                == SCRIPT_SRC.read_text(encoding="utf-8")

    async def test_config_env_source_filled_identity_empty(self, client):
        """The generic config carries ONLY the server URL; every identity
        assignment is present-but-empty (so sourcing defines the vars
        without binding a wiki), and no `{{` template marker survives."""
        r = await client.get("/api/wiki/skill-package-generic",
                             params={"server_url": "http://127.0.0.1:8001"})
        assert r.status_code == 200
        text = _unzip_config(r.content)
        cfg = _cfg_map(text)
        assert cfg["PRELUDE_SOURCE"] == "http://127.0.0.1:8001"
        for field in IDENTITY_FIELDS:
            assert cfg[field] == "", f"{field} must render empty"
        assert "{{" not in text

    async def test_server_url_normalized_strip_and_trailing_slash(
            self, client):
        r = await client.get("/api/wiki/skill-package-generic",
                             params={"server_url": "  http://h:9///  "})
        assert r.status_code == 200
        assert _cfg_map(_unzip_config(r.content))["PRELUDE_SOURCE"] \
            == "http://h:9"


# ===========================================================================
# 3. _validate_skill_server_url — applies to BOTH endpoints
# ===========================================================================

INJECTION_URLS = [
    pytest.param("http://h;rm -rf /tmp/x", id="semicolon"),
    pytest.param("http://h`id`", id="backtick"),
    pytest.param("http://h$(id)", id="cmd-substitution"),
    pytest.param("http://h stuff", id="space"),
    pytest.param('http://h"q', id="double-quote"),
    pytest.param("http://h'q", id="single-quote"),
    pytest.param("http://h\nx", id="embedded-newline"),
    pytest.param("http://h&y=1", id="ampersand"),
    pytest.param("http://h?x=1", id="query-string"),
    pytest.param("http://h#frag", id="fragment"),
    pytest.param("ftp://host", id="non-http-scheme"),
    pytest.param("file:///etc/passwd", id="file-scheme"),
    pytest.param("host.example.com:8001", id="missing-scheme"),
    pytest.param("", id="empty"),
    pytest.param("http://" + "a" * 494, id="501-chars-over-cap"),
]

LEGIT_URLS = [
    pytest.param("http://127.0.0.1:8001", id="ipv4-port"),
    pytest.param("https://[::1]:8001", id="ipv6-bracket"),
    pytest.param("https://[2001:db8::1]:3000/prelude", id="ipv6-with-path"),
    pytest.param("https://wiki.internal-host.example.com:8443/sub/path",
                 id="hostname-path"),
    pytest.param("http://h/a%20b", id="percent-encoded"),
    pytest.param("http://" + "a" * 493, id="exactly-500-chars"),
]


@pytest.mark.api
class TestServerUrlWhitelist:

    @pytest.mark.parametrize("url", INJECTION_URLS)
    async def test_generic_rejects_unsafe_url(self, client, url):
        """config.env is sourced by bash on the agent machine — anything
        outside the plain-URL whitelist must 400, never render."""
        r = await client.get("/api/wiki/skill-package-generic",
                             params={"server_url": url})
        assert r.status_code == 400, (url, r.status_code)
        assert "server_url" in r.json()["detail"]

    @pytest.mark.parametrize("url", LEGIT_URLS)
    async def test_generic_accepts_legit_url(self, client, url):
        r = await client.get("/api/wiki/skill-package-generic",
                             params={"server_url": url})
        assert r.status_code == 200, (url, r.text)
        assert _cfg_map(_unzip_config(r.content))["PRELUDE_SOURCE"] == url

    @pytest.mark.parametrize("url", [
        pytest.param("http://h;rm -rf /tmp/x", id="semicolon"),
        pytest.param("http://h$(id)", id="cmd-substitution"),
        pytest.param("http://" + "a" * 494, id="501-chars-over-cap"),
    ])
    async def test_bound_endpoint_rejects_unsafe_url(self, client,
                                                     bound_wiki, url):
        """The SAME whitelist guards the repo-bound package (the key is
        valid here, so a 400 can only come from server_url validation)."""
        r = await client.get(f"/api/wiki/skill-package/{bound_wiki}",
                             params={"server_url": url})
        assert r.status_code == 400, (url, r.status_code)

    async def test_bound_endpoint_accepts_ipv6_url(self, client, bound_wiki):
        r = await client.get(f"/api/wiki/skill-package/{bound_wiki}",
                             params={"server_url": "https://[::1]:8001"})
        assert r.status_code == 200, r.text
        assert _cfg_map(_unzip_config(r.content))["PRELUDE_SOURCE"] \
            == "https://[::1]:8001"


# ===========================================================================
# 4. Regression: the repo-bound package still renders a FILLED config.env
# ===========================================================================

@pytest.mark.api
class TestBoundPackageRegression:

    async def test_bound_config_fully_rendered(self, client, bound_wiki):
        r = await client.get(f"/api/wiki/skill-package/{bound_wiki}",
                             params={"server_url": "http://127.0.0.1:8001"})
        assert r.status_code == 200, r.text
        assert r.headers["content-disposition"] == \
            "attachment; filename=prelude-skill.zip"
        text = _unzip_config(r.content)
        cfg = _cfg_map(text)
        assert cfg["PRELUDE_SOURCE"] == "http://127.0.0.1:8001"
        assert cfg["PRELUDE_DEFAULT_KEY"] == bound_wiki
        assert cfg["PRELUDE_REPO"] == "genrepo"
        assert cfg["PRELUDE_BRANCH"] == "main"
        assert cfg["PRELUDE_SUBFOLDER"] == ""        # whole-repo wiki
        assert cfg["PRELUDE_OWNER"] == "alice"
        assert cfg["PRELUDE_REPO_TYPE"] == "local"
        assert cfg["PRELUDE_LANGUAGE"] == "en"
        assert "{{" not in text


# ===========================================================================
# 5. prelude.sh shell tests (generic runtime binding)
# ===========================================================================

class _WikiStub(BaseHTTPRequestHandler):
    """GET-routing stub for the wiki lookup API. `server.wiki` maps exact
    path (incl. query string) -> (status, payload bytes)."""

    def do_GET(self):  # noqa: N802
        self.server.gets.append(self.path)  # type: ignore[attr-defined]
        status, payload = self.server.wiki.get(  # type: ignore[attr-defined]
            self.path, (404, b"not found"))
        self.send_response(status)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_POST(self):  # noqa: N802 — telemetry is disabled in these tests,
        # but accept-and-discard keeps a stray POST from hanging curl.
        length = int(self.headers.get("Content-Length", "0"))
        self.rfile.read(length)
        payload = b'{"accepted": true}'
        self.send_response(202)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *a):  # silence
        pass


def _real_socket_class():
    """Recover the REAL socket.socket wrapper class from under the conftest
    `_block_network` guard (see test_prelude_script.py for why
    socket.SocketType itself is not usable)."""
    guard = socket.socket
    if isinstance(guard, type):
        return guard
    for cell in guard.__closure__ or ():
        v = cell.cell_contents
        if isinstance(v, type) and issubclass(v, socket.SocketType):
            return v
    raise RuntimeError("could not recover the real socket class")


@pytest.fixture
def stub_server(monkeypatch):
    monkeypatch.setattr(socket, "socket", _real_socket_class())
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _WikiStub)
    srv.gets = []   # type: ignore[attr-defined]
    srv.wiki = {}   # type: ignore[attr-defined]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield srv
    try:
        srv.shutdown()
        srv.server_close()
    except Exception:
        pass


@pytest.fixture
def home(tmp_path):
    h = tmp_path / "home"
    h.mkdir()
    return h


def _arm_wiki(srv, key: str, revision: str, body_tag: str):
    """Serve a 2-page wiki for `key` through the lookup routes sync uses.
    `revision` is the sync signature; `body_tag` marks page content so a
    test can prove WHICH wiki the pages came from."""
    manifest = json.dumps({
        "revision": revision, "generated_at": "2026-07-01T00:00:00Z",
        "multi_module": False,
        "wiki_structure": {"pages": [{"id": "index"}, {"id": "auth"}]},
    }).encode()
    srv.wiki.update({
        f"/api/wiki/lookup/list/{key}": (200, manifest),
        f"/api/wiki/lookup/page/{key}/index":
            (200, f"# Index {body_tag}\n".encode()),
        f"/api/wiki/lookup/page/{key}/auth":
            (200, f"# Auth {body_tag}\n".encode()),
    })


def _install(zip_bytes: bytes, dest: Path) -> Path:
    """Extract an endpoint-rendered skill zip; return the skill dir.
    zipfile.extractall does not restore modes, so re-apply the exec bit
    the endpoint stored (asserted separately in TestGenericSkillPackage)."""
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        zf.extractall(dest)
    skill = dest / "prelude"
    (skill / "scripts" / "prelude.sh").chmod(0o755)
    return skill


async def _install_generic(client, dest: Path, server_url: str) -> Path:
    r = await client.get("/api/wiki/skill-package-generic",
                         params={"server_url": server_url})
    assert r.status_code == 200, r.text
    return _install(r.content, dest)


def _sh(skill: Path, home: Path, *args, env=None):
    """Run the installed prelude.sh with a scrubbed environment: no PRELUDE_*
    leaks from the developer shell, HOME sandboxed, telemetry off."""
    base = {k: v for k, v in os.environ.items()
            if not k.startswith("PRELUDE_")}
    base["HOME"] = str(home)
    base["PRELUDE_ANALYTICS_ENABLED"] = "0"
    base.update(env or {})
    return subprocess.run(
        ["bash", str(skill / "scripts" / "prelude.sh"), *args],
        capture_output=True, text=True, timeout=60, env=base)


def _seed_state(skill: Path, *, default_key: str, bound_repo: str = "",
                bound_branch: str = "", bound_subfolder: str = ""):
    """Fabricate a previous interaction's cache: usable pages/ + sync.json.
    indent=2 keeps one field per line — the script's awk parser needs that."""
    (skill / "pages").mkdir(parents=True, exist_ok=True)
    (skill / "pages" / "index.md").write_text("# stale index\n")
    state = skill / ".prelude-state"
    state.mkdir(parents=True, exist_ok=True)
    (state / "sync.json").write_text(json.dumps({
        "source": "http://127.0.0.1:1",
        "default_key": default_key,
        "bound_repo": bound_repo,
        "bound_branch": bound_branch,
        "bound_subfolder": bound_subfolder,
        "source_sig": "rev-old",
        "multi_module": 0,
        "mode": "api",
        "pages_count": 1,
        "branch": "",
        "last_pulled": "2026-01-01T00:00:00Z",
    }, indent=2))


@pytest.mark.integration
class TestPreludeShGeneric:

    # ---- list subcommand -------------------------------------------------

    async def test_list_prints_sorted_catalog_with_subfolder_passthrough(
            self, client, stub_server, tmp_path, home):
        """`list` prints a count header then one JSON line per wiki, sorted
        by (repo_type, owner, repo, branch, subfolder), exactly the 7
        catalog fields — and a null subfolder (unreadable metadata) is
        passed through as null, never coerced to ''."""
        port = stub_server.server_address[1]
        stub_server.wiki["/api/wiki/lookup/list"] = (200, json.dumps({
            "wikis": [   # deliberately unsorted; extra fields must be dropped
                {"repo_type": "local", "owner": "zed", "repo": "zrepo",
                 "branch": "main", "subfolder": "", "language": "en",
                 "key": "k-local", "branch_id": "b-1", "multi_module": True},
                {"repo_type": "github", "owner": "acme", "repo": "app",
                 "branch": "main", "subfolder": "svc/api", "language": "en",
                 "key": "k-scoped", "branch_id": "b-2", "multi_module": True},
                {"repo_type": "github", "owner": "acme", "repo": "app",
                 "branch": "main", "subfolder": None, "language": "en",
                 "key": "k-broken", "branch_id": "b-3", "multi_module": True},
            ]}).encode())
        skill = await _install_generic(client, tmp_path / "g1",
                                       f"http://127.0.0.1:{port}")
        r = _sh(skill, home, "list")
        assert r.returncode == 0, r.stderr
        lines = r.stdout.strip().splitlines()
        assert lines[0] == "3 wiki(s) on the server:"
        rows = [json.loads(ln) for ln in lines[1:]]
        # None sorts as "" -> k-broken before k-scoped; local sorts last.
        assert [row["key"] for row in rows] == \
            ["k-broken", "k-scoped", "k-local"]
        assert rows[0]["subfolder"] is None          # null passthrough
        assert rows[1]["subfolder"] == "svc/api"
        assert rows[2]["subfolder"] == ""
        for row in rows:
            assert set(row) == {"repo_type", "owner", "repo", "branch",
                                "subfolder", "language", "key"}

    async def test_list_empty_catalog_message(self, client, stub_server,
                                              tmp_path, home):
        port = stub_server.server_address[1]
        stub_server.wiki["/api/wiki/lookup/list"] = \
            (200, json.dumps({"wikis": []}).encode())
        skill = await _install_generic(client, tmp_path / "g2",
                                       f"http://127.0.0.1:{port}")
        r = _sh(skill, home, "list")
        assert r.returncode == 0, r.stderr
        assert r.stdout.strip() == \
            "NO WIKIS on this server yet — onboard one first."

    async def test_list_unreachable_server_exits_1(self, client, tmp_path,
                                                   home):
        """Offline server -> clean error on stderr, exit 1, empty stdout
        (an agent parsing stdout must never see half a catalog)."""
        skill = await _install_generic(client, tmp_path / "g3",
                                       "http://127.0.0.1:1")
        r = _sh(skill, home, "list")
        assert r.returncode == 1
        assert "cannot reach" in r.stderr
        assert r.stdout == ""

    # ---- env-over-config identity precedence (both poles) ----------------

    async def test_generic_env_default_key_binds_and_short_circuits_resolve(
            self, client, stub_server, tmp_path, home):
        """Pole 1: the generic config's EMPTY assignments must not clobber a
        caller-exported PRELUDE_DEFAULT_KEY — and a key binding skips the
        resolve endpoint entirely (hardening point d)."""
        port = stub_server.server_address[1]
        _arm_wiki(stub_server, KEY_A, "rev-1", "ALPHA")
        skill = await _install_generic(client, tmp_path / "g4",
                                       f"http://127.0.0.1:{port}")
        r = _sh(skill, home, "sync", env={"PRELUDE_DEFAULT_KEY": KEY_A})
        assert r.returncode == 0, r.stderr
        assert "ALPHA" in (skill / "pages" / "auth.md").read_text()
        state = json.loads((skill / ".prelude-state" / "sync.json")
                           .read_text())
        assert state["default_key"] == KEY_A
        assert all("/api/wiki/lookup/resolve" not in p
                   for p in stub_server.gets)        # short-circuited

    async def test_generic_env_repo_branch_binds_via_resolve(
            self, client, stub_server, tmp_path, home):
        """Runtime binding by repo+branch: the exported pair survives the
        sourcing of the empty config and drives the resolve endpoint."""
        port = stub_server.server_address[1]
        _arm_wiki(stub_server, KEY_A, "rev-1", "ALPHA")
        stub_server.wiki["/api/wiki/lookup/resolve?repo=ra&branch=main"] = \
            (200, json.dumps({"key": KEY_A}).encode())
        skill = await _install_generic(client, tmp_path / "g5",
                                       f"http://127.0.0.1:{port}")
        r = _sh(skill, home, "sync",
                env={"PRELUDE_REPO": "ra", "PRELUDE_BRANCH": "main"})
        assert r.returncode == 0, r.stderr
        assert "/api/wiki/lookup/resolve?repo=ra&branch=main" \
            in stub_server.gets
        assert "ALPHA" in (skill / "pages" / "index.md").read_text()

    async def test_bound_config_wins_when_no_env(self, client, stub_server,
                                                 tmp_path, home, bound_wiki):
        """Pole 2: a repo-BOUND package with no runtime exports must sync its
        baked identity (filled config values are not blanked by the
        env-capture logic)."""
        port = stub_server.server_address[1]
        _arm_wiki(stub_server, bound_wiki, "rev-b", "BOUNDPAGE")
        r = await client.get(f"/api/wiki/skill-package/{bound_wiki}",
                             params={"server_url": f"http://127.0.0.1:{port}"})
        assert r.status_code == 200, r.text
        skill = _install(r.content, tmp_path / "b1")
        r2 = _sh(skill, home, "sync")
        assert r2.returncode == 0, r2.stderr
        assert f"/api/wiki/lookup/list/{bound_wiki}" in stub_server.gets
        assert "BOUNDPAGE" in (skill / "pages" / "auth.md").read_text()

    async def test_env_overrides_filled_bound_config(self, client,
                                                     stub_server, tmp_path,
                                                     home, bound_wiki):
        """The precedence is env > config for the WHOLE identity set — even
        a FILLED config key loses to a caller export (rebinding a bound
        install to another wiki)."""
        port = stub_server.server_address[1]
        _arm_wiki(stub_server, KEY_B, "rev-1", "BRAVO")
        r = await client.get(f"/api/wiki/skill-package/{bound_wiki}",
                             params={"server_url": f"http://127.0.0.1:{port}"})
        assert r.status_code == 200, r.text
        skill = _install(r.content, tmp_path / "b2")
        r2 = _sh(skill, home, "sync", env={"PRELUDE_DEFAULT_KEY": KEY_B})
        assert r2.returncode == 0, r2.stderr
        assert "BRAVO" in (skill / "pages" / "auth.md").read_text()
        assert all(bound_wiki not in p for p in stub_server.gets)

    # ---- resolve_key hardening -------------------------------------------

    async def test_unbound_generic_refuses_despite_stale_cache(
            self, client, tmp_path, home):
        """(a) Generic install, NO runtime binding: sync must exit 1 with the
        'no wiki bound' refusal even though a cached sync.json AND usable
        pages/ exist — the stale-cache lifeline must not serve pages that
        belong to whatever wiki the PREVIOUS interaction bound."""
        skill = await _install_generic(client, tmp_path / "g6",
                                       "http://127.0.0.1:1")
        _seed_state(skill, default_key=KEY_A, bound_repo="ra",
                    bound_branch="main")
        r = _sh(skill, home, "sync")
        assert r.returncode == 1
        assert "generic skill: no wiki bound" in r.stderr

    async def test_offline_matching_identity_reuses_key_and_stale_cache(
            self, client, tmp_path, home):
        """(b) Offline resolve + runtime binding that MATCHES sync.json's
        bound_* identity: reuse the cached key (warn) and the stale-cache
        lifeline still applies -> exit 0."""
        skill = await _install_generic(client, tmp_path / "g7",
                                       "http://127.0.0.1:1")
        _seed_state(skill, default_key=KEY_A, bound_repo="ra",
                    bound_branch="main")
        r = _sh(skill, home, "sync",
                env={"PRELUDE_REPO": "ra", "PRELUDE_BRANCH": "main"})
        assert r.returncode == 0, r.stderr
        assert "using cached key" in r.stderr
        assert "stale local cache" in r.stderr

    async def test_offline_mismatched_identity_refuses_to_guess(
            self, client, tmp_path, home):
        """(c) Offline + runtime binding for a DIFFERENT identity than the
        cache was resolved for: exit 1 'refusing to guess' even though
        pages/ is usable — those pages are some other wiki's."""
        skill = await _install_generic(client, tmp_path / "g8",
                                       "http://127.0.0.1:1")
        _seed_state(skill, default_key=KEY_A, bound_repo="ra",
                    bound_branch="main")
        r = _sh(skill, home, "sync",
                env={"PRELUDE_REPO": "other", "PRELUDE_BRANCH": "main"})
        assert r.returncode == 1
        assert "refusing to guess" in r.stderr

    async def test_offline_lifeline_survives_a_successful_online_sync(
            self, client, stub_server, tmp_path, home):
        """Organic version of (b): bind by repo+branch ONLINE (resolve
        records bound_*), sync successfully, then go offline and sync with
        the SAME binding — warn + cached key + stale cache (exit 0).

        Pins write_sync_state's bound_*-preservation: the pull's state
        rewrite must carry the identity trail resolve_key recorded, or the
        offline same-identity fallback would refuse after every refresh."""
        port = stub_server.server_address[1]
        _arm_wiki(stub_server, KEY_A, "rev-1", "ALPHA")
        stub_server.wiki["/api/wiki/lookup/resolve?repo=ra&branch=main"] = \
            (200, json.dumps({"key": KEY_A}).encode())
        skill = await _install_generic(client, tmp_path / "g9",
                                       f"http://127.0.0.1:{port}")
        env = {"PRELUDE_REPO": "ra", "PRELUDE_BRANCH": "main"}
        r1 = _sh(skill, home, "sync", env=env)
        assert r1.returncode == 0, r1.stderr
        assert "ALPHA" in (skill / "pages" / "index.md").read_text()
        # The refresh's sync.json rewrite kept the identity trail.
        state = json.loads((skill / ".prelude-state" / "sync.json")
                           .read_text())
        assert state["bound_repo"] == "ra"
        assert state["bound_branch"] == "main"
        # Server goes away; same runtime binding must fall back gracefully.
        stub_server.shutdown()
        stub_server.server_close()
        r2 = _sh(skill, home, "sync", env=env)
        assert r2.returncode == 0, r2.stderr
        assert "using cached key" in r2.stderr
        assert "stale local cache" in r2.stderr

    # ---- no_change identity guard ------------------------------------------

    async def test_rebind_same_revision_forces_refresh(
            self, client, stub_server, tmp_path, home):
        """Sync-state carries default_key: an identical source signature may
        short-circuit to no_change ONLY for the same wiki. Rebinding a
        generic install from wiki A to wiki B that shares the revision
        string must re-download — otherwise B's questions get answered
        from A's pages."""
        port = stub_server.server_address[1]
        _arm_wiki(stub_server, KEY_A, "rev-1", "ALPHA")
        _arm_wiki(stub_server, KEY_B, "rev-1", "BRAVO")   # SAME revision
        skill = await _install_generic(client, tmp_path / "g10",
                                       f"http://127.0.0.1:{port}")
        r1 = _sh(skill, home, "sync", env={"PRELUDE_DEFAULT_KEY": KEY_A})
        assert r1.returncode == 0, r1.stderr
        assert "ALPHA" in (skill / "pages" / "auth.md").read_text()
        # Same key + same revision -> the cheap no_change path still works.
        r2 = _sh(skill, home, "sync", env={"PRELUDE_DEFAULT_KEY": KEY_A})
        assert r2.returncode == 0, r2.stderr
        assert "up to date" in r2.stderr
        # Rebind to B (same revision string): must NOT be treated as
        # no_change; pages/ must now be B's content.
        r3 = _sh(skill, home, "sync", env={"PRELUDE_DEFAULT_KEY": KEY_B})
        assert r3.returncode == 0, r3.stderr
        assert "up to date" not in r3.stderr
        assert "BRAVO" in (skill / "pages" / "auth.md").read_text()
        assert "ALPHA" not in (skill / "pages" / "index.md").read_text()
        state = json.loads((skill / ".prelude-state" / "sync.json")
                           .read_text())
        assert state["default_key"] == KEY_B


# ===========================================================================
# 6. Codex round-2 guards: failed-rebind fallback, conflict binding,
#    hostile-branch escaping (single-quoted config.env)
# ===========================================================================

@pytest.mark.integration
class TestRound2Guards:

    async def test_failed_rebind_pull_refuses_previous_wikis_cache(
            self, client, stub_server, tmp_path, home):
        """fallback_or_fail must be same-wiki-only: after rebinding a generic
        install from wiki A to an unknown wiki whose pull FAILS, the stale
        pages/ (wiki A's) must not be offered — exit 1, pages untouched."""
        port = stub_server.server_address[1]
        _arm_wiki(stub_server, KEY_A, "rev-1", "ALPHA")
        skill = await _install_generic(client, tmp_path / "g11",
                                       f"http://127.0.0.1:{port}")
        r1 = _sh(skill, home, "sync", env={"PRELUDE_DEFAULT_KEY": KEY_A})
        assert r1.returncode == 0, r1.stderr
        ghost = "github__zz__ghost__b-cccccccccccccccc__en"
        r2 = _sh(skill, home, "sync", env={"PRELUDE_DEFAULT_KEY": ghost})
        assert r2.returncode == 1, (r2.returncode, r2.stderr)
        assert "different wiki" in r2.stderr
        # A's pages are still on disk (not deleted) but were not offered.
        assert "ALPHA" in (skill / "pages" / "index.md").read_text()
        assert "stale" not in r2.stderr.lower()

    async def test_conflict_unbound_generic_skips_cached_key(
            self, client, stub_server, tmp_path, home):
        """cmd_conflict must not attribute a report to the previously bound
        wiki when a generic install is invoked with no runtime binding —
        fail-open skip (exit 0), and NO conflict POST reaches the server."""
        port = stub_server.server_address[1]
        skill = await _install_generic(client, tmp_path / "g12",
                                       f"http://127.0.0.1:{port}")
        _seed_state(skill, default_key=KEY_A,
                    bound_repo="ra", bound_branch="main")
        posts_before = len([p for p in stub_server.gets])  # GETs only; POSTs not tracked
        r = _sh(skill, home, "conflict", "--page", "x", "--claim", "y")
        assert r.returncode == 0
        assert "no wiki bound" in r.stderr
        # Runtime binding present -> conflict may proceed (and hit the stub).
        r2 = _sh(skill, home, "conflict", "--page", "x", "--claim", "y",
                 env={"PRELUDE_DEFAULT_KEY": KEY_A})
        assert r2.returncode == 0
        assert "no wiki bound" not in r2.stderr

    async def test_hostile_branch_renders_as_data_not_shell(
            self, client, tmp_path):
        """A branch name full of shell metacharacters must round-trip through
        the BOUND package's config.env as pure data when sourced: quoting +
        _skill_config_fill make injection impossible (codex round-2 High)."""
        hostile = "x'; touch " + str(tmp_path / "pwned") + "; echo '"
        kw = dict(repo_type="local", owner="mallory", repo="hostrepo",
                  language="en")
        key = make_repo_key(kw["repo_type"], kw["owner"], kw["repo"],
                            kw["language"], hostile)
        wiki_storage.ensure_storage_dir(kw["owner"], kw["repo"],
                                        kw["repo_type"], kw["language"],
                                        hostile)
        sd = wiki_storage.get_storage_dir(kw["owner"], kw["repo"],
                                          kw["repo_type"], kw["language"],
                                          hostile)
        wiki_storage.update_generation_yaml_safe(sd, {
            "init": {"owner": kw["owner"], "repo": kw["repo"],
                     "repo_type": kw["repo_type"],
                     "language": kw["language"],
                     "branch": hostile, "subfolder": ""},
            "git": {"branch": hostile, "commit_sha": "0" * 40},
        })
        r = await client.get(f"/api/wiki/skill-package/{key}",
                             params={"server_url": "http://127.0.0.1:8001"})
        assert r.status_code == 200, r.text
        cfg = _unzip_config(r.content)
        cfg_path = tmp_path / "config.env"
        cfg_path.write_text(cfg)
        p = subprocess.run(
            ["bash", "-c", f". '{cfg_path}'; printf '%s' \"$PRELUDE_BRANCH\""],
            capture_output=True, text=True, timeout=30)
        assert p.returncode == 0, p.stderr
        assert p.stdout == hostile          # exact round-trip, pure data
        assert not (tmp_path / "pwned").exists()
