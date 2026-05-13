"""Tests for `staggered_cron_for_key` from api.job_store.

Verifies that the function produces:
- stable (deterministic) results for the same key,
- well-distributed results across different keys,
- output constrained to the configured time window,
- correctly formatted cron strings.
"""
from __future__ import annotations

import re

import pytest

from api.job_store import staggered_cron_for_key


pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# Determinism
# ---------------------------------------------------------------------------

def test_deterministic_same_key_same_cron():
    """Calling with the same key twice always produces the same cron string."""
    key = "local/alice/myrepo/en"
    first = staggered_cron_for_key(key)
    second = staggered_cron_for_key(key)
    assert first == second


# ---------------------------------------------------------------------------
# Distribution across keys
# ---------------------------------------------------------------------------

def test_different_keys_different_crons():
    """10 different repo keys should each produce a distinct cron string."""
    keys = [f"local/alice/repo{i}/en" for i in range(10)]
    crons = [staggered_cron_for_key(k) for k in keys]
    # All 10 should be unique (hash collisions possible in principle, but
    # with MD5 over 240-minute window the probability is negligible for 10 keys).
    assert len(set(crons)) == 10


# ---------------------------------------------------------------------------
# Window constraint
# ---------------------------------------------------------------------------

def test_within_window():
    """Every cron must fall within [window_start_hour, window_start_hour + window_minutes/60)."""
    window_start = 1
    window_minutes = 240  # 1am–5am
    window_end_total_minute = window_start * 60 + window_minutes  # 300

    for i in range(50):
        key = f"local/user{i}/repo{i}/en"
        cron = staggered_cron_for_key(
            key,
            window_start_hour=window_start,
            window_minutes=window_minutes,
        )
        # Parse "m h * * *"
        parts = cron.split()
        minute = int(parts[0])
        hour = int(parts[1])
        total_minute = hour * 60 + minute
        assert window_start * 60 <= total_minute < window_end_total_minute, (
            f"key={key!r} cron={cron!r} total_minute={total_minute} "
            f"not in [{window_start * 60}, {window_end_total_minute})"
        )


# ---------------------------------------------------------------------------
# Format
# ---------------------------------------------------------------------------

def test_valid_cron_format():
    """Result must match 'm h * * *' with m in 0–59 and h in 0–23."""
    _CRON_RE = re.compile(r"^(\d{1,2}) (\d{1,2}) \* \* \*$")
    for i in range(20):
        key = f"local/org/project{i}/en"
        cron = staggered_cron_for_key(key)
        m = _CRON_RE.match(cron)
        assert m, f"cron {cron!r} does not match expected format 'm h * * *'"
        minute = int(m.group(1))
        hour = int(m.group(2))
        assert 0 <= minute <= 59, f"minute {minute} out of range in {cron!r}"
        assert 0 <= hour <= 23, f"hour {hour} out of range in {cron!r}"


# ---------------------------------------------------------------------------
# Custom window
# ---------------------------------------------------------------------------

def test_custom_window():
    """window_start_hour=0, window_minutes=60 produces crons only in hour 0."""
    for i in range(30):
        key = f"local/test/repo{i}/en"
        cron = staggered_cron_for_key(key, window_start_hour=0, window_minutes=60)
        parts = cron.split()
        hour = int(parts[1])
        minute = int(parts[0])
        assert hour == 0, (
            f"expected hour=0 for key={key!r}, got cron={cron!r}"
        )
        assert 0 <= minute <= 59
