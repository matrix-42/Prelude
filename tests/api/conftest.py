"""Shared pytest fixtures for API-layer tests.

Provides:
- `_isolate_env`     — autouse: tmp SQLite path, fixed timezone, redirected
                       wiki storage root, scrubbed Claude env vars.
- `_block_network`   — autouse: real outbound TCP raises. ASGI in-process
                       calls bypass sockets, so tests aren't affected.
- `_stub_llm`        — autouse: replaces `api.wiki_llm.call_llm` with a fake
                       that raises by default; tests opt in via the
                       `llm_stub` fixture to install canned responses.
- `app`              — the FastAPI app instance (from `api.api`).
- `client`           — `httpx.AsyncClient` wired to the app via ASGITransport.
- `db_path`          — tmp SQLite path (for `[LATER]` job-store tests).
- `tmp_wiki_root`    — tmp directory used as the `~/.prelude` root.
"""
from __future__ import annotations

import os
import socket
import sys
from pathlib import Path
from typing import Callable

import pytest

# Make `import api.X` work regardless of cwd.
ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


# ---------------------------------------------------------------------------
# Environment isolation (autouse)
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _isolate_env(monkeypatch, tmp_path):
    """Scrub real config and redirect persistence to tmp dirs."""
    monkeypatch.setenv("PRELUDE_DB_PATH", str(tmp_path / "jobs.db"))
    # Analytics telemetry gets its own isolated DB (analytics_store.py) so
    # tests never write to the real ~/.prelude/analytics.db.
    monkeypatch.setenv("PRELUDE_ANALYTICS_DB_PATH", str(tmp_path / "analytics.db"))
    # Same isolation for the FAQ store — without this, any endpoint that
    # falls back to the default path (e.g. /api/home/feed) READS the
    # developer's real ~/.prelude/faq.db during tests (U16 find). The tmp
    # file does not exist, so faq_db_exists() is False unless a test seeds it.
    monkeypatch.setenv("PRELUDE_FAQ_DB_PATH", str(tmp_path / "faq.db"))
    monkeypatch.setenv("PRELUDE_TIMEZONE", "UTC")
    # The single-instance flock holds a module-global fd for the process
    # lifetime; that leaks across tests in one pytest process. Disable it for
    # the suite — it has dedicated coverage in test_single_instance.py.
    monkeypatch.setenv("PRELUDE_DISABLE_SINGLE_INSTANCE", "1")
    # Avoid leaking real auth into tests.
    monkeypatch.delenv("PRELUDE_AUTH_MODE", raising=False)
    monkeypatch.delenv("PRELUDE_AUTH_CODE", raising=False)

    # Redirect wiki_storage.get_prelude_root() at import time so generated
    # pages, manifests, and round caches land under tmp_path/.prelude.
    fake_root = tmp_path / ".prelude"
    fake_root.mkdir(parents=True, exist_ok=True)

    try:
        from api import wiki_storage  # type: ignore
    except Exception:
        wiki_storage = None  # noqa
    if wiki_storage is not None:
        monkeypatch.setattr(wiki_storage, "get_prelude_root",
                            lambda: str(fake_root))

    # wiki_guidance has its own root resolver — redirect it the same way.
    try:
        from api import wiki_guidance  # type: ignore
        from pathlib import Path as _Path
        monkeypatch.setattr(
            wiki_guidance, "guidance_root",
            lambda: _Path(str(fake_root / "guidance")),
        )
    except Exception:
        pass

    yield


@pytest.fixture
def tmp_wiki_root(tmp_path) -> Path:
    """The directory that is acting as `~/.prelude` for this test."""
    return tmp_path / ".prelude"


@pytest.fixture
def db_path(tmp_path) -> Path:
    return tmp_path / "jobs.db"


# ---------------------------------------------------------------------------
# Network blocking (autouse)
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _block_network(monkeypatch):
    """Hard-block real outbound IP traffic. ASGI httpx calls are not sockets."""
    real_socket = socket.socket
    AF_INET = socket.AF_INET
    AF_INET6 = socket.AF_INET6

    def guarded(family=AF_INET, *args, **kwargs):
        if family in (AF_INET, AF_INET6):
            raise RuntimeError(
                "Tests must not open real network sockets. "
                "Stub the outbound call (LLM, HTTP API, etc.) instead."
            )
        return real_socket(family, *args, **kwargs)

    monkeypatch.setattr(socket, "socket", guarded)
    yield


# ---------------------------------------------------------------------------
# LLM stub (autouse)
# ---------------------------------------------------------------------------

