"""Reset-time parsing from Claude CLI rate-limit messages (wiki_llm).

Formats under test are evidence-based: real jobs.db samples (clock + IANA tz),
the CLI bundle's Intl formats (weekday / weekday+date), gh issue 52334
(weekly shown clock-only), and the fast-mode relative form.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from api.wiki_llm import _parse_reset_time, _reset_retry_at

pytestmark = pytest.mark.unit

LA = ZoneInfo("America/Los_Angeles")
MARGIN = timedelta(seconds=300)


def la(y, mo, d, h, mi=0, fold=0):
    return datetime(y, mo, d, h, mi, tzinfo=LA, fold=fold)


def utc(dt):
    return dt.astimezone(timezone.utc)


# ---- shape A: clock only ---------------------------------------------------

def test_clock_pm_with_tz():
    now = utc(la(2026, 7, 17, 10, 0))
    got = _parse_reset_time(
        "You've hit your session limit · resets 8:30pm (America/Los_Angeles)",
        now=now)
    assert got == utc(la(2026, 7, 17, 20, 30)) + MARGIN
    assert got.tzinfo == timezone.utc

def test_clock_hour_only_env_tz(monkeypatch):
    monkeypatch.setenv("PRELUDE_TIMEZONE", "America/Los_Angeles")
    now = utc(la(2026, 7, 17, 10, 0))
    got = _parse_reset_time("hit your limit · resets 1am", now=now)
    # 1am already passed today → tomorrow 1:00 + margin
    assert got == utc(la(2026, 7, 18, 1, 0)) + MARGIN

def test_clock_uppercase_spaced_am():
    now = utc(la(2026, 7, 17, 1, 0))
    got = _parse_reset_time(
        "resets 3:00 AM (America/Los_Angeles)", now=now)
    assert got == utc(la(2026, 7, 17, 3, 0)) + MARGIN

def test_margin_first_no_24h_penalty():
    # Seen at 20:30:05 — naive rollover would wait ~24h. Margin-first keeps
    # it today: 20:30 + 5min margin = 20:35 > now.
    now = utc(la(2026, 7, 17, 20, 30)) + timedelta(seconds=5)
    got = _parse_reset_time(
        "resets 8:30pm (America/Los_Angeles)", now=now)
    assert got == utc(la(2026, 7, 17, 20, 30)) + MARGIN

def test_margin_exhausted_rolls_to_tomorrow():
    now = utc(la(2026, 7, 17, 20, 36))
    got = _parse_reset_time(
        "resets 8:30pm (America/Los_Angeles)", now=now)
    assert got == utc(la(2026, 7, 18, 20, 30)) + MARGIN

def test_midnight_cross():
    now = utc(la(2026, 7, 17, 23, 0))
    got = _parse_reset_time("resets 1am (America/Los_Angeles)", now=now)
    assert got == utc(la(2026, 7, 18, 1, 0)) + MARGIN

def test_12am_and_12pm():
    now = utc(la(2026, 7, 17, 6, 0))
    noon = _parse_reset_time("resets 12pm (America/Los_Angeles)", now=now)
    assert noon == utc(la(2026, 7, 17, 12, 0)) + MARGIN
    midnight = _parse_reset_time("resets 12am (America/Los_Angeles)", now=now)
    # 12am today already passed → tomorrow 00:00
    assert midnight == utc(la(2026, 7, 18, 0, 0)) + MARGIN

def test_parse_beyond_char_500():
    now = utc(la(2026, 7, 17, 10, 0))
    text = ("x" * 600) + " resets 8:30pm (America/Los_Angeles)"
    got = _parse_reset_time(text, now=now)
    assert got == utc(la(2026, 7, 17, 20, 30)) + MARGIN


# ---- shape B/C: weekday (+ date) — the weekly-limit forms ------------------

def test_weekday_time_next_occurrence():
    # 2026-07-17 is a Friday; "Thursday 3:00 AM" → next Thursday 07-23.
    now = utc(la(2026, 7, 17, 10, 0))
    got = _parse_reset_time(
        "You've hit your weekly limit · resets Thursday 3:00 AM "
        "(America/Los_Angeles)", now=now)
    assert got == utc(la(2026, 7, 23, 3, 0)) + MARGIN

def test_weekday_today_later_time_stays_today():
    now = utc(la(2026, 7, 17, 10, 0))  # Friday morning
    got = _parse_reset_time(
        "resets Friday 8:00 PM (America/Los_Angeles)", now=now)
    assert got == utc(la(2026, 7, 17, 20, 0)) + MARGIN

def test_weekday_today_earlier_time_next_week():
    now = utc(la(2026, 7, 17, 10, 0))  # Friday morning
    got = _parse_reset_time(
        "resets Friday 3:00 AM (America/Los_Angeles)", now=now)
    assert got == utc(la(2026, 7, 24, 3, 0)) + MARGIN

def test_weekday_date_time_within_window():
    # Friday 07-17 now; "Tuesday, Jul 21, 7:00 AM" is 4 days out.
    now = utc(la(2026, 7, 17, 10, 0))
    got = _parse_reset_time(
        "resets Tuesday, Jul 21, 7:00 AM (America/Los_Angeles)", now=now)
    assert got == utc(la(2026, 7, 21, 7, 0)) + MARGIN

def test_weekday_date_beyond_cap_rejected():
    # A date ~3 months out cannot be a weekly reset — distrust (8d cap).
    now = utc(la(2026, 7, 17, 10, 0))
    got = _parse_reset_time(
        "resets Saturday, Oct 24, 3:00 AM (America/Los_Angeles)", now=now)
    assert got is None


# ---- shape E: month+day, NO weekday (live weekly-wall wording) -------------
# Prod capture 2026-07-22 (job f820d344): the CLI's weekly message carried
# "resets Jul 26, 12am (America/Los_Angeles)" — no weekday, so shapes B/C
# never matched and the job degraded to the +24h hint, 66.6h earlier than
# the true Sunday-midnight reset. These pin the fix.

def test_monthday_live_prod_string_verbatim():
    # Wall hit 2026-07-22 ~05:22 PDT; true reset Sun 2026-07-26 00:00 PDT.
    now = utc(la(2026, 7, 22, 5, 22))
    got = _parse_reset_time(
        "You've hit your weekly limit · resets Jul 26, 12am "
        "(America/Los_Angeles)", now=now)
    assert got == utc(la(2026, 7, 26, 0, 0)) + MARGIN

def test_monthday_full_envelope_via_reset_retry_at():
    # The whole is_error envelope (as _reset_retry_at receives it) must
    # parse to the stated reset — NOT the 24h weekly fallback.
    # _reset_retry_at has no `now` injection point, so build the date
    # dynamically (2 days out, always within the 8d cap, always future).
    target = datetime.now(LA) + timedelta(days=2)
    mon = ("Jan Feb Mar Apr May Jun Jul Aug Sep Oct "
           "Nov Dec").split()[target.month - 1]
    sample = ('{"type":"result","subtype":"success","is_error":true,'
              '"api_error_status":429,"result":"You\'ve hit your weekly '
              f'limit · resets {mon} {target.day}, 12am '
              '(America/Los_Angeles)"}')
    got = _reset_retry_at(sample)
    assert got is not None
    # A 24h fallback would land at now+24h (same wall-clock hour); the parse
    # must land at the stated date's midnight + 5min margin instead.
    la_got = got.astimezone(LA)
    assert (la_got.month, la_got.day, la_got.hour, la_got.minute) == (
        target.month, target.day, 0, 5)

def test_monthday_beyond_cap_rejected():
    # >8 days out cannot be a 5h/weekly reset — distrust, use fallbacks.
    now = utc(la(2026, 7, 10, 10, 0))
    got = _parse_reset_time(
        "resets Jul 26, 12am (America/Los_Angeles)", now=now)
    assert got is None

def test_monthday_year_rollover():
    # Seen late December; "Jan 2, 1am" is next year, within the 8d cap.
    now = utc(la(2026, 12, 28, 10, 0))
    got = _parse_reset_time(
        "resets Jan 2, 1am (America/Los_Angeles)", now=now)
    assert got == utc(la(2027, 1, 2, 1, 0)) + MARGIN

def test_monthday_invalid_date_rejected():
    now = utc(la(2026, 2, 25, 10, 0))
    got = _parse_reset_time(
        "resets Feb 30, 1am (America/Los_Angeles)", now=now)
    assert got is None

def test_monthday_dangling_paren_fails_closed():
    now = utc(la(2026, 7, 22, 5, 22))
    got = _parse_reset_time(
        "resets Jul 26, 12am (America/Los_", now=now)
    assert got is None

def test_monthday_does_not_shadow_weekday_date_mismatch():
    # Shape C (weekday+date) with a MISMATCHED weekday must still fail
    # closed — the monthday branch must not rescue a corrupt shape-C string.
    # 2026-07-21 is a Tuesday, not a Saturday.
    now = utc(la(2026, 7, 17, 10, 0))
    got = _parse_reset_time(
        "resets Saturday, Jul 21, 7:00 AM (America/Los_Angeles)", now=now)
    assert got is None


# ---- shape D: relative -----------------------------------------------------

def test_relative_h_m():
    now = datetime(2026, 7, 17, 17, 0, tzinfo=timezone.utc)
    got = _parse_reset_time("Fast limit reached · resets in 3h 20m", now=now)
    assert got == now + timedelta(hours=3, minutes=20) + MARGIN

def test_relative_minutes_only():
    now = datetime(2026, 7, 17, 17, 0, tzinfo=timezone.utc)
    got = _parse_reset_time("resets in 45m", now=now)
    assert got == now + timedelta(minutes=45) + MARGIN

def test_relative_absurd_duration_rejected():
    now = datetime(2026, 7, 17, 17, 0, tzinfo=timezone.utc)
    assert _parse_reset_time("resets in 500h", now=now) is None


# ---- DST edges (America/Los_Angeles 2026: gap Mar 8, fold Nov 1) -----------

def test_dst_spring_gap_rejected():
    now = utc(la(2026, 3, 7, 20, 0))
    got = _parse_reset_time("resets 2:30am (America/Los_Angeles)", now=now)
    assert got is None  # 2:30am on Mar 8 does not exist — distrust

def test_dst_fall_back_ambiguous_picks_earliest_future():
    now = utc(la(2026, 10, 31, 20, 0))
    got = _parse_reset_time("resets 1:30am (America/Los_Angeles)", now=now)
    # Nov 1 1:30am occurs twice; earliest future instant is the PDT fold.
    expected = min(
        la(2026, 11, 1, 1, 30, fold=0).astimezone(timezone.utc),
        la(2026, 11, 1, 1, 30, fold=1).astimezone(timezone.utc),
    ) + MARGIN
    assert got == expected


# ---- timezone handling -----------------------------------------------------

def test_invalid_explicit_zone_fails_closed():
    now = datetime(2026, 7, 17, 17, 0, tzinfo=timezone.utc)
    assert _parse_reset_time(
        "resets 8:30pm (Mars/Olympus_Mons)", now=now) is None

def test_missing_zone_uses_prelude_timezone(monkeypatch):
    monkeypatch.setenv("PRELUDE_TIMEZONE", "America/Los_Angeles")
    now = utc(la(2026, 7, 17, 10, 0))
    got = _parse_reset_time("resets 8:30pm", now=now)
    assert got == utc(la(2026, 7, 17, 20, 30)) + MARGIN


# ---- margin configuration --------------------------------------------------

def test_negative_margin_env_falls_back_to_default(monkeypatch):
    monkeypatch.setenv("PRELUDE_RATE_LIMIT_RESET_MARGIN_SECONDS", "-60")
    now = utc(la(2026, 7, 17, 10, 0))
    got = _parse_reset_time(
        "resets 8:30pm (America/Los_Angeles)", now=now)
    assert got == utc(la(2026, 7, 17, 20, 30)) + MARGIN  # default 300

def test_custom_margin_env(monkeypatch):
    monkeypatch.setenv("PRELUDE_RATE_LIMIT_RESET_MARGIN_SECONDS", "600")
    now = utc(la(2026, 7, 17, 10, 0))
    got = _parse_reset_time(
        "resets 8:30pm (America/Los_Angeles)", now=now)
    assert got == utc(la(2026, 7, 17, 20, 30)) + timedelta(seconds=600)


# ---- codex round-1 hardening cases ------------------------------------------

def test_single_component_utc_zone_accepted():
    now = datetime(2026, 7, 17, 10, 0, tzinfo=timezone.utc)
    got = _parse_reset_time("resets 8:30pm (UTC)", now=now)
    assert got == datetime(2026, 7, 17, 20, 30, tzinfo=timezone.utc) + MARGIN

@pytest.mark.parametrize("text", [
    "resets 8:30pm (Mars)",                    # unknown zone → fail closed
    "resets 8:30pm (America/Los Angeles)",     # malformed (space) → fail closed
])
def test_bad_explicit_zone_fails_closed(monkeypatch, text):
    monkeypatch.setenv("PRELUDE_TIMEZONE", "America/Los_Angeles")
    now = datetime(2026, 7, 17, 10, 0, tzinfo=timezone.utc)
    assert _parse_reset_time(text, now=now) is None

@pytest.mark.parametrize("text", [
    "resets in 3months",       # must not read as 3 minutes
    "resets in 3h and 20m",    # unsupported joiner → distrust whole shape
    "resets 3amazing (America/Los_Angeles)",  # must not read as 3am
])
def test_prefix_overreach_rejected(text):
    now = datetime(2026, 7, 17, 10, 0, tzinfo=timezone.utc)
    assert _parse_reset_time(text, now=now) is None

def test_weekday_date_mismatch_rejected():
    # Jul 21 2026 is a Tuesday; claiming Thursday is self-contradictory.
    now = utc(la(2026, 7, 17, 10, 0))
    assert _parse_reset_time(
        "resets Thursday, Jul 21, 7:00 AM (America/Los_Angeles)",
        now=now) is None

def test_weekday_date_new_year_rollover():
    # Jan 1 2027 is a Friday; from late Dec 2026 the year+1 branch applies.
    now = utc(la(2026, 12, 28, 10, 0))
    got = _parse_reset_time(
        "resets Friday, Jan 1, 3:00 AM (America/Los_Angeles)", now=now)
    assert got == utc(la(2027, 1, 1, 3, 0)) + MARGIN


# ---- garbage / no match ----------------------------------------------------

@pytest.mark.parametrize("text", [
    "", "no reset here", "resets", "resets soon", "resets at dawn",
    "resets 25pm (America/Los_Angeles)",
])
def test_unparsable_returns_none(text):
    now = datetime(2026, 7, 17, 17, 0, tzinfo=timezone.utc)
    assert _parse_reset_time(text, now=now) is None


# ---- _reset_retry_at wrapper (weekly fallback + real sample) ---------------

def test_real_jobsdb_sample_parses():
    sample = ('{"type":"result","subtype":"success","is_error":true,'
              '"api_error_status":429,"result":"You\'ve hit your session '
              'limit · resets 8:30pm (America/Los_Angeles)"}')
    got = _reset_retry_at(sample)
    assert got is not None and got.tzinfo == timezone.utc

def test_weekly_unparsed_gets_24h_fallback():
    before = datetime.now(timezone.utc)
    got = _reset_retry_at("You've hit your weekly limit · resets soonish")
    assert got is not None
    assert timedelta(hours=23) < (got - before) < timedelta(hours=25)

def test_weekly_with_clock_trusts_clock():
    # User decision 2026-07-17: weekly + parseable clock → trust the clock.
    got = _reset_retry_at(
        "You've hit your weekly limit · resets 10pm (America/Los_Angeles)")
    assert got is not None
    assert (got - datetime.now(timezone.utc)) < timedelta(hours=26)

def test_non_weekly_unparsed_returns_none():
    assert _reset_retry_at("You've hit your limit, mysterious error") is None


def test_unclosed_parenthetical_fails_closed(monkeypatch):
    monkeypatch.setenv("PRELUDE_TIMEZONE", "America/Los_Angeles")
    now = datetime(2026, 7, 17, 10, 0, tzinfo=timezone.utc)
    assert _parse_reset_time(
        "resets 8:30pm (America/Los_Angeles", now=now) is None


@pytest.mark.parametrize("text", [
    "resets 8:30pm (   )",     # whitespace-only explicit zone → fail closed
    "resets in 3h, 20m",       # comma joiner is not a supported grammar
    "resets 3am30",            # digits after am/pm → not a clock time
])
def test_verify_round2_counterexamples(monkeypatch, text):
    monkeypatch.setenv("PRELUDE_TIMEZONE", "America/Los_Angeles")
    now = datetime(2026, 7, 17, 10, 0, tzinfo=timezone.utc)
    assert _parse_reset_time(text, now=now) is None


def test_relative_followed_by_prose_still_parses():
    # codex CR-010: a comma before PROSE is a sentence delimiter, not a
    # duration joiner — the 3h hint must survive.
    now = datetime(2026, 7, 17, 17, 0, tzinfo=timezone.utc)
    got = _parse_reset_time("resets in 3h, please retry later", now=now)
    assert got == now + timedelta(hours=3) + MARGIN


@pytest.mark.parametrize("text", [
    "resets 3am:30",       # punctuation-digit continuation of a time
    "resets in 3h; 20m",   # semicolon duration joiner
])
def test_verify_round3_counterexamples(monkeypatch, text):
    monkeypatch.setenv("PRELUDE_TIMEZONE", "America/Los_Angeles")
    now = datetime(2026, 7, 17, 10, 0, tzinfo=timezone.utc)
    assert _parse_reset_time(text, now=now) is None
