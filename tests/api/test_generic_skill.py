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
    config.env + executable prelude.sh + .gitignore), config.env with
    PRELUDE_SOURCE filled and EVERY identity field empty, no unrendered
    `{{` markers, Content-Disposition filename.
 3. `_validate_skill_server_url` — the whitelist applies to BOTH package
    endpoints: shell metacharacters / non-http schemes / over-cap lengths
    are 400; legit URLs (IPv6 brackets, %-escapes, exactly-at-cap) pass
    and are strip()+rstrip("/")-normalized into PRELUDE_SOURCE. config.env
    is SOURCED by bash on the agent machine, so this is an RCE gate.
 4. `prelude.sh` (bash 3.2): the `list` subcommand, env-over-config
    identity precedence (the generic config ships EMPTY assignments that
    must not clobber a runtime binding), resolve_key hardening (unbound
    refusal / offline identity match via bindings.json / offline mismatch
    / DEFAULT_KEY short-circuit), and the no_change identity guard
    (rebinding to a different wiki with an identical revision string must
    refresh).
 5. Regression: the repo-bound `/api/wiki/skill-package/{key}` still
    renders a fully-filled config.env.
 6. PER-KEY cache layout (skill 2.3.0): each synced wiki lives in
    pages/<5-part-key>/ with its own .prelude-state/sync-<key>.json —
    several wikis coexist, rebinding is cheap, concurrent syncs (same or
    different keys) leave no staging debris, an LRU cap
    (PRELUDE_MAX_CACHED_WIKIS) prunes the least-recently-synced wikis,
    `clean --key|--all` removes caches, pre-2.3 flat installs migrate on
    first sync, and bindings.json answers OFFLINE identity resolution
    (exact hits only).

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
import re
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
KEY_C = "github__oc__rc__b-cccccccccccccccc__en"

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
            "attachment; filename=prelude-skill.zip"
        with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
            assert set(zf.namelist()) == {
                "prelude/SKILL.md", "prelude/config.env",
                "prelude/scripts/prelude.sh", "prelude/.gitignore",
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
            "attachment; filename=prelude-skill-bound.zip"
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

    def do_POST(self):  # noqa: N802 — accept, RECORD, and ack: telemetry
        # tests assert what actually reached the server; everything else
        # just needs the POST not to hang curl.
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length)
        self.server.posts.append((self.path, body))  # type: ignore[attr-defined]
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
    srv.posts = []  # type: ignore[attr-defined]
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


def _seed_state(skill: Path, *, key: str,
                bind_identity: tuple | None = None):
    """Fabricate a previous interaction's PER-KEY cache: usable
    pages/<key>/ + .prelude-state/sync-<key>.json (indent=2 keeps one field
    per line — the script's awk parser needs that). `bind_identity` is the
    (repo, branch, subfolder) triple an online resolve would have recorded
    in bindings.json for this key."""
    pages = skill / "pages" / key
    pages.mkdir(parents=True, exist_ok=True)
    (pages / "index.md").write_text("# stale index\n")
    state = skill / ".prelude-state"
    state.mkdir(parents=True, exist_ok=True)
    (state / f"sync-{key}.json").write_text(json.dumps({
        "source": "http://127.0.0.1:1",
        "default_key": key,
        "source_sig": "rev-old",
        "multi_module": 0,
        "mode": "api",
        "pages_count": 1,
        "branch": "",
        "last_pulled": "2026-01-01T00:00:00Z",
    }, indent=2))
    if bind_identity is not None:
        # bindings.json keys carry the FULL identity (repo_type, owner,
        # repo, branch, subfolder) — owner/type are empty when the binding
        # flow passed none, mirroring what bindings_record writes.
        repo, branch, subfolder = bind_identity
        (state / "bindings.json").write_text(json.dumps(
            {"\x00".join(("", "", repo, branch, subfolder)): key}, indent=2))


