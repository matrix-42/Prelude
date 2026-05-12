"""Smoke tests proving the test harness itself is wired correctly.

If these fail, fixtures (app/client/llm_stub/_block_network) are broken —
fix them before debugging any other test.
"""
from __future__ import annotations

import pytest

pytestmark = pytest.mark.api


async def test_health_endpoint(client):
    resp = await client.get("/health")
    assert resp.status_code == 200


async def test_lang_config_endpoint(client):
    resp = await client.get("/lang/config")
    assert resp.status_code == 200
    body = resp.json()
    assert isinstance(body, dict)


async def test_block_network_actually_blocks():
    """Real outbound TCP must raise — proves _block_network autouse is active."""
    import socket
    with pytest.raises(RuntimeError, match="must not open real network"):
        socket.socket(socket.AF_INET, socket.SOCK_STREAM)


async def test_disarmed_llm_raises_when_unarmed():
    """Calling wiki_llm.call_llm without arming the stub must raise."""
    from api import wiki_llm
    with pytest.raises(RuntimeError, match="without using the `llm_stub`"):
        await wiki_llm.call_llm("claude-code-subscription", "sonnet", "hi")


async def test_llm_stub_returns_canned_response(llm_stub):
    from api import wiki_llm
    llm_stub.set_response("canned output")
    out = await wiki_llm.call_llm("claude-code-subscription", "sonnet", "x")
    assert out == "canned output"
    assert len(llm_stub.calls) == 1
    assert llm_stub.calls[0]["provider"] == "claude-code-subscription"