class LLMStub:
    """Controller for `api.wiki_llm.call_llm` during a single test.

    Default behavior is to raise — a test that hits the LLM accidentally
    fails loudly. Arm responses with `set_response(...)` or `set_responses([...])`,
    or have it raise a specific error with `raise_on_call(exc)`.

    Recorded calls are available via `.calls` for assertions.
    """

    def __init__(self):
        self.calls: list[dict] = []
        self._responses: list = []
        self._exc: BaseException | None = None
        self._sleep_s: float = 0.0

    def set_response(self, text: str) -> None:
        self._responses = [text]
        self._exc = None

    def set_responses(self, texts: list[str]) -> None:
        self._responses = list(texts)
        self._exc = None

    def raise_on_call(self, exc: BaseException) -> None:
        self._exc = exc

    def sleep_before_return(self, seconds: float) -> None:
        """Used by cancel tests — let the caller `task.cancel()` mid-flight."""
        self._sleep_s = seconds

    async def __call__(self, provider, model, prompt, cwd=None, effort=None) -> str:
        import asyncio
        self.calls.append({
            "provider": provider, "model": model,
            "prompt_len": len(prompt or ""),
            "cwd": cwd, "effort": effort,
        })
        if self._sleep_s:
            await asyncio.sleep(self._sleep_s)
        if self._exc is not None:
            raise self._exc
        if not self._responses:
            raise RuntimeError(
                "LLM stub was called but no canned response was armed. "
                "Use the `llm_stub` fixture and call set_response(...) "
                "before triggering generation."
            )
        if len(self._responses) == 1:
            return self._responses[0]
        return self._responses.pop(0)


@pytest.fixture
def llm_stub(monkeypatch) -> LLMStub:
    """Install the LLM stub and return its controller for arming."""
    stub = LLMStub()
    try:
        from api import wiki_llm  # type: ignore
    except Exception as e:
        pytest.skip(f"api.wiki_llm not importable: {e}")
    monkeypatch.setattr(wiki_llm, "call_llm", stub)
    return stub


@pytest.fixture(autouse=True)
def _disarmed_llm(monkeypatch, request):
    """If a test forgets the `llm_stub` fixture, any LLM call raises loudly.

    The explicit `llm_stub` fixture overrides this with a controllable stub.
    Tests that want the REAL `call_llm` (e.g. subprocess-cancel coverage that
    stubs at the `subprocess.Popen` boundary) opt out via
    `@pytest.mark.real_llm`. The `subprocess.Popen` autouse stub still
    prevents the real `claude` binary from being spawned.
    """
    if "real_llm" in request.keywords:
        yield
        return

    async def explode(*_a, **_kw):
        raise RuntimeError(
            "Test triggered api.wiki_llm.call_llm without using the "
            "`llm_stub` fixture. Real LLM calls are forbidden in tests."
        )
    try:
        from api import wiki_llm  # type: ignore
        monkeypatch.setattr(wiki_llm, "call_llm", explode)
    except Exception:
        pass
    yield


# ---------------------------------------------------------------------------
# FastAPI app + httpx client
# ---------------------------------------------------------------------------

@pytest.fixture
def app():
    """The live FastAPI app, with isolated env applied via the autouse fixtures.

    `api.api.app` is a module-level singleton, so `app.state.store` and other
    cached state from prior tests must be cleared — otherwise the next test
    inherits a JobStore pointing at the previous test's tmp_path (which has
    been deleted).
    """
    # Import inside the fixture so monkeypatch'd env is applied before module load.
    from api.api import app as _app  # type: ignore
    for attr in ("store", "executor", "scheduler", "analytics_store"):
        if hasattr(_app.state, attr):
            delattr(_app.state, attr)
    return _app


@pytest.fixture
async def client(app):
    """Async HTTP client wired to the in-process app.

    Uses httpx ASGITransport — no real socket is opened, so `_block_network`
    is harmless here.
    """
    import httpx
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport,
                                 base_url="http://testserver") as c:
        yield c


@pytest.fixture(autouse=True)
def _no_token_probe_network(monkeypatch):
    """Token-expiry probes must never touch the network from unit tests
    (danger zone D4 hermeticity). Tests that exercise the probe helper
    explicitly delenv this."""
    monkeypatch.setenv("PRELUDE_TOKEN_PROBE_DISABLED", "1")
    # Same hermeticity rule for the rate-limit reset probe (header-primary
    # retry_at source): rate-limit classification paths in wiki_llm would
    # otherwise fire a real /v1/messages probe from unit tests.
    monkeypatch.setenv("PRELUDE_RESET_PROBE_DISABLED", "1")