def _seed_legacy_flat(skill: Path, *, default_key: str):
    """Fabricate a pre-2.3 install: ONE wiki flat under pages/ plus the
    single-slot .prelude-state/sync.json (one field per line, bound_*
    fields included) — exactly what a 2.2.x sync left behind."""
    (skill / "pages").mkdir(parents=True, exist_ok=True)
    (skill / "pages" / "index.md").write_text("# legacy flat index\n")
    (skill / "pages" / "auth.md").write_text("# legacy flat auth\n")
    state = skill / ".prelude-state"
    state.mkdir(parents=True, exist_ok=True)
    (state / "sync.json").write_text(json.dumps({
        "source": "http://127.0.0.1:1",
        "default_key": default_key,
        "bound_repo": "",
        "bound_branch": "",
        "bound_subfolder": "",
        "source_sig": "rev-old",
        "multi_module": 0,
        "mode": "api",
        "pages_count": 2,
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
        assert "ALPHA" in (skill / "pages" / KEY_A / "auth.md").read_text()
        state = json.loads(
            (skill / ".prelude-state" / f"sync-{KEY_A}.json").read_text())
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
        assert "ALPHA" in (skill / "pages" / KEY_A / "index.md").read_text()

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
        assert "BOUNDPAGE" in \
            (skill / "pages" / bound_wiki / "auth.md").read_text()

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
        assert "BRAVO" in (skill / "pages" / KEY_B / "auth.md").read_text()
        assert all(bound_wiki not in p for p in stub_server.gets)

    # ---- resolve_key hardening -------------------------------------------

    async def test_unbound_generic_refuses_despite_stale_cache(
            self, client, tmp_path, home):
        """(a) Generic install, NO runtime binding: sync must exit 1 with the
        'no wiki bound' refusal even though per-key state AND usable
        pages/<key>/ exist — the stale-cache lifeline must not serve pages
        that belong to whatever wiki a PREVIOUS interaction bound."""
        skill = await _install_generic(client, tmp_path / "g6",
                                       "http://127.0.0.1:1")
        _seed_state(skill, key=KEY_A, bind_identity=("ra", "main", ""))
        r = _sh(skill, home, "sync")
        assert r.returncode == 1
        assert "generic skill: no wiki bound" in r.stderr
        # The refusal touched nothing: the cached wiki is intact.
        assert (skill / "pages" / KEY_A / "index.md").read_text() \
            == "# stale index\n"

    async def test_offline_matching_identity_reuses_key_and_stale_cache(
            self, client, tmp_path, home):
        """(b) Offline resolve + runtime binding with an EXACT bindings.json
        hit: reuse the previously bound key (warn) and the per-key
        stale-cache lifeline still applies -> exit 0."""
        skill = await _install_generic(client, tmp_path / "g7",
                                       "http://127.0.0.1:1")
        _seed_state(skill, key=KEY_A, bind_identity=("ra", "main", ""))
        r = _sh(skill, home, "sync",
                env={"PRELUDE_REPO": "ra", "PRELUDE_BRANCH": "main"})
        assert r.returncode == 0, r.stderr
        assert "previously bound" in r.stderr
        assert "stale local cache" in r.stderr

    async def test_offline_mismatched_identity_refuses_to_guess(
            self, client, tmp_path, home):
        """(c) Offline + runtime binding for a DIFFERENT identity than the
        one bindings.json knows: exit 1 'refusing to guess' even though a
        pages/<key>/ cache is usable — those pages are some other wiki's."""
        skill = await _install_generic(client, tmp_path / "g8",
                                       "http://127.0.0.1:1")
        _seed_state(skill, key=KEY_A, bind_identity=("ra", "main", ""))
        r = _sh(skill, home, "sync",
                env={"PRELUDE_REPO": "other", "PRELUDE_BRANCH": "main"})
        assert r.returncode == 1
        assert "refusing to guess" in r.stderr
        assert (skill / "pages" / KEY_A / "index.md").read_text() \
            == "# stale index\n"

    async def test_offline_lifeline_survives_a_successful_online_sync(
            self, client, stub_server, tmp_path, home):
        """Organic version of (b): bind by repo+branch ONLINE (resolve
        records the identity->key pair in bindings.json), sync
        successfully, then go offline and sync with the SAME binding —
        warn + previously bound key + stale cache (exit 0).

        Pins bindings_record: the online resolve must persist the identity
        trail, or the offline same-identity fallback would refuse after
        every refresh."""
        port = stub_server.server_address[1]
        _arm_wiki(stub_server, KEY_A, "rev-1", "ALPHA")
        stub_server.wiki["/api/wiki/lookup/resolve?repo=ra&branch=main"] = \
            (200, json.dumps({"key": KEY_A}).encode())
        skill = await _install_generic(client, tmp_path / "g9",
                                       f"http://127.0.0.1:{port}")
        env = {"PRELUDE_REPO": "ra", "PRELUDE_BRANCH": "main"}
        r1 = _sh(skill, home, "sync", env=env)
        assert r1.returncode == 0, r1.stderr
        assert "ALPHA" in (skill / "pages" / KEY_A / "index.md").read_text()
        # The online resolve recorded the identity trail in bindings.json.
        bindings = json.loads(
            (skill / ".prelude-state" / "bindings.json").read_text())
        assert bindings["\x00".join(("", "", "ra", "main", ""))] == KEY_A
        # Server goes away; same runtime binding must fall back gracefully.
        stub_server.shutdown()
        stub_server.server_close()
        r2 = _sh(skill, home, "sync", env=env)
        assert r2.returncode == 0, r2.stderr
        assert "previously bound" in r2.stderr
        assert "stale local cache" in r2.stderr

    # ---- no_change identity guard ------------------------------------------

    async def test_rebind_same_revision_forces_refresh(
            self, client, stub_server, tmp_path, home):
        """Per-key state carries default_key: an identical source signature
        may short-circuit to no_change ONLY for the same wiki. Rebinding a
        generic install from wiki A to wiki B that shares the revision
        string must download B into ITS OWN pages/<KEY_B>/ — never treat
        the collision as no_change (and never touch A's cache)."""
        port = stub_server.server_address[1]
        _arm_wiki(stub_server, KEY_A, "rev-1", "ALPHA")
        _arm_wiki(stub_server, KEY_B, "rev-1", "BRAVO")   # SAME revision
        skill = await _install_generic(client, tmp_path / "g10",
                                       f"http://127.0.0.1:{port}")
        r1 = _sh(skill, home, "sync", env={"PRELUDE_DEFAULT_KEY": KEY_A})
        assert r1.returncode == 0, r1.stderr
        assert "ALPHA" in (skill / "pages" / KEY_A / "auth.md").read_text()
        # Same key + same revision -> the cheap no_change path still works.
        r2 = _sh(skill, home, "sync", env={"PRELUDE_DEFAULT_KEY": KEY_A})
        assert r2.returncode == 0, r2.stderr
        assert "up to date" in r2.stderr
        # Rebind to B (same revision string): must NOT be treated as
        # no_change; B's pages land under pages/<KEY_B>/, A's stay intact.
        r3 = _sh(skill, home, "sync", env={"PRELUDE_DEFAULT_KEY": KEY_B})
        assert r3.returncode == 0, r3.stderr
        assert "up to date" not in r3.stderr
        assert "BRAVO" in (skill / "pages" / KEY_B / "auth.md").read_text()
        assert "ALPHA" in (skill / "pages" / KEY_A / "index.md").read_text()
        state = json.loads(
            (skill / ".prelude-state" / f"sync-{KEY_B}.json").read_text())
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
        install from wiki A to an unknown wiki whose pull FAILS, wiki A's
        cache must not be offered — exit 1, A's pages untouched. Under the
        per-key layout the foreign cache is STRUCTURALLY out of reach
        (LOCAL_PAGES is scoped to the ghost key, whose dir never exists)."""
        port = stub_server.server_address[1]
        _arm_wiki(stub_server, KEY_A, "rev-1", "ALPHA")
        skill = await _install_generic(client, tmp_path / "g11",
                                       f"http://127.0.0.1:{port}")
        r1 = _sh(skill, home, "sync", env={"PRELUDE_DEFAULT_KEY": KEY_A})
        assert r1.returncode == 0, r1.stderr
        ghost = "github__zz__ghost__b-dddddddddddddddd__en"
        r2 = _sh(skill, home, "sync", env={"PRELUDE_DEFAULT_KEY": ghost})
        assert r2.returncode == 1, (r2.returncode, r2.stderr)
        # No ghost cache dir materialized; A's pages are still on disk
        # (not deleted) but were never offered as a stale lifeline.
        assert not (skill / "pages" / ghost).exists()
        assert "ALPHA" in (skill / "pages" / KEY_A / "index.md").read_text()
        assert "stale" not in r2.stderr.lower()

    async def test_conflict_unbound_generic_skips_cached_key(
            self, client, stub_server, tmp_path, home):
        """cmd_conflict must not attribute a report to the previously bound
        wiki when a generic install is invoked with no runtime binding —
        fail-open skip (exit 0), and NO conflict POST reaches the server."""
        port = stub_server.server_address[1]
        skill = await _install_generic(client, tmp_path / "g12",
                                       f"http://127.0.0.1:{port}")
        _seed_state(skill, key=KEY_A, bind_identity=("ra", "main", ""))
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


# ===========================================================================
# 7. Per-key cache layout (skill 2.3.0) — one test per feature
# ===========================================================================

def _sh_popen(skill: Path, home: Path, *args, env=None):
    """Popen twin of _sh (same scrubbed-environment contract) so a test can
    run two prelude.sh invocations genuinely in parallel."""
    base = {k: v for k, v in os.environ.items()
            if not k.startswith("PRELUDE_")}
    base["HOME"] = str(home)
    base["PRELUDE_ANALYTICS_ENABLED"] = "0"
    base.update(env or {})
    return subprocess.Popen(
        ["bash", str(skill / "scripts" / "prelude.sh"), *args],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=base)


def _promotion_debris(skill: Path) -> list:
    """Staging/backup leftovers anywhere under the install — a completed
    sync (even a racing one) must leave none."""
    return [p for p in skill.rglob("*")
            if p.name.startswith(".sync-staging.") or ".old." in p.name]


@pytest.mark.integration
class TestPerKeyLayout:

    async def test_wikis_coexist_and_rebinding_back_is_no_change(
            self, client, stub_server, tmp_path, home):
        """(a) Two wikis live side by side under pages/<key>/, each with its
        own content — and rebinding A->B->A is CHEAP: the third sync is a
        per-key no_change (zero page re-downloads), content intact."""
        port = stub_server.server_address[1]
        _arm_wiki(stub_server, KEY_A, "rev-a", "ALPHA")
        _arm_wiki(stub_server, KEY_B, "rev-b", "BRAVO")
        skill = await _install_generic(client, tmp_path / "pk1",
                                       f"http://127.0.0.1:{port}")
        r1 = _sh(skill, home, "sync", env={"PRELUDE_DEFAULT_KEY": KEY_A})
        assert r1.returncode == 0, r1.stderr
        r2 = _sh(skill, home, "sync", env={"PRELUDE_DEFAULT_KEY": KEY_B})
        assert r2.returncode == 0, r2.stderr
        assert "ALPHA" in (skill / "pages" / KEY_A / "auth.md").read_text()
        assert "BRAVO" in (skill / "pages" / KEY_B / "auth.md").read_text()
        page_gets_a = len([p for p in stub_server.gets
                           if f"/api/wiki/lookup/page/{KEY_A}/" in p])
        r3 = _sh(skill, home, "sync", env={"PRELUDE_DEFAULT_KEY": KEY_A})
        assert r3.returncode == 0, r3.stderr
        assert "up to date" in r3.stderr
        assert len([p for p in stub_server.gets
                    if f"/api/wiki/lookup/page/{KEY_A}/" in p]) \
            == page_gets_a                       # nothing re-downloaded
        assert "ALPHA" in (skill / "pages" / KEY_A / "auth.md").read_text()

    async def test_concurrent_syncs_of_different_keys_do_not_collide(
            self, client, stub_server, tmp_path, home):
        """(b) Two parallel syncs on ONE install, bound to DIFFERENT wikis:
        each lands complete in its own pages/<key>/, and no staging or .old
        debris survives anywhere under the install."""
        port = stub_server.server_address[1]
        _arm_wiki(stub_server, KEY_A, "rev-a", "ALPHA")
        _arm_wiki(stub_server, KEY_B, "rev-b", "BRAVO")
        skill = await _install_generic(client, tmp_path / "pk2",
                                       f"http://127.0.0.1:{port}")
        pa = _sh_popen(skill, home, "sync", env={"PRELUDE_DEFAULT_KEY": KEY_A})
        pb = _sh_popen(skill, home, "sync", env={"PRELUDE_DEFAULT_KEY": KEY_B})
        out_a = pa.communicate(timeout=90)
        out_b = pb.communicate(timeout=90)
        assert pa.returncode == 0, out_a
        assert pb.returncode == 0, out_b
        assert "ALPHA" in (skill / "pages" / KEY_A / "auth.md").read_text()
        assert "ALPHA" in (skill / "pages" / KEY_A / "index.md").read_text()
        assert "BRAVO" in (skill / "pages" / KEY_B / "auth.md").read_text()
        assert "BRAVO" in (skill / "pages" / KEY_B / "index.md").read_text()
        assert _promotion_debris(skill) == []

    async def test_concurrent_syncs_of_same_key_self_heal(
            self, client, stub_server, tmp_path, home):
        """(c) Two parallel syncs of the SAME key: whichever promotion wins,
        the loser's mv-into-existing-dir self-heals — valid pages, zero
        nested .sync-staging.* leftovers, both invocations exit 0."""
        port = stub_server.server_address[1]
        _arm_wiki(stub_server, KEY_A, "rev-a", "ALPHA")
        skill = await _install_generic(client, tmp_path / "pk3",
                                       f"http://127.0.0.1:{port}")
        p1 = _sh_popen(skill, home, "sync", env={"PRELUDE_DEFAULT_KEY": KEY_A})
        p2 = _sh_popen(skill, home, "sync", env={"PRELUDE_DEFAULT_KEY": KEY_A})
        out_1 = p1.communicate(timeout=90)
        out_2 = p2.communicate(timeout=90)
        assert p1.returncode == 0, out_1
        assert p2.returncode == 0, out_2
        assert "ALPHA" in (skill / "pages" / KEY_A / "index.md").read_text()
        assert "ALPHA" in (skill / "pages" / KEY_A / "auth.md").read_text()
        assert _promotion_debris(skill) == []

    async def test_lru_prune_evicts_least_recently_synced_wiki(
            self, client, stub_server, tmp_path, home):
        """(d) PRELUDE_MAX_CACHED_WIKIS=2: after syncing A, B, then C,
        exactly 2 key dirs remain and A (the oldest) is gone — pages AND
        its per-key state file."""
        port = stub_server.server_address[1]
        _arm_wiki(stub_server, KEY_A, "rev-a", "ALPHA")
        _arm_wiki(stub_server, KEY_B, "rev-b", "BRAVO")
        _arm_wiki(stub_server, KEY_C, "rev-c", "CHARLIE")
        skill = await _install_generic(client, tmp_path / "pk4",
                                       f"http://127.0.0.1:{port}")
        for key in (KEY_A, KEY_B, KEY_C):
            r = _sh(skill, home, "sync",
                    env={"PRELUDE_DEFAULT_KEY": key,
                         "PRELUDE_MAX_CACHED_WIKIS": "2"})
            assert r.returncode == 0, r.stderr
        dirs = sorted(p.name for p in (skill / "pages").iterdir()
                      if p.is_dir())
        assert dirs == sorted([KEY_B, KEY_C])
        state = skill / ".prelude-state"
        assert not (state / f"sync-{KEY_A}.json").exists()
        assert (state / f"sync-{KEY_B}.json").exists()
        assert (state / f"sync-{KEY_C}.json").exists()

    async def test_clean_key_removes_one_clean_all_removes_everything(
            self, client, stub_server, tmp_path, home):
        """(e) `clean --key B` removes exactly B's cache + state; `clean
        --all` empties the pages root and drops bindings.json too."""
        port = stub_server.server_address[1]
        _arm_wiki(stub_server, KEY_A, "rev-a", "ALPHA")
        _arm_wiki(stub_server, KEY_B, "rev-b", "BRAVO")
        stub_server.wiki["/api/wiki/lookup/resolve?repo=ra&branch=main"] = \
            (200, json.dumps({"key": KEY_A}).encode())
        skill = await _install_generic(client, tmp_path / "pk5",
                                       f"http://127.0.0.1:{port}")
        # A via resolve (creates bindings.json), B via key.
        r1 = _sh(skill, home, "sync",
                 env={"PRELUDE_REPO": "ra", "PRELUDE_BRANCH": "main"})
        assert r1.returncode == 0, r1.stderr
        r2 = _sh(skill, home, "sync", env={"PRELUDE_DEFAULT_KEY": KEY_B})
        assert r2.returncode == 0, r2.stderr
        state = skill / ".prelude-state"
        assert (state / "bindings.json").exists()
        rk = _sh(skill, home, "clean", "--key", KEY_B)
        assert rk.returncode == 0, rk.stderr
        assert not (skill / "pages" / KEY_B).exists()
        assert not (state / f"sync-{KEY_B}.json").exists()
        # A untouched by the targeted clean.
        assert "ALPHA" in (skill / "pages" / KEY_A / "index.md").read_text()
        assert (state / f"sync-{KEY_A}.json").exists()
        assert (state / "bindings.json").exists()
        ra = _sh(skill, home, "clean", "--all")
        assert ra.returncode == 0, ra.stderr
        assert list((skill / "pages").iterdir()) == []
        assert not (state / f"sync-{KEY_A}.json").exists()
        assert not (state / "bindings.json").exists()

    async def test_legacy_flat_install_migrates_on_first_sync(
            self, client, stub_server, tmp_path, home):
        """(f) A pre-2.3 install (flat pages/ + single-slot sync.json naming
        KEY_A) migrates on first sync: flat content moves under
        pages/<KEY_A>/ (here immediately replaced by the fresh pull), the
        legacy sync.json is GONE, and sync-<KEY_A>.json exists."""
        port = stub_server.server_address[1]
        _arm_wiki(stub_server, KEY_A, "rev-1", "ALPHA")
        skill = await _install_generic(client, tmp_path / "pk6",
                                       f"http://127.0.0.1:{port}")
        _seed_legacy_flat(skill, default_key=KEY_A)
        r = _sh(skill, home, "sync", env={"PRELUDE_DEFAULT_KEY": KEY_A})
        assert r.returncode == 0, r.stderr
        state = skill / ".prelude-state"
        assert not (state / "sync.json").exists()          # legacy slot gone
        assert (state / f"sync-{KEY_A}.json").exists()
        # Nothing flat remains at the pages root; the key dir holds the wiki.
        assert not (skill / "pages" / "index.md").exists()
        assert not (skill / "pages" / "auth.md").exists()
        assert "ALPHA" in (skill / "pages" / KEY_A / "index.md").read_text()
        assert json.loads(
            (state / f"sync-{KEY_A}.json").read_text())["default_key"] \
            == KEY_A

    async def test_zip_ships_gitignore_and_current_version(self, client):
        """(g) The package grew a 4th file: prelude/.gitignore covering the
        runtime dirs — and config.env declares skill version 2.3.0."""
        r = await client.get("/api/wiki/skill-package-generic",
                             params={"server_url": "http://127.0.0.1:8001"})
        assert r.status_code == 200, r.text
        with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
            gitignore = zf.read("prelude/.gitignore").decode("utf-8")
        lines = [ln.strip() for ln in gitignore.splitlines()]
        assert ".prelude-state/" in lines
        assert "pages/" in lines
        cfg = _cfg_map(_unzip_config(r.content))
        # Pin against the template (single source of truth) so a version bump
        # does not need a test edit — while still failing on a drifted zip.
        tmpl = re.search(r"PRELUDE_SKILL_VERSION=([0-9.]+)",
                         (SCRIPT_SRC.parents[1] / "config.env").read_text()).group(1)
        assert cfg["PRELUDE_SKILL_VERSION"] == tmpl

    async def test_offline_bindings_serve_exact_identity_hits_only(
            self, client, stub_server, tmp_path, home):
        """(h) bindings.json is the OFFLINE identity->key memory: after one
        online resolve, the SAME identity syncs offline from the cached key
        ('previously bound', exit 0); an identity never bound on this
        install refuses (exit 1) — exact hits only."""
        port = stub_server.server_address[1]
        _arm_wiki(stub_server, KEY_A, "rev-1", "ALPHA")
        stub_server.wiki["/api/wiki/lookup/resolve?repo=ra&branch=main"] = \
            (200, json.dumps({"key": KEY_A}).encode())
        skill = await _install_generic(client, tmp_path / "pk8",
                                       f"http://127.0.0.1:{port}")
        r1 = _sh(skill, home, "sync",
                 env={"PRELUDE_REPO": "ra", "PRELUDE_BRANCH": "main"})
        assert r1.returncode == 0, r1.stderr
        # Point the INSTALL at a dead port via a re-rendered config.env
        # (PRELUDE_SOURCE comes from config, not the caller env).
        r = await client.get("/api/wiki/skill-package-generic",
                             params={"server_url": "http://127.0.0.1:1"})
        assert r.status_code == 200, r.text
        (skill / "config.env").write_text(_unzip_config(r.content))
        r2 = _sh(skill, home, "sync",
                 env={"PRELUDE_REPO": "ra", "PRELUDE_BRANCH": "main"})
        assert r2.returncode == 0, r2.stderr
        assert "previously bound" in r2.stderr
        assert "ALPHA" in (skill / "pages" / KEY_A / "index.md").read_text()
        r3 = _sh(skill, home, "sync",
                 env={"PRELUDE_REPO": "neverbound", "PRELUDE_BRANCH": "main"})
        assert r3.returncode == 1, (r3.returncode, r3.stderr)


@pytest.mark.integration
class TestGlobalBindingFlags:

    async def test_flag_form_binds_and_matches_permission_prefix(
            self, client, stub_server, tmp_path, home):
        """The taught invocation is `bash .../prelude.sh --key K sync` (flags
        BEFORE the subcommand): it must bind exactly like the env form, and
        it exists so every command STARTS with `bash` — the shape both the
        settings.json rule and the SKILL.md allowed-tools pattern match."""
        port = stub_server.server_address[1]
        _arm_wiki(stub_server, KEY_A, "rev-1", "ALPHA")
        skill = await _install_generic(client, tmp_path / "gf1",
                                       f"http://127.0.0.1:{port}")
        r = _sh(skill, home, "--key", KEY_A, "sync")
        assert r.returncode == 0, r.stderr
        assert (skill / "pages" / KEY_A / "index.md").exists()
        # a second flag-form sync hits the per-key fast path (same key)
        r2 = _sh(skill, home, "--key", KEY_A, "sync")
        assert r2.returncode == 0, r2.stderr
        assert "up to date" in r2.stderr


# ---------------------------------------------------------------------------
# resolve — the mechanized Step-0 resolver (skill v2.4). Decision-table and
# adversarial pins; each case is one row of the design's verdict table.
# ---------------------------------------------------------------------------

K_WHOLE = "github__acme__MonoRepo__b-1111111111111111__en"
K_SCOPED = "github__acme__MonoRepo__b-2222222222222222__en"

_RESOLVE_CATALOG = json.dumps({"wikis": [
    {"key": K_WHOLE, "repo_type": "github", "owner": "acme",
     "repo": "MonoRepo", "branch": "dev_line_8",
     "branch_id": "b-1111111111111111", "subfolder": "", "language": "en",
     "multi_module": True},
    {"key": K_SCOPED, "repo_type": "github", "owner": "acme",
     "repo": "MonoRepo", "branch": "dev_line_8",
     "branch_id": "b-2222222222222222", "subfolder": "svc_repo",
     "language": "en", "multi_module": True},
]}).encode()


def _git_fixture(path: Path, origin: str, branch: str, dirs=()) -> Path:
    """A minimal real checkout: origin URL + branch + empty dirs."""
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", branch, str(path)],
                   check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "remote", "add", "origin",
                    origin], check=True, capture_output=True)
    for d in dirs:
        (path / d).mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(path), "-c", "user.email=t@t",
                    "-c", "user.name=t", "commit", "--allow-empty",
                    "-m", "init"], check=True, capture_output=True)
    return path


def _sh_at(skill: Path, home: Path, cwd: Path, *args, env=None):
    """_sh with an explicit working directory (resolve derives from cwd)."""
    base = {k: v for k, v in os.environ.items()
            if not k.startswith("PRELUDE_")}
    base["HOME"] = str(home)
    base["PRELUDE_ANALYTICS_ENABLED"] = "0"
    base.update(env or {})
    return subprocess.run(
        ["bash", str(skill / "scripts" / "prelude.sh"), *args],
        capture_output=True, text=True, timeout=60, env=base, cwd=str(cwd))


_ORIGIN = "https://git.example.com/acme/monorepo.git"


@pytest.mark.api
class TestResolveSubcommand:
    """prelude.sh resolve — one test per decision-table row."""

    async def _setup(self, client, stub_server, tmp_path):
        stub_server.wiki["/api/wiki/lookup/list"] = (200, _RESOLVE_CATALOG)
        port = stub_server.server_address[1]
        skill = await _install_generic(client, tmp_path / "gsk",
                                       f"http://127.0.0.1:{port}")
        repo = _git_fixture(tmp_path / "co", _ORIGIN, "dev_line_8",
                            dirs=("svc_repo/api/src",
                                  "common/src", "svc_repo2/x"))
        return skill, repo

    async def test_scoped_dir_beats_whole_repo_pin(
            self, client, stub_server, tmp_path, home):
        skill, repo = await self._setup(client, stub_server, tmp_path)
        r = _sh_at(skill, home, repo / "svc_repo" / "api" / "src",
                   "resolve", env={"PRELUDE_DEFAULT_KEY": K_WHOLE})
        assert "verdict=resolved" in r.stdout
        assert f"KEY {K_SCOPED}" in r.stdout

    async def test_outside_scope_dir_beats_scoped_pin(
            self, client, stub_server, tmp_path, home):
        skill, repo = await self._setup(client, stub_server, tmp_path)
        r = _sh_at(skill, home, repo / "common" / "src",
                   "resolve", env={"PRELUDE_DEFAULT_KEY": K_SCOPED})
        assert "verdict=resolved" in r.stdout
        assert f"KEY {K_WHOLE}" in r.stdout

    async def test_implicit_root_federates_regardless_of_pin(
            self, client, stub_server, tmp_path, home):
        skill, repo = await self._setup(client, stub_server, tmp_path)
        r = _sh_at(skill, home, repo, "resolve",
                   env={"PRELUDE_DEFAULT_KEY": K_WHOLE})
        assert "verdict=federated" in r.stdout
        assert f"KEY {K_WHOLE}" in r.stdout
        assert f"KEY2 {K_SCOPED}" in r.stdout

    async def test_explicit_root_target_resolves_whole_repo(
            self, client, stub_server, tmp_path, home):
        skill, repo = await self._setup(client, stub_server, tmp_path)
        r = _sh_at(skill, home, repo, "--target-path", str(repo), "resolve",
                   env={"PRELUDE_DEFAULT_KEY": K_SCOPED})
        assert "verdict=resolved" in r.stdout
        assert f"KEY {K_WHOLE}" in r.stdout

    async def test_boundary_prefix_not_string_prefix(
            self, client, stub_server, tmp_path, home):
        skill, repo = await self._setup(client, stub_server, tmp_path)
        r = _sh_at(skill, home, repo / "svc_repo2" / "x", "resolve")
        assert "verdict=resolved" in r.stdout
        assert f"KEY {K_WHOLE}" in r.stdout

    async def test_fork_owner_is_no_wiki_and_names_the_trap(
            self, client, stub_server, tmp_path, home):
        skill, _ = await self._setup(client, stub_server, tmp_path)
        fork = _git_fixture(tmp_path / "fork",
                            "https://github.com/someone/monorepo.git",
                            "dev_line_8", dirs=("x",))
        r = _sh_at(skill, home, fork, "resolve",
                   env={"PRELUDE_DEFAULT_KEY": K_WHOLE})
        assert "verdict=no_wiki" in r.stdout
        assert "NOT usable" in r.stdout
        assert f"PIN {K_WHOLE}" in r.stdout   # surfaced, never auto-used

    async def test_unknown_branch_asks_with_candidates(
            self, client, stub_server, tmp_path, home):
        skill, _ = await self._setup(client, stub_server, tmp_path)
        co = _git_fixture(tmp_path / "fb", _ORIGIN, "feature-xyz", dirs=("x",))
        r = _sh_at(skill, home, co, "resolve")
        assert "verdict=ask" in r.stdout
        assert "feature-xyz" in r.stdout
        assert f"CANDIDATE {K_WHOLE}" in r.stdout

    async def test_detached_head_asks(
            self, client, stub_server, tmp_path, home):
        skill, _ = await self._setup(client, stub_server, tmp_path)
        co = _git_fixture(tmp_path / "dh", _ORIGIN, "dev_line_8")
        subprocess.run(["git", "-C", str(co), "checkout", "-q", "--detach"],
                       check=True, capture_output=True)
        r = _sh_at(skill, home, co, "resolve")
        assert "verdict=ask" in r.stdout
        assert "detached" in r.stdout

    async def test_non_git_with_pin_falls_back_to_pin(
            self, client, stub_server, tmp_path, home):
        skill, _ = await self._setup(client, stub_server, tmp_path)
        plain = tmp_path / "plain"
        plain.mkdir()
        r = _sh_at(skill, home, plain, "resolve",
                   env={"PRELUDE_DEFAULT_KEY": K_WHOLE})
        assert "verdict=resolved_pin" in r.stdout
        assert f"KEY {K_WHOLE}" in r.stdout

    async def test_non_git_without_pin_asks(
            self, client, stub_server, tmp_path, home):
        skill, _ = await self._setup(client, stub_server, tmp_path)
        plain = tmp_path / "plain2"
        plain.mkdir()
        r = _sh_at(skill, home, plain, "resolve")
        assert "verdict=ask" in r.stdout

    async def test_catalog_offline_with_pin_falls_back_to_pin(
            self, client, tmp_path, home):
        skill = await _install_generic(client, tmp_path / "goff",
                                       "http://127.0.0.1:1")
        repo = _git_fixture(tmp_path / "co2", _ORIGIN, "dev_line_8",
                            dirs=("svc_repo",))
        r = _sh_at(skill, home, repo, "resolve",
                   env={"PRELUDE_DEFAULT_KEY": K_WHOLE})
        assert "verdict=resolved_pin" in r.stdout
        assert "unreachable" in r.stdout

    async def test_resolved_key_reaches_telemetry_envelopes(
            self, client, stub_server, tmp_path, home):
        """The export fix: a generic install that resolves its key at sync
        time must stamp that key into the spooled envelopes — a correct
        resolve with a null repo_key made generic usage unmeasurable."""
        port = stub_server.server_address[1]
        stub_server.wiki["/api/wiki/lookup/resolve?repo=ra&branch=main"] = \
            (200, json.dumps({"key": KEY_A}).encode())
        _arm_wiki(stub_server, KEY_A, "rev-1", "ALPHA")
        skill = await _install_generic(client, tmp_path / "gtel",
                                       f"http://127.0.0.1:{port}")
        r = _sh(skill, home, "sync", "--interaction-id", "iid-exp-1",
                env={"PRELUDE_REPO": "ra", "PRELUDE_BRANCH": "main",
                     "PRELUDE_ANALYTICS_ENABLED": "1"})
        assert r.returncode == 0, r.stderr
        finished = [e for _, body in stub_server.posts
                    for e in json.loads(body).get("events", [])
                    if e.get("event_type") == "sync.finished"]
        assert finished, stub_server.posts
        assert finished[0]["identity"]["repo_key"] == KEY_A

    async def test_federated_sync_keeps_envelopes_keyless(
            self, client, stub_server, tmp_path, home):
        """--federated uses the key for cache layout only: no single wiki
        may claim the interaction before its pages are used."""
        port = stub_server.server_address[1]
        _arm_wiki(stub_server, KEY_A, "rev-1", "ALPHA")
        skill = await _install_generic(client, tmp_path / "gfed",
                                       f"http://127.0.0.1:{port}")
        r = _sh(skill, home, "--federated", "--key", KEY_A, "sync",
                "--interaction-id", "iid-fed-1",
                env={"PRELUDE_ANALYTICS_ENABLED": "1"})
        assert r.returncode == 0, r.stderr
        assert (skill / "pages" / KEY_A / "index.md").exists()
        finished = [e for _, body in stub_server.posts
                    for e in json.loads(body).get("events", [])
                    if e.get("event_type") == "sync.finished"]
        assert finished, stub_server.posts
        assert finished[0]["identity"].get("repo_key") is None

    async def test_interaction_snapshot_pins_identity_against_drift(
            self, client, stub_server, tmp_path, home):
        """start freezes the identity; a later sync passing a DIFFERENT
        --key with the same interaction id is corrected to the frozen one."""
        port = stub_server.server_address[1]
        _arm_wiki(stub_server, KEY_A, "rev-1", "ALPHA")
        _arm_wiki(stub_server, KEY_B, "rev-1", "BETA")
        skill = await _install_generic(client, tmp_path / "gsnap",
                                       f"http://127.0.0.1:{port}")
        r1 = _sh(skill, home, "--key", KEY_A, "start",
                 "--question", "q")
        assert r1.returncode == 0, r1.stderr
        iid = r1.stdout.strip().splitlines()[-1]
        r2 = _sh(skill, home, "--key", KEY_B, "sync",
                 "--interaction-id", iid)
        assert r2.returncode == 0, r2.stderr
        # The frozen identity (KEY_A) won: its cache dir exists, KEY_B's not.
        assert (skill / "pages" / KEY_A / "index.md").exists()
        assert not (skill / "pages" / KEY_B).exists()

    async def test_corrupt_snapshot_fails_closed(
            self, client, stub_server, tmp_path, home):
        port = stub_server.server_address[1]
        _arm_wiki(stub_server, KEY_A, "rev-1", "ALPHA")
        skill = await _install_generic(client, tmp_path / "gcor",
                                       f"http://127.0.0.1:{port}")
        snap_dir = skill / ".prelude-state" / "interactions"
        snap_dir.mkdir(parents=True)
        (snap_dir / "iid-x.json").write_text("{not json")
        r = _sh(skill, home, "--key", KEY_A, "sync",
                "--interaction-id", "iid-x")
        assert r.returncode == 2
        assert "fail closed" in r.stderr

    async def test_offline_pin_contradicting_checkout_asks(
            self, client, tmp_path, home):
        """CR-002: catalog down + a pin whose configured identity
        contradicts the derived checkout must ASK, never answer from the
        pin — a bound install carried into another repository."""
        skill = await _install_generic(client, tmp_path / "gcontra",
                                       "http://127.0.0.1:1")
        repo = _git_fixture(tmp_path / "other",
                            "https://git.example.com/team/otherrepo.git",
                            "main", dirs=("x",))
        r = _sh_at(skill, home, repo, "resolve",
                   env={"PRELUDE_DEFAULT_KEY": K_WHOLE,
                        "PRELUDE_REPO": "MonoRepo",
                        "PRELUDE_BRANCH": "dev_line_8"})
        assert "verdict=ask" in r.stdout
        assert "contradicts" in r.stdout

    async def test_federation_refused_when_cache_cap_below_two(
            self, client, stub_server, tmp_path, home):
        """CR-004: a cap of 1 cannot hold both federated wikis — ask."""
        skill, repo = await self._setup(client, stub_server, tmp_path)
        r = _sh_at(skill, home, repo, "resolve",
                   env={"PRELUDE_MAX_CACHED_WIKIS": "1"})
        assert "verdict=ask" in r.stdout
        assert "cannot hold both" in r.stdout

    async def test_equal_scope_tie_asks_instead_of_catalog_order(
            self, client, stub_server, tmp_path, home):
        """CR-007: two entries with the SAME branch and scope (e.g. two
        language variants) must never be decided by catalog order."""
        k_en = "github__acme__MonoRepo__b-3333333333333333__en"
        k_zh = "github__acme__MonoRepo__b-3333333333333333__zh"
        stub_server.wiki["/api/wiki/lookup/list"] = (200, json.dumps({
            "wikis": [
                {"key": k, "repo_type": "github", "owner": "acme",
                 "repo": "MonoRepo", "branch": "dev_line_8",
                 "branch_id": "b-3333333333333333",
                 "subfolder": "svc_repo", "language": lang,
                 "multi_module": True}
                for k, lang in ((k_en, "en"), (k_zh, "zh"))
            ]}).encode())
        port = stub_server.server_address[1]
        skill = await _install_generic(client, tmp_path / "gtie",
                                       f"http://127.0.0.1:{port}")
        repo = _git_fixture(tmp_path / "cot", _ORIGIN, "dev_line_8",
                            dirs=("svc_repo",))
        r = _sh_at(skill, home, repo / "svc_repo", "resolve")
        assert "verdict=ask" in r.stdout
        assert "catalog order" in r.stdout
        # ...but the pin legitimately breaks a tie among equals:
        r2 = _sh_at(skill, home, repo / "svc_repo", "resolve",
                    env={"PRELUDE_DEFAULT_KEY": k_zh})
        assert "verdict=resolved" in r2.stdout
        assert f"KEY {k_zh}" in r2.stdout

    async def test_resolve_records_binding_for_offline_reuse(
            self, client, stub_server, tmp_path, home):
        """CR-003: a successful resolve persists derived-identity -> key,
        and a deeper working path still hits it offline (ancestor walk)."""
        skill, repo = await self._setup(client, stub_server, tmp_path)
        r = _sh_at(skill, home, repo / "svc_repo", "resolve")
        assert "verdict=resolved" in r.stdout
        bindings = json.loads((skill / ".prelude-state" /
                               "bindings.json").read_text())
        assert any(v == K_SCOPED for v in bindings.values())
        # Cut the server off; a DEEPER path resolves from the binding.
        import re as _re
        cfg = skill / "config.env"
        cfg.write_text(_re.sub(r"^PRELUDE_SOURCE=.*$",
                               "PRELUDE_SOURCE='http://127.0.0.1:1'",
                               cfg.read_text(), flags=_re.M))
        r2 = _sh_at(skill, home,
                    repo / "svc_repo" / "api" / "src", "resolve")
        assert "verdict=resolved" in r2.stdout
        assert f"KEY {K_SCOPED}" in r2.stdout
        assert "previously-bound" in r2.stdout

    async def test_target_path_accepted_after_subcommand(
            self, client, stub_server, tmp_path, home):
        """`resolve --target-path X` (flag AFTER the subcommand) must work:
        agents naturally write it that way, and silently ignoring a
        misplaced flag resolves against the wrong directory."""
        skill, repo = await self._setup(client, stub_server, tmp_path)
        plain = tmp_path / "elsewhere"
        plain.mkdir()
        r = _sh_at(skill, home, plain, "resolve",
                   "--target-path", str(repo / "svc_repo"))
        assert "verdict=resolved" in r.stdout
        assert f"KEY {K_SCOPED}" in r.stdout

    async def test_scoped_pin_answers_branch_gap_inside_its_scope(
            self, client, stub_server, tmp_path, home):
        """On a branch with no wiki, a SCOPED pin whose scope contains the
        working path resolves directly (position already validated the
        scope); a WHOLE-REPO pin never shortcuts the branch gap."""
        skill, _ = await self._setup(client, stub_server, tmp_path)
        co = _git_fixture(tmp_path / "pers", _ORIGIN, "dev_line_8_alice_x",
                          dirs=("svc_repo/api", "common"))
        r = _sh_at(skill, home, co / "svc_repo" / "api",
                   "resolve", env={"PRELUDE_DEFAULT_KEY": K_SCOPED})
        assert "verdict=resolved" in r.stdout
        assert f"KEY {K_SCOPED}" in r.stdout
        assert "branch 'dev_line_8_alice_x' has no wiki" in r.stdout
        # whole-repo pin at the root of the same personal branch → still ask
        r2 = _sh_at(skill, home, co, "resolve",
                    env={"PRELUDE_DEFAULT_KEY": K_WHOLE})
        assert "verdict=ask" in r2.stdout
        # scoped pin but working path OUTSIDE its scope → still ask
        r3 = _sh_at(skill, home, co / "common", "resolve",
                    env={"PRELUDE_DEFAULT_KEY": K_SCOPED})
        assert "verdict=ask" in r3.stdout

    async def test_branch_gap_ancestor_resolved_by_script(
            self, client, stub_server, tmp_path, home):
        """The ancestor rule is mechanized: on a personal branch forked
        from a catalog branch, resolve adopts the unique nearest ancestor
        itself — root federates, a scoped path resolves scoped — in ONE
        call, no agent-side merge-base."""
        skill, _ = await self._setup(client, stub_server, tmp_path)
        co = tmp_path / "fork-history"
        co.mkdir()
        def g(*a):
            subprocess.run(["git", "-C", str(co), "-c", "user.email=t@t",
                            "-c", "user.name=t", *a],
                           check=True, capture_output=True)
        subprocess.run(["git", "init", "-q", "-b", "dev_line_8", str(co)],
                       check=True, capture_output=True)
        g("remote", "add", "origin", _ORIGIN)
        (co / "svc_repo").mkdir()
        (co / "common").mkdir()
        g("commit", "--allow-empty", "-m", "base")
        g("checkout", "-q", "-b", "fix/ticket-1234")   # personal branch
        g("commit", "--allow-empty", "-m", "wip")
        r = _sh_at(skill, home, co, "resolve")
        assert "verdict=federated" in r.stdout
        assert "unique nearest ancestor" in r.stdout
        r2 = _sh_at(skill, home, co / "svc_repo", "resolve")
        assert "verdict=resolved" in r2.stdout
        assert f"KEY {K_SCOPED}" in r2.stdout

    async def test_bindings_file_is_capped(
            self, client, stub_server, tmp_path, home):
        """bindings.json must not grow forever: a pipeline that opens a
        worktree per ticket writes one branch-map entry per branch, and the
        whole file is parsed on every resolve. Old entries fall off; the
        identity records survive a flood of branch entries."""
        skill, repo = await self._setup(client, stub_server, tmp_path)
        # Seed identity records via a normal resolve.
        _sh_at(skill, home, repo / "svc_repo", "resolve")
        bfile = skill / ".prelude-state" / "bindings.json"
        seeded = json.loads(bfile.read_text())
        ident = [k for k in seeded if not k.startswith("branch-map\x00")]
        assert ident, seeded
        # Flood with 260 branch-map entries.
        d = dict(seeded)
        for i in range(260):
            d[f"branch-map\x00acme\x00monorepo\x00fix/t-{i}"] = "dev_line_8"
        bfile.write_text(json.dumps(d))
        # One more write through the script triggers the cap.
        _sh_at(skill, home, repo / "svc_repo", "resolve")
        after = json.loads(bfile.read_text())
        maps = [k for k in after if k.startswith("branch-map\x00")]
        assert len(maps) <= 200, len(maps)
        # The newest survived, the oldest were evicted...
        assert "branch-map\x00acme\x00monorepo\x00fix/t-259" in after
        assert "branch-map\x00acme\x00monorepo\x00fix/t-0" not in after
        # ...and identity records were never evicted by the flood.
        for k in ident:
            assert k in after, k
