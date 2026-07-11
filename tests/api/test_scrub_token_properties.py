"""Property-based tests for wiki_fetch._scrub_token — token-leak defense.

`_scrub_token` strips any literal or URL-encoded copy of an access token
from a message before it is logged or re-raised. Its contract: a realistic
token embedded in a message must not survive in the output, in either form,
while messages that never contained the token are returned untouched.
"""
from __future__ import annotations

from urllib.parse import quote

import pytest
from hypothesis import given, settings, strategies as st

from api.wiki_fetch import _scrub_token

pytestmark = pytest.mark.unit

settings.register_profile("scrub_token", max_examples=300, deadline=None)
settings.load_profile("scrub_token")
BOUNDED = settings(max_examples=300, deadline=None)

# Realistic tokens: alphanumeric, length >= 6. This deliberately excludes the
# degenerate case where the token is a substring of the redaction marker
# "***TOKEN***" (its only alnum run is "TOKEN", 5 chars) — see the edge note
# in test_marker_substring_token_is_the_known_edge below.
_tok_alpha = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_"
tokens = st.text(alphabet=_tok_alpha, min_size=6, max_size=40)
messages = st.text(max_size=200)


# ── Totality ─────────────────────────────────────────────────────────────

@BOUNDED
@given(messages, st.one_of(st.none(), st.text(max_size=40)))
def test_total(msg, tok):
    assert isinstance(_scrub_token(msg, tok), str)


# ── No token to strip ⇒ message untouched ───────────────────────────────

@BOUNDED
@given(messages)
def test_empty_token_passthrough(msg):
    assert _scrub_token(msg, None) == msg
    assert _scrub_token(msg, "") == msg


# ── A realistic token is redacted in both literal and URL-encoded form ──────

@BOUNDED
@given(messages, tokens)
def test_literal_token_redacted(msg, tok):
    leaked = f"{msg} https://x@host/{tok}/repo.git"
    out = _scrub_token(leaked, tok)
    assert tok not in out


@BOUNDED
@given(messages, tokens)
def test_url_encoded_token_redacted(msg, tok):
    enc = quote(tok, safe="")
    leaked = f"{msg} https://oauth2:{enc}@host/repo.git"
    out = _scrub_token(leaked, tok)
    assert tok not in out
    assert enc not in out


# ── A message that never held the token is returned unchanged ───────────────

@BOUNDED
@given(messages, tokens)
def test_absent_token_no_change(msg, tok):
    if tok not in msg and quote(tok, safe="") not in msg:
        assert _scrub_token(msg, tok) == msg


# ── Documented edge: the marker itself contains "TOKEN" ─────────────────────

def test_marker_substring_token_is_the_known_edge():
    """Two documented quirks when the token is a substring of the redaction
    marker '***TOKEN***' (e.g. the literal 'TOKEN'):
      1. "TOKEN" still appears in the output — via the marker itself.
      2. For a token with no URL-special chars, quote(token) == token, so the
         second (URL-encoded) replace runs over the already-redacted text and
         re-marks the 'TOKEN' inside the first marker → nested markers.
    Real access tokens are long random strings (never a marker substring), so
    neither is a practical leak. This test pins the ACTUAL behavior so any
    future change to the marker or the double-replace is a conscious choice."""
    out = _scrub_token("secret is TOKEN here", "TOKEN")
    assert out == "secret is ******TOKEN****** here"
    assert "TOKEN" in out  # survives only via the marker, by construction
