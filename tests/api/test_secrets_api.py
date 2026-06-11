"""HTTP-layer tests for `GET/PUT/DELETE /api/secrets/token` (Phase 2 / T1).

Contract:
- `GET /api/secrets/token?repo_key=...` always returns `{"stored": bool}`;
  the raw token is NEVER in any response body.
- `PUT /api/secrets/token` 503 when no PRELUDE_SECRET_KEY is configured;
  200 + {stored: true} after a valid key is configured.
- `DELETE /api/secrets/token?repo_key=...` removes the row; subsequent GET
  reports stored=false. Idempotent (second DELETE returns deleted=false).
"""
from __future__ import annotations

import json

import pytest
from cryptography.fernet import Fernet

from api.job_model import make_repo_key


pytestmark = pytest.mark.api


# Phase 4 E (no backward compat): all secrets-API repo_keys are the
# 5-part branch-aware shape. The endpoints reject 4-part with 400.
REPO_KEY = make_repo_key("local", "alice", "myrepo", "en", "main")
TOKEN_VALUE = "ghp_aSecretFakeTokenForTestsOnly_42"


@pytest.fixture
def lifespan_client(monkeypatch):
    """ASGI client wrapped in the FastAPI lifespan so app.state.store exists
    (the /api/secrets/* handlers call _get_store())."""
    import httpx
    import api.job_executor as je
    monkeypatch.setattr(je, "DEQUEUE_IDLE_SLEEP_SECONDS", 0.02)

    from api.api import app
    transport = httpx.ASGITransport(app=app)

    async def _gen():
        async with httpx.AsyncClient(transport=transport,
                                     base_url="http://testserver") as c:
            async with app.router.lifespan_context(app):
                yield {"client": c, "app": app}

    return _gen


# ---------------------------------------------------------------------------
# GET — always returns {stored: bool}, never the raw token.
# ---------------------------------------------------------------------------

async def test_get_stored_false_before_put(lifespan_client, monkeypatch):
    monkeypatch.setenv("PRELUDE_SECRET_KEY", Fernet.generate_key().decode())
    gen = lifespan_client()
    async for ctx in gen:
        client = ctx["client"]
        r = await client.get("/api/secrets/token",
                             params={"repo_key": REPO_KEY})
        assert r.status_code == 200
        body = r.json()
        assert body == {"stored": False}
        # Hard property: raw token never appears in the response body.
        assert TOKEN_VALUE not in r.text
        break


async def test_put_then_get_then_delete_roundtrip(lifespan_client, monkeypatch):
    monkeypatch.setenv("PRELUDE_SECRET_KEY", Fernet.generate_key().decode())
    gen = lifespan_client()
    async for ctx in gen:
        client = ctx["client"]

        # PUT
        put_resp = await client.put(
            "/api/secrets/token",
            json={"repo_key": REPO_KEY, "token": TOKEN_VALUE},
        )
        assert put_resp.status_code == 200
        assert put_resp.json() == {"stored": True}
        # PUT response must not echo the raw token.
        assert TOKEN_VALUE not in put_resp.text

        # GET reflects the stored state.
        get_resp = await client.get(
            "/api/secrets/token", params={"repo_key": REPO_KEY},
        )
        assert get_resp.status_code == 200
        assert get_resp.json() == {"stored": True}
        assert TOKEN_VALUE not in get_resp.text

        # DELETE removes it.
        del_resp = await client.delete(
            "/api/secrets/token", params={"repo_key": REPO_KEY},
        )
        assert del_resp.status_code == 200
        assert del_resp.json() == {"deleted": True}

        # GET reflects the removal.
        get_resp2 = await client.get(
            "/api/secrets/token", params={"repo_key": REPO_KEY},
        )
        assert get_resp2.json() == {"stored": False}

        # DELETE is idempotent — second call says deleted=False.
        del_resp2 = await client.delete(
            "/api/secrets/token", params={"repo_key": REPO_KEY},
        )
        assert del_resp2.status_code == 200
        assert del_resp2.json() == {"deleted": False}
        break


# ---------------------------------------------------------------------------
# PUT — 503 when no key configured (fail-closed)
# ---------------------------------------------------------------------------

async def test_put_returns_503_when_no_key(lifespan_client, monkeypatch):
    monkeypatch.delenv("PRELUDE_SECRET_KEY", raising=False)
    monkeypatch.delenv("PRELUDE_SECRET_KEY_FILE", raising=False)
    monkeypatch.setenv("PRELUDE_TEST_DISABLE_SECRET_AUTOGEN", "1")
    gen = lifespan_client()
    async for ctx in gen:
        client = ctx["client"]
        resp = await client.put(
            "/api/secrets/token",
            json={"repo_key": REPO_KEY, "token": TOKEN_VALUE},
        )
        assert resp.status_code == 503
        body = resp.json()
        # Detail message should hint at how to fix.
        assert "PRELUDE_SECRET_KEY" in json.dumps(body)
        # And the token MUST NOT appear in the error response either.
        assert TOKEN_VALUE not in resp.text
        break


async def test_put_with_empty_token_rejected(lifespan_client, monkeypatch):
    monkeypatch.setenv("PRELUDE_SECRET_KEY", Fernet.generate_key().decode())
    gen = lifespan_client()
    async for ctx in gen:
        client = ctx["client"]
        resp = await client.put(
            "/api/secrets/token",
            json={"repo_key": REPO_KEY, "token": ""},
        )
        # Endpoint validates 'token is required'.
        assert resp.status_code == 400
        break


# ---------------------------------------------------------------------------
# DB-row sanity: only ciphertext lands in `repo_secrets`.
# ---------------------------------------------------------------------------

async def test_put_persists_ciphertext_not_plaintext(
    lifespan_client, monkeypatch,
):
    monkeypatch.setenv("PRELUDE_SECRET_KEY", Fernet.generate_key().decode())
    gen = lifespan_client()
    async for ctx in gen:
        client = ctx["client"]
        app = ctx["app"]

        await client.put(
            "/api/secrets/token",
            json={"repo_key": REPO_KEY, "token": TOKEN_VALUE},
        )

        store = app.state.store
        ct = await store.get_secret_ct(REPO_KEY, "token")
        assert ct is not None
        # The plaintext token bytes MUST NOT appear inside the row.
        assert TOKEN_VALUE.encode("utf-8") not in ct
        # Decrypt path round-trips back to the original.
        from api import secret_store
        assert secret_store.decrypt(ct) == TOKEN_VALUE
        break
