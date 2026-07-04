"""API exposure contract (single-ingress S0, docs/SINGLE_INGRESS_IMPL.md).

Two guarantees, CI-pinned:
1. COMPLETENESS — every runtime route is classified in docs/API_EXPOSURE.md.
   Adding an endpoint without classifying its exposure fails this test.
2. GATES — every route classified diag-token actually rejects
   unauthenticated requests; the analytics intake is open-but-validated
   (422 on garbage, never an auth error).
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.api

DOC = Path(__file__).resolve().parents[2] / "docs" / "API_EXPOSURE.md"


def _doc_rows():
    rows = {}
    for line in DOC.read_text().splitlines():
        m = re.match(r"\|\s*(GET|POST|PUT|DELETE|PATCH)\s*\|\s*`([^`]+)`\s*\|\s*([^|]+)\|", line)
        if m:
            rows[(m.group(1), m.group(2))] = m.group(3).strip()
    return rows


def test_every_runtime_route_is_classified():
    from api.api import app
    doc = _doc_rows()
    missing = []
    for r in app.routes:
        for meth in sorted(getattr(r, "methods", []) or []):
            if meth in ("HEAD", "OPTIONS"):
                continue
            if (meth, r.path) not in doc:
                missing.append(f"{meth} {r.path}")
    assert not missing, (
        "Routes missing from docs/API_EXPOSURE.md (classify their exposure "
        f"before shipping): {missing}")


async def test_diag_token_routes_reject_unauthenticated(client, monkeypatch):
    monkeypatch.setenv("PRELUDE_DIAG_TOKEN", "sekrit")
    doc = _doc_rows()
    gated = [(m, p) for (m, p), c in doc.items()
             if c.startswith("diag-token") and m == "GET"]
    assert len(gated) >= 15                       # stats(11)+diag+audit+conflicts(3)
    failures = []
    for meth, path in gated:
        concrete = (path.replace("{key}", "github__o__r__b-deadbeef__en")
                        .replace("{repo_key}", "github__o__r__b-deadbeef__en")
                        .replace("{interaction_id}", "itx-1"))
        r = await client.get(concrete)
        if r.status_code not in (401, 403):
            failures.append(f"{meth} {concrete} -> {r.status_code}")
        r2 = await client.get(concrete,
                              headers={"X-Prelude-Diag-Token": "wrong"})
        if r2.status_code not in (401, 403):
            failures.append(f"{meth} {concrete} (wrong token) -> {r2.status_code}")
    assert not failures, failures


async def test_analytics_intake_is_open_but_validated(client):
    r = await client.post("/api/analytics/interactions/start", json={})
    assert r.status_code == 422                   # validated, NOT auth-gated


def test_rate_limit_key_trusts_xff_only_from_loopback():
    """Single-ingress S3 (codex anti-spoofing): behind the co-located Next
    proxy all socket peers are loopback → key on the first XFF hop; a
    DIRECT client cannot choose its own key by forging the header."""
    from api.api import _client_ip_for_rate_limit

    class Req:
        def __init__(self, peer, xff=None):
            class C: host = peer
            self.client = C()
            self.headers = {"x-forwarded-for": xff} if xff else {}

    # LAST hop = what the trusted proxy appended (the real client); forged
    # prepended entries cannot select the key.
    assert _client_ip_for_rate_limit(
        Req("127.0.0.1", "forged1, forged2, 10.0.0.9")) == "10.0.0.9"
    assert _client_ip_for_rate_limit(Req("127.0.0.1", "8.8.8.8")) == "8.8.8.8"
    assert _client_ip_for_rate_limit(Req("127.0.0.1")) == "127.0.0.1"
    assert _client_ip_for_rate_limit(Req("203.0.113.7", "9.9.9.9")) == "203.0.113.7"
    assert _client_ip_for_rate_limit(Req("::1", "8.8.8.8")) == "8.8.8.8"
