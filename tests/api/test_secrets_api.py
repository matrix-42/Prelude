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
        # Contract (danger zone D3): `stored` keeps its meaning; the
        # response is a SUPERSET now (expiry-state fields added).
        assert body["stored"] is False
        assert body["state"] == "unknown"
        assert set(body) >= {"stored", "expires_at", "days_left", "state"}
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
        put_body = put_resp.json()
        assert put_body["stored"] is True
        assert put_body["recovery_status"] == "skipped_no_wiki"  # no wiki seeded here
        # PUT response must not echo the raw token.
        assert TOKEN_VALUE not in put_resp.text

        # GET reflects the stored state.
        get_resp = await client.get(
            "/api/secrets/token", params={"repo_key": REPO_KEY},
        )
        assert get_resp.status_code == 200
        assert get_resp.json()["stored"] is True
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
        assert get_resp2.json()["stored"] is False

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
# GET siblings + /api/secrets/attention (token-expiry design, S7 read surface)
# ---------------------------------------------------------------------------

async def test_get_lists_siblings_of_same_repo_only(lifespan_client, monkeypatch):
    """`siblings` on GET = other wikis of the SAME repo holding a token,
    never the queried key itself and never a different repo."""
    monkeypatch.setenv("PRELUDE_SECRET_KEY", Fernet.generate_key().decode())
    key_main = make_repo_key("local", "alice", "myrepo", "en", "main")
    key_dev = make_repo_key("local", "alice", "myrepo", "en", "dev")
    key_other = make_repo_key("local", "alice", "otherrepo", "en", "main")
    gen = lifespan_client()
    async for ctx in gen:
        client = ctx["client"]
        for k in (key_main, key_dev, key_other):
            r = await client.put("/api/secrets/token",
                                 json={"repo_key": k, "token": TOKEN_VALUE})
            assert r.status_code == 200
        r = await client.get("/api/secrets/token",
                             params={"repo_key": key_main})
        body = r.json()
        assert body["siblings"] == [key_dev]
        # Siblings are reported even when the queried key stores nothing
        # (fresh branch onboard while an older branch holds the token).
        key_fresh = make_repo_key("local", "alice", "myrepo", "en", "feat-x")
        r2 = await client.get("/api/secrets/token",
                              params={"repo_key": key_fresh})
        body2 = r2.json()
        assert body2["stored"] is False
        assert sorted(body2["siblings"]) == sorted([key_main, key_dev])
        break


async def test_attention_endpoint_reports_expiring_and_claude(
    lifespan_client, monkeypatch,
):
    """/api/secrets/attention: expiring/expired git tokens surface with
    repo_key + state; ok/unknown ones do not. Claude row appears without
    the fingerprint and with an age_days clock."""
    from datetime import date, datetime, timedelta, timezone
    monkeypatch.setenv("PRELUDE_SECRET_KEY", Fernet.generate_key().decode())
    key_soon = make_repo_key("local", "alice", "soonrepo", "en", "main")
    key_dead = make_repo_key("local", "alice", "deadrepo", "en", "main")
    key_fine = make_repo_key("local", "alice", "finerepo", "en", "main")
    gen = lifespan_client()
    async for ctx in gen:
        client, app = ctx["client"], ctx["app"]
        store = app.state.store
        for k in (key_soon, key_dead, key_fine):
            r = await client.put("/api/secrets/token",
                                 json={"repo_key": k, "token": TOKEN_VALUE})
            assert r.status_code == 200
        today = datetime.now(timezone.utc).date()   # match _token_state math
        await store.set_secret_probe_meta(
            key_soon, "token", expires_at=(today + timedelta(days=5)).isoformat(),
            verified_at="2026-01-01T00:00:00+00:00", probe_error=None)
        await store.set_secret_probe_meta(
            key_dead, "token", expires_at=(today - timedelta(days=2)).isoformat(),
            verified_at="2026-01-01T00:00:00+00:00", probe_error=None)
        await store.set_secret_probe_meta(
            key_fine, "token", expires_at=(today + timedelta(days=90)).isoformat(),
            verified_at="2026-01-01T00:00:00+00:00", probe_error=None)
        first_seen = "2026-07-01T00:00:00+00:00"
        await store.record_claude_token_probe("fp123", "valid", None, first_seen)

        r = await client.get("/api/secrets/attention")
        assert r.status_code == 200
        body = r.json()
        by_key = {g["repo_key"]: g for g in body["git_tokens"]}
        assert by_key[key_soon]["state"] == "expiring"
        assert by_key[key_dead]["state"] == "expired"
        assert key_fine not in by_key           # ok → not attention-worthy
        assert body["warn_days"] >= 1
        ct = body["claude_token"]
        assert ct["last_state"] == "valid"
        assert "fingerprint" not in ct
        assert ct["age_days"] == (today - date(2026, 7, 1)).days
        # The raw token value never leaks through the attention feed.
        assert TOKEN_VALUE not in r.text
        break


# ---------------------------------------------------------------------------
# Token replacement resets probe metadata (THE top dual-review finding).
# ---------------------------------------------------------------------------

