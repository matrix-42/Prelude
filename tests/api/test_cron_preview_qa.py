"""GET /api/cron/preview — slice 14 (UI cron-input validator).

The endpoint is a validator-as-a-service: the UI CronInput component
polls it on each keystroke, so it MUST return 200 even on invalid input
(a 422 would flash error toasts mid-typing). The contract:

  GET /api/cron/preview?cron=...&tz=...

Valid:
  200 {valid: true, next_fire: <iso>, next_fire_in_seconds: <int>,
       description: <human str>}
Invalid:
  200 {valid: false, error: <str>}

These tests are entirely missing on slice 14 (IMPL noted "Total Python
suite still 359 passing"). Filling that gap.
"""
from __future__ import annotations

from datetime import datetime, timezone

import pytest


pytestmark = pytest.mark.api


# ---------------------------------------------------------------------------
# Valid expressions return next_fire + description.
# ---------------------------------------------------------------------------

async def test_valid_daily_cron_returns_next_fire_and_description(client):
    resp = await client.get("/api/cron/preview", params={"cron": "0 2 * * *"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["valid"] is True
    assert "next_fire" in body
    # next_fire parses as a timezone-aware ISO datetime.
    parsed = datetime.fromisoformat(body["next_fire"])
    assert parsed.tzinfo is not None
    # next_fire_in_seconds is non-negative and bounded by 24h+jitter.
    delta = body["next_fire_in_seconds"]
    assert 0 <= delta <= 24 * 3600 + 60
    # Description hits the daily template.
    assert body["description"] == "every day at 02:00"


async def test_valid_weekly_cron_describes_weekday(client):
    """`0 9 * * 1` — every Monday at 09:00."""
    resp = await client.get("/api/cron/preview", params={"cron": "0 9 * * 1"})
    body = resp.json()
    assert body["valid"] is True
    assert body["description"] == "every Monday at 09:00"


async def test_valid_hourly_cron_describes_minute(client):
    """`7 * * * *` — every hour at minute 7."""
    resp = await client.get("/api/cron/preview", params={"cron": "7 * * * *"})
    body = resp.json()
    assert body["valid"] is True
    assert body["description"] == "every hour at minute 7"


async def test_valid_every_n_minutes_describes_interval(client):
    resp = await client.get("/api/cron/preview", params={"cron": "*/5 * * * *"})
    body = resp.json()
    assert body["valid"] is True
    assert body["description"] == "every 5 minutes"


async def test_valid_complex_cron_falls_back_to_echo(client):
    """Cron that doesn't match any template: description echoes the
    expression verbatim. Defends against breakage of the fall-through.
    """
    resp = await client.get(
        "/api/cron/preview", params={"cron": "15,45 9-17 * * 1-5"},
    )
    body = resp.json()
    assert body["valid"] is True
    assert body["description"] == "15,45 9-17 * * 1-5"


# ---------------------------------------------------------------------------
# Invalid expressions return 200 with valid:false (NOT 422).
# Critical contract — UI polls on every keystroke; 422 would flash errors.
# ---------------------------------------------------------------------------

async def test_invalid_cron_returns_200_with_valid_false(client):
    resp = await client.get(
        "/api/cron/preview", params={"cron": "not a cron string"},
    )
    assert resp.status_code == 200, (
        f"invalid cron returned {resp.status_code}; the validator-as-a-"
        "service contract requires 200 (caller polls per-keystroke; 422 "
        "would mid-type spam errors)"
    )
    body = resp.json()
    assert body["valid"] is False
    assert body["error"]
    # next_fire absent on invalid path.
    assert "next_fire" not in body


async def test_invalid_too_few_fields_returns_200_with_error(client):
    """Cron with fewer than 5 fields (e.g. user typed "0 2 *" mid-edit)."""
    resp = await client.get("/api/cron/preview", params={"cron": "0 2 *"})
    assert resp.status_code == 200
    assert resp.json()["valid"] is False


async def test_invalid_field_value_returns_200_with_error(client):
    """`60 * * * *` — minute=60 is out of range."""
    resp = await client.get("/api/cron/preview", params={"cron": "60 * * * *"})
    assert resp.status_code == 200
    assert resp.json()["valid"] is False


async def test_empty_cron_returns_200_with_error(client):
    """User clears the input — we still get a 200, not a 422."""
    resp = await client.get("/api/cron/preview", params={"cron": ""})
    assert resp.status_code == 200
    assert resp.json()["valid"] is False


# ---------------------------------------------------------------------------
# Missing required `cron` query param → 422 (FastAPI's default — that's
# fine because it indicates a programmer error, not a user typing).
# ---------------------------------------------------------------------------

async def test_missing_cron_query_param_returns_422(client):
    resp = await client.get("/api/cron/preview")
    assert resp.status_code == 422


# ---------------------------------------------------------------------------
# Timezone handling.
# ---------------------------------------------------------------------------

async def test_tz_query_param_changes_next_fire(client):
    """`0 2 * * *` interpreted in UTC vs America/Los_Angeles produces
    different absolute next_fire timestamps. Defends the tz-aware code path.
    """
    utc_resp = await client.get(
        "/api/cron/preview",
        params={"cron": "0 2 * * *", "tz": "UTC"},
    )
    la_resp = await client.get(
        "/api/cron/preview",
        params={"cron": "0 2 * * *", "tz": "America/Los_Angeles"},
    )
    utc_next = utc_resp.json()["next_fire"]
    la_next = la_resp.json()["next_fire"]
    # The same `0 2 * * *` resolves to the same wall-clock time in
    # different timezones — different absolute UTC moments.
    assert utc_next != la_next, (
        f"UTC vs LA produced identical next_fire={utc_next} — tz wiring "
        "may be ignored"
    )


async def test_invalid_tz_falls_back_to_default(client):
    """An IANA-invalid `tz` param must not 500 — fall back to system tz."""
    resp = await client.get(
        "/api/cron/preview",
        params={"cron": "0 2 * * *", "tz": "Not/A/Real/Zone"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["valid"] is True


# ---------------------------------------------------------------------------
# next_fire_in_seconds is non-negative.
# ---------------------------------------------------------------------------

async def test_next_fire_in_seconds_is_non_negative(client):
    """The clamping `max(0, delta)` defends against a tz-edge race where
    the computed next_fire could be ≤ now by a microsecond.
    """
    resp = await client.get(
        "/api/cron/preview", params={"cron": "* * * * *"},  # every minute
    )
    body = resp.json()
    assert body["next_fire_in_seconds"] >= 0
