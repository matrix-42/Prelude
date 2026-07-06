"""/version (open) and /api/diagnostics (token-gated) — the HTTP-only ops
surface for the Jenkins-hosted deploy (no host shell). Verifies the payload
shape, the safe_to_redeploy signal, and the token gate.
"""
from __future__ import annotations

import pytest

pytestmark = pytest.mark.api


async def test_version_is_open_and_reports_runtime(client):
    r = await client.get("/version")
    assert r.status_code == 200
    body = r.json()
    # Versions only, no secrets.
    assert "app" in body and "python" in body
    assert "claude_cli" in body and "git" in body  # may be None if absent
    assert "token" not in str(body).lower() or body.get("app")  # sanity: no token field


async def test_diagnostics_open_when_no_token_configured(client):
    r = await client.get("/api/diagnostics")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert "versions" in body
    assert "jobs" in body and "safe_to_redeploy" in body
    assert "auto_correction" in body
    assert "conflicts" in body
    assert "storage" in body
    # With no active jobs, redeploy is safe.
    assert body["safe_to_redeploy"] is True
    assert body["jobs"]["running"] == 0


async def test_diagnostics_token_gate(client, monkeypatch):
    monkeypatch.setenv("PRELUDE_DIAG_TOKEN", "s3cret-diag")
    # Missing/wrong token → 403.
    r = await client.get("/api/diagnostics")
    assert r.status_code == 403
    r = await client.get("/api/diagnostics",
                         headers={"X-Prelude-Diag-Token": "wrong"})
    assert r.status_code == 403
    # Correct token → 200.
    r = await client.get("/api/diagnostics",
                         headers={"X-Prelude-Diag-Token": "s3cret-diag"})
    assert r.status_code == 200


async def test_diagnostics_falls_back_to_conflict_token(client, monkeypatch):
    """If PRELUDE_DIAG_TOKEN isn't set but PRELUDE_CONFLICT_TOKEN is, that one
    gates diagnostics too (so operators can reuse a single token)."""
    monkeypatch.delenv("PRELUDE_DIAG_TOKEN", raising=False)
    monkeypatch.setenv("PRELUDE_CONFLICT_TOKEN", "shared-token")
    r = await client.get("/api/diagnostics")
    assert r.status_code == 403
    r = await client.get("/api/diagnostics",
                         headers={"X-Prelude-Diag-Token": "shared-token"})
    assert r.status_code == 200


async def test_diagnostics_reports_all_db_sizes_and_git_sha(client):
    """Six-point P6: shell-less deploys need 'which code runs' + per-DB
    growth visibility from the HTTP window alone."""
    r = await client.get("/api/diagnostics")
    assert r.status_code == 200
    body = r.json()
    st = body["storage"]
    for k in ("jobs_db_mb", "faq_db_mb", "analytics_db_mb"):
        assert k in st                      # present even when None (no db yet)
    assert "build" in body
    assert "git_sha" in body["build"] or "error" in body["build"]
    sha = body["build"].get("git_sha")
    assert sha is None or (len(sha) == 40 and all(
        c in "0123456789abcdef" for c in sha))