async def test_put_new_token_resets_stale_expiry_metadata(
    lifespan_client, monkeypatch,
):
    """Replacing an EXPIRED token must not inherit the old token's expiry.

    Before the fix, the replacement row kept expires_at/auth_fail_count from
    the dead credential, so the UI showed a permanently false 'expired' state
    when the PUT-time probe couldn't verify the new token. The write itself
    now resets the metadata (`_PUT_SECRET_SQL`), so with the probe disabled
    (conftest autouse sets PRELUDE_TOKEN_PROBE_DISABLED=1) the state must
    degrade to 'unknown' — never 'expired'."""
    from datetime import datetime, timedelta, timezone
    monkeypatch.setenv("PRELUDE_SECRET_KEY", Fernet.generate_key().decode())
    gen = lifespan_client()
    async for ctx in gen:
        client, app = ctx["client"], ctx["app"]
        store = app.state.store

        # Seed: a stored token probed as EXPIRED, plus a failing-auth counter.
        r = await client.put("/api/secrets/token",
                             json={"repo_key": REPO_KEY, "token": TOKEN_VALUE})
        assert r.status_code == 200
        today = datetime.now(timezone.utc).date()
        assert await store.set_secret_probe_meta(
            REPO_KEY, "token",
            expires_at=(today - timedelta(days=3)).isoformat(),
            verified_at="2026-01-01T00:00:00+00:00", probe_error=None)
        assert await store.record_secret_auth_result(
            REPO_KEY, "token", failed=True) == 1

        pre = (await client.get("/api/secrets/token",
                                params={"repo_key": REPO_KEY})).json()
        assert pre["state"] == "expired"           # precondition proven
        assert pre["auth_fail_count"] == 1

        # Replace the token. Probe disabled → no re-verification happens,
        # so what the API reports IS what the write left behind.
        new_token = "ghp_aBrandNewReplacementToken_43"
        r2 = await client.put("/api/secrets/token",
                              json={"repo_key": REPO_KEY, "token": new_token})
        assert r2.status_code == 200
        assert r2.json()["state"] == "unknown"     # PUT response reflects reset

        after = (await client.get("/api/secrets/token",
                                  params={"repo_key": REPO_KEY})).json()
        assert after["stored"] is True
        assert after["state"] == "unknown", (
            "replacement token inherited the dead token's metadata: "
            f"{after}"
        )
        assert after["expires_at"] is None
        assert after["days_left"] is None
        assert after["auth_fail_count"] == 0
        break


# ---------------------------------------------------------------------------
# _token_state precedence (pure function): expired > auth_failing > expiring
# > ok > unknown.
# ---------------------------------------------------------------------------

def _days_from_today(days: int) -> str:
    from datetime import datetime, timedelta, timezone
    return (datetime.now(timezone.utc).date() + timedelta(days=days)).isoformat()


def test_token_state_auth_failing_beats_ok_and_expiring():
    from api.api import _token_state
    # Future expiry that would be 'ok' — consecutive AUTH failures win.
    st = _token_state({"expires_at": _days_from_today(90),
                       "verified_at": None, "probe_error": None,
                       "auth_fail_count": 2})
    assert st["state"] == "auth_failing"
    assert st["auth_fail_count"] == 2
    assert st["days_left"] is not None      # expiry math still reported
    # Near-future expiry that would be 'expiring' — auth_failing still wins.
    st2 = _token_state({"expires_at": _days_from_today(3),
                        "auth_fail_count": 1})
    assert st2["state"] == "auth_failing"


def test_token_state_expired_beats_auth_failing():
    from api.api import _token_state
    st = _token_state({"expires_at": _days_from_today(-2),
                       "auth_fail_count": 5})
    assert st["state"] == "expired"          # probed expiry is more specific
    assert st["auth_fail_count"] == 5        # count still surfaced


def test_token_state_auth_failing_without_any_expiry():
    from api.api import _token_state
    st = _token_state({"expires_at": None, "auth_fail_count": 1})
    assert st["state"] == "auth_failing"
    assert st["days_left"] is None


def test_token_state_day_zero_is_expired():
    """GitLab tokens are already invalid ON expires_at, and a GitHub
    timestamp dated today dies within hours — day zero is EXPIRED (red),
    not expiring (provider-diff review / codex boundary finding)."""
    from api.api import _token_state
    st = _token_state({"expires_at": _days_from_today(0),
                       "auth_fail_count": 0})
    assert st["state"] == "expired"
    assert st["days_left"] == 0
    # Day one is still 'expiring' amber.
    st1 = _token_state({"expires_at": _days_from_today(1),
                        "auth_fail_count": 0})
    assert st1["state"] == "expiring"
    assert st1["days_left"] == 1


def test_token_state_zero_failures_stays_unknown():
    from api.api import _token_state
    st = _token_state({"expires_at": None, "auth_fail_count": 0})
    assert st["state"] == "unknown"
    st_none = _token_state(None)
    assert st_none["state"] == "unknown"
    assert st_none["auth_fail_count"] == 0


async def test_attention_endpoint_reports_auth_failing(
    lifespan_client, monkeypatch,
):
    """/api/secrets/attention includes 'auth_failing' rows — a dead token on
    a provider whose expiry can't be probed still lights the stats panel."""
    monkeypatch.setenv("PRELUDE_SECRET_KEY", Fernet.generate_key().decode())
    key_failing = make_repo_key("local", "alice", "failrepo", "en", "main")
    key_fine = make_repo_key("local", "alice", "finerepo", "en", "main")
    gen = lifespan_client()
    async for ctx in gen:
        client, app = ctx["client"], ctx["app"]
        store = app.state.store
        for k in (key_failing, key_fine):
            r = await client.put("/api/secrets/token",
                                 json={"repo_key": k, "token": TOKEN_VALUE})
            assert r.status_code == 200
        await store.record_secret_auth_result(key_failing, "token", failed=True)
        await store.record_secret_auth_result(key_failing, "token", failed=True)

        r = await client.get("/api/secrets/attention")
        assert r.status_code == 200
        by_key = {g["repo_key"]: g for g in r.json()["git_tokens"]}
        assert by_key[key_failing]["state"] == "auth_failing"
        assert by_key[key_failing]["auth_fail_count"] == 2
        assert key_fine not in by_key       # unknown → not attention-worthy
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
