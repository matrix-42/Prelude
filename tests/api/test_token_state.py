"""Unit tests for _token_state — the token-badge state derivation.

Pure read-side logic (danger zone D9). Precedence:
    expired > auth_failing > expiring > ok > unknown
with a UTC day boundary (day 0 = expired) and a configurable warn window.
Both poles of every axis: absent vs present metadata, each side of the
expired/expiring/ok boundaries, and auth-fail interaction with each state.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from api.api import _token_state, TOKEN_WARN_DAYS

pytestmark = pytest.mark.unit


def _meta(days=None, auth_fail=0, exp_raw=None):
    m: dict = {}
    if days is not None:
        m["expires_at"] = (
            datetime.now(timezone.utc).date() + timedelta(days=days)
        ).isoformat()
    if exp_raw is not None:
        m["expires_at"] = exp_raw
    if auth_fail:
        m["auth_fail_count"] = auth_fail
    return m


# ── absent metadata degrades to 'unknown' (both poles of "have meta") ────────

def test_none_meta_is_unknown():
    s = _token_state(None)
    assert s["state"] == "unknown"
    assert s["days_left"] is None
    assert s["auth_fail_count"] == 0


def test_empty_meta_is_unknown():
    assert _token_state({})["state"] == "unknown"


# ── expired boundary (day 0 is expired, not expiring) ───────────────────────

def test_day_zero_is_expired():
    assert _token_state(_meta(days=0))["state"] == "expired"


def test_past_expiry_is_expired():
    s = _token_state(_meta(days=-5))
    assert s["state"] == "expired"
    assert s["days_left"] == -5


# ── expiring window (1 .. TOKEN_WARN_DAYS inclusive) ────────────────────────

def test_within_window_is_expiring():
    s = _token_state(_meta(days=3))
    assert s["state"] == "expiring"
    assert s["days_left"] == 3


def test_warn_boundary_is_expiring():
    assert _token_state(_meta(days=TOKEN_WARN_DAYS))["state"] == "expiring"


def test_just_beyond_window_is_ok():
    s = _token_state(_meta(days=TOKEN_WARN_DAYS + 1))
    assert s["state"] == "ok"


def test_far_future_is_ok():
    assert _token_state(_meta(days=365))["state"] == "ok"


# ── auth_failing precedence (both poles of auth_fail_count) ──────────────────

def test_auth_fail_alone_is_auth_failing():
    assert _token_state(_meta(auth_fail=2))["state"] == "auth_failing"


def test_auth_fail_overrides_expiring():
    assert _token_state(_meta(days=3, auth_fail=1))["state"] == "auth_failing"


def test_auth_fail_overrides_ok():
    assert _token_state(_meta(days=100, auth_fail=1))["state"] == "auth_failing"


def test_expired_beats_auth_fail():
    # A probed expiry is more specific than a dead-credential inference.
    assert _token_state(_meta(days=-1, auth_fail=5))["state"] == "expired"


def test_zero_auth_fail_does_not_promote():
    assert _token_state(_meta(days=100, auth_fail=0))["state"] == "ok"


# ── malformed expiry ────────────────────────────────────────────────────────

def test_malformed_expiry_is_unknown():
    assert _token_state({"expires_at": "not-a-date"})["state"] == "unknown"


def test_malformed_expiry_still_flags_auth_fail():
    # Unparseable expiry → unknown, then auth_fail promotes to auth_failing.
    s = _token_state({"expires_at": "garbage", "auth_fail_count": 1})
    assert s["state"] == "auth_failing"


# ── passthrough fields preserved ────────────────────────────────────────────

def test_metadata_fields_passthrough():
    s = _token_state({
        "expires_at": _meta(days=3)["expires_at"],
        "verified_at": "2026-01-01T00:00:00+00:00",
        "probe_error": None,
        "auth_fail_count": 0,
    })
    assert s["verified_at"] == "2026-01-01T00:00:00+00:00"
    assert s["expires_at"] is not None
