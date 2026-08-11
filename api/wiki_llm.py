"""
LLM calling and per-page generation logic for wiki generation.

Contains:
- call_llm(): Invokes the `claude -p` subprocess (the only supported provider).
- deep_generate_page(): Multi-round page generation (R1 API → R2 data model → R3 relations → R4 compose, with optional R5 enhance).
- generate_cross_references(): Phase 5 synthesis — Architecture Overview, API Reference, Business Flows, Data Aggregation Patterns.
"""

import asyncio
import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Any, Optional
from zoneinfo import ZoneInfo

from api.wiki_guidance import append_guidance

from api.wiki_analysis import collect_package_files
from api import wiki_prompts
from api import wiki_storage
from api.job_model import RateLimitError, RetryableError, system_tz

logger = logging.getLogger(__name__)


# Per-round output floors. Responses below the floor are treated as stubs
# (e.g., "Permission needed to write to..." responses the LLM emits when it
# tries and fails to call a blocked Write tool). A stub neither gets used
# nor gets cached — the round is rerun on the next resume.
ROUND_FLOORS: Dict[str, int] = {
    "round1_api.md":       5000,
    "round2_data.md":      5000,
    "round3_relations.md": 5000,
    "round4_compose.md":   8000,
    "round5_enhance.md":   8000,
    "facts.md":             300,  # short-form bullet list is normal
}


def _round_cache_read(job, page_id: str, name: str) -> Optional[str]:
    return wiki_storage.read_round_cache(
        job.owner, job.repo, job.repo_type, job.language,
        page_id, name, min_chars=ROUND_FLOORS.get(name, 0),
        branch=getattr(job, "branch", None),
        subfolder=getattr(job, "subfolder", ""),
    )


def _round_cache_save(job, page_id: str, name: str, content: str) -> None:
    """Save only if above the per-round floor. Stubs are not cached."""
    floor = ROUND_FLOORS.get(name, 0)
    if len(content) < floor:
        return
    wiki_storage.save_round_cache(
        job.owner, job.repo, job.repo_type, job.language,
        page_id, name, content,
        branch=getattr(job, "branch", None),
        subfolder=getattr(job, "subfolder", ""),
    )


# ---------------------------------------------------------------------------
# Language helper
# ---------------------------------------------------------------------------
LANGUAGE_NAMES = {
    'en': 'English',
    'ja': 'Japanese (日本語)',
    'zh': 'Mandarin Chinese (中文)',
    'zh-tw': 'Traditional Chinese (繁體中文)',
    'es': 'Spanish (Español)',
    'kr': 'Korean (한국語)',
    'vi': 'Vietnamese (Tiếng Việt)',
    'pt-br': 'Brazilian Portuguese (Português Brasileiro)',
    'fr': 'Français (French)',
    'ru': 'Русский (Russian)',
}

def get_language_name(code: str) -> str:
    return LANGUAGE_NAMES.get(code, 'English')


# ---------------------------------------------------------------------------
# LLM call dispatcher
# ---------------------------------------------------------------------------

# Signals checked in error output (rc≠0, stderr, combined streams).
# These are broad terms safe in error context where LLM content is absent.
RATE_LIMIT_SIGNALS: tuple[str, ...] = (
    "rate limit", "rate-limit", "rate_limit",
    "429", "529",
    "overloaded", "too many requests",
    "quota exceeded", "usage limit",
    # Claude Code CLI 5-hour-window phrasing:
    # "You've hit your limit · resets 1:40am (America/Los_Angeles)"
    "hit your limit", "your limit",
    "limit · resets", "limit. resets",
    # Weekly-cap phrasing: "weekly" sits between "your" and "limit", so the
    # contiguous signals above do NOT match it (codex CR-001). Complete
    # CLI-specific phrase ONLY — generic "weekly limit" would misclassify
    # ordinary prose (codex CR-009).
    "hit your weekly limit",
    # Monthly spend cap — REAL wall text captured live 2026-07-17 23:36:
    # "You've hit your monthly spend limit · raise it at claude.ai/settings/
    # usage". Carries NO resets time; without this signal the job would go
    # terminal FAILED instead of pausing (user-approved fix 2026-07-18).
    # BROAD LIST ONLY (error output) — deliberately NOT in the strict list:
    # strict scans successful generated content, and a wiki page QUOTING
    # these phrases would pause the provider globally (branch risk review).
    "hit your monthly spend limit",
)

# Signals checked in successful stdout (rc=0). Must be Claude-CLI-specific
# UI strings that cannot appear in legitimate LLM-generated content.
# "rate limit" alone is too broad — a wiki about a service that handles
# rate limits will contain that phrase in normal page descriptions.
RATE_LIMIT_SIGNALS_STRICT: tuple[str, ...] = (
    "hit your limit", "your limit",
    "limit · resets", "limit. resets",
)


def _error_envelope_text(text: str) -> Optional[str]:
    """The `result` string of a leading CLI JSON envelope with is_error=true,
    else None. Lets exit-0 classification run the BROAD limit signals on
    ERROR envelopes only — never on successful generated content (branch
    risk review: a wiki page quoting a limit phrase must not classify)."""
    t = (text or "").lstrip()
    if not t.startswith("{"):
        return None
    try:
        obj, _end = json.JSONDecoder().raw_decode(t)
    except Exception:  # noqa: BLE001
        return None
    if isinstance(obj, dict) and obj.get("is_error") is True:
        res = obj.get("result")
        return res if isinstance(res, str) else json.dumps(obj)[:2000]
    return None


def _is_rate_limit(text: str, strict: bool = False) -> bool:
    if not text:
        return False
    lo = text.lower()
    signals = RATE_LIMIT_SIGNALS_STRICT if strict else RATE_LIMIT_SIGNALS
    return any(sig in lo for sig in signals)


# ---------------------------------------------------------------------------
# Reset-time parsing — the FALLBACK layer.
#
# ROLE (2026-07-22): this text parser is the FALLBACK source for retry_at.
# The PRIMARY source is api.rate_limit_probe — one raw /v1/messages call whose
# `anthropic-ratelimit-unified-*` response headers state the exact reset epoch
# (see _retry_at_for_rate_limit below). The CLI's human-readable wording is
# not a contract: live prod capture 2026-07-22 showed the common weekly form
# "resets Jul 26, 12am" matching none of the shapes then supported, silently
# degrading to the +24h hint (66.6h early, 3 futile retries). The probe's
# headers are undocumented/internal though, so on ANY probe doubt we fall
# back to this parser — keep it maintained, never delete it.
#
# The CLI's limit messages carry the ACTUAL reset moment; parsing it lets the
# executor schedule the retry at the real boundary instead of the blind
# 1-hour fallback (fewer wasted requeues → far fewer poison-pill strikes,
# and the UI countdown becomes accurate). Shapes supported, all evidence-based
# (jobs.db samples, the CLI bundle's Intl formats, gh issue 52334):
#   A. "resets 8:30pm" / "resets 1am"            [+ optional "(America/…)"]
#   B. "resets Thursday 3:00 AM"                  [weekly; weekday + time]
#   C. "resets Thursday, Oct 24, 3:00 AM"         [weekday + date + time]
#   D. "resets in 3h 20m" / "resets in 45m"       [relative]
#   E. "resets Jul 26, 12am"                      [month + day, NO weekday —
#      the live weekly-wall wording captured in prod 2026-07-22]
# Anything else → None → the executor's fallback (unchanged behavior).
# All returned datetimes are UTC-aware and already include the safety margin
# (never retry at the exact boundary). Fail-open: any parse hiccup → None.
# ---------------------------------------------------------------------------

_RESET_MARGIN_DEFAULT = 300       # seconds added past the stated reset
_WEEKLY_FALLBACK_DEFAULT = 86400  # weekly-shaped but unparsable → 24h retries


def _pos_env_seconds(name: str, default: int) -> timedelta:
    try:
        v = int(os.environ.get(name, ""))
        if v < 0:
            raise ValueError
        return timedelta(seconds=v)
    except (TypeError, ValueError, OverflowError):
        return timedelta(seconds=default)


_WEEKDAY_NAMES = {n: i for i, n in enumerate(
    ("monday", "tuesday", "wednesday", "thursday",
     "friday", "saturday", "sunday"))}
_MONTH_NAMES = {n: i + 1 for i, n in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun",
     "jul", "aug", "sep", "oct", "nov", "dec"))}

_WD = r"(?P<weekday>monday|tuesday|wednesday|thursday|friday|saturday|sunday)"
_MO = r"(?P<month>jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?"
# Tail guard (?![a-zA-Z]) stops prefix overreach: "resets 3amazing" must not
# parse as 3am (codex CR-003).
_TIME = (r"(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*"
         r"(?P<ampm>[ap])\.?m\.?(?![a-zA-Z0-9])(?![:,;.]?\s*\d)")
# Capture ANY parenthetical after the time; validation happens in _tz_from —
# "(UTC)" is a legitimate single-component zone, "(Mars)" must fail closed
# rather than silently fall back to host time (codex CR-002).
_TZ = r"(?:\s*\((?P<tz>[^)]+)\))?"

_RESET_DATE_RE = re.compile(
    r"resets?\s+(?:on\s+)?" + _WD + r"\s*,?\s+" + _MO +
    r"\s+(?P<day>\d{1,2})\s*,?\s+(?:at\s+)?" + _TIME + _TZ, re.I)
# Shape E: month+day WITHOUT a weekday — "resets Jul 26, 12am (America/…)".
# This is the CLI's live weekly-wall wording (prod capture 2026-07-22); the
# weekday-anchored shapes above cannot match it, which is exactly the gap
# that produced the 66.6h-early retry_at.
_RESET_MONTHDAY_RE = re.compile(
    r"resets?\s+(?:on\s+)?" + _MO +
    r"\s+(?P<day>\d{1,2})\s*,?\s+(?:at\s+)?" + _TIME + _TZ, re.I)
_RESET_WEEKDAY_RE = re.compile(
    r"resets?\s+(?:on\s+)?" + _WD + r"\s*,?\s+(?:at\s+)?" + _TIME + _TZ, re.I)
_RESET_CLOCK_RE = re.compile(
    r"resets?\s+(?:at\s+)?" + _TIME + _TZ, re.I)
# Tail guards: the WHOLE duration expression must be consumed — "in 3months"
# must not read as 3 minutes, "in 3h and 20m" must not read as bare 3h
# (codex CR-003).
_RESET_REL_RE = re.compile(
    r"resets?\s+in\s+(?:(?P<h>\d+)\s*h(?:ours?)?)?\s*"
    r"(?:(?P<m>\d+)\s*m(?:in(?:utes?)?)?)?"
    r"(?![a-zA-Z0-9])(?!\s*(?:and\b|[,;&+]\s*\d|\d))", re.I)


class _ExplicitTzUnloadable(Exception):
    """An explicitly named timezone we cannot load — distrust the parse."""


def _dangling_paren(text: str, m: "re.Match") -> bool:
    """A '(' follows the match but the tz group did not consume it (unclosed
    or otherwise unconsumable parenthetical). Interpreting the time in host
    tz could be hours wrong — treat as unparsable (codex CR-002)."""
    if m.groupdict().get("tz"):
        return False
    return bool(re.match(r"\s*\(", text[m.end():]))


def _tz_from(m: "re.Match") -> Any:
    raw = m.groupdict().get("tz")
    if raw is not None:
        # An explicit parenthetical was consumed: it must name a loadable
        # zone. Whitespace-only or unknown names fail CLOSED — silently
        # reinterpreting in host time could be hours wrong (codex CR-002).
        tzname = raw.strip()
        if not tzname:
            raise _ExplicitTzUnloadable("<blank>")
        try:
            return ZoneInfo(tzname)
        except Exception:
            raise _ExplicitTzUnloadable(tzname)
    return system_tz()


def _hm_from(m: "re.Match") -> Optional[tuple]:
    h, mi = int(m.group("hour")), int(m.group("minute") or 0)
    ap = m.group("ampm").lower()
    if not (1 <= h <= 12) or mi > 59:
        return None
    if ap == "a":
        h = 0 if h == 12 else h          # 12am → 00
    else:
        h = 12 if h == 12 else h + 12    # 12pm → 12
    return h, mi


def _wall_candidates_utc(y: int, mo: int, d: int, h: int, mi: int, tz) -> list:
    """Both DST folds of a local wall time as UTC instants.

    Validated by UTC round-trip: a wall time whose round-trip does not
    reproduce itself does not exist (spring-forward gap) → [] (reject;
    conservative per review). Ambiguous fall-back times yield two instants.
    """
    out = []
    for fold in (0, 1):
        local = datetime(y, mo, d, h, mi, tzinfo=tz, fold=fold)
        rt = local.astimezone(timezone.utc).astimezone(tz)
        if (rt.year, rt.month, rt.day, rt.hour, rt.minute) != (y, mo, d, h, mi):
            continue
        utc = local.astimezone(timezone.utc)
        if utc not in out:
            out.append(utc)
    return out


def _pick(cands: list, now_utc: datetime, margin: timedelta):
    """Earliest fold whose margin-added instant lies in the future."""
    for utc in sorted(cands):
        if utc + margin > now_utc:
            return utc + margin
    return None


def _parse_reset_time(text: str,
                      now: Optional[datetime] = None) -> Optional[datetime]:
    """Extract the reset moment from CLI limit output → UTC datetime + margin.

    None on no match / any doubt (caller falls back). MARGIN FIRST, then
    rollover: "resets 8:30pm" seen at 20:30:05 → today 20:35, not tomorrow.
    """
    if not text:
        return None
    try:
        margin = _pos_env_seconds(
            "PRELUDE_RATE_LIMIT_RESET_MARGIN_SECONDS", _RESET_MARGIN_DEFAULT)
        now_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)

        m = _RESET_DATE_RE.search(text)
        if m:
            if _dangling_paren(text, m):
                return None
            hm = _hm_from(m)
            if not hm:
                return None
            tz = _tz_from(m)
            local_now = now_utc.astimezone(tz)
            mo = _MONTH_NAMES[m.group("month").lower()[:3]]
            day = int(m.group("day"))
            wd = _WEEKDAY_NAMES[m.group("weekday").lower()]
            for year in (local_now.year, local_now.year + 1):
                # The shape is redundant (weekday AND date): a mismatch
                # proves mis-parse or corruption — fail on doubt
                # (codex CR-004). Invalid dates (Feb 30) also skip.
                try:
                    if datetime(year, mo, day).weekday() != wd:
                        continue
                except ValueError:
                    continue
                cands = _wall_candidates_utc(year, mo, day, *hm, tz)
                got = _pick(cands, now_utc, margin)
                if got:
                    cap = now_utc + timedelta(days=8) + margin
                    return got if got <= cap else None
            return None

        m = _RESET_MONTHDAY_RE.search(text)
        if m:
            # Shape E (month+day, no weekday). Same year-selection and ≤8d
            # cap as shape C, minus the weekday cross-check (no weekday to
            # check against). Invalid dates (Feb 30) skip to the next year
            # candidate, then fail closed.
            if _dangling_paren(text, m):
                return None
            hm = _hm_from(m)
            if not hm:
                return None
            tz = _tz_from(m)
            local_now = now_utc.astimezone(tz)
            mo = _MONTH_NAMES[m.group("month").lower()[:3]]
            day = int(m.group("day"))
            for year in (local_now.year, local_now.year + 1):
                try:
                    datetime(year, mo, day)
                except ValueError:
                    continue
                cands = _wall_candidates_utc(year, mo, day, *hm, tz)
                got = _pick(cands, now_utc, margin)
                if got:
                    cap = now_utc + timedelta(days=8) + margin
                    return got if got <= cap else None
            return None

        m = _RESET_WEEKDAY_RE.search(text)
        if m:
            if _dangling_paren(text, m):
                return None
            hm = _hm_from(m)
            if not hm:
                return None
            tz = _tz_from(m)
            local_now = now_utc.astimezone(tz)
            target = _WEEKDAY_NAMES[m.group("weekday").lower()]
            delta0 = (target - local_now.weekday()) % 7
            for add in (delta0, delta0 + 7):
                base = local_now.date() + timedelta(days=add)
                cands = _wall_candidates_utc(
                    base.year, base.month, base.day, *hm, tz)
                if not cands:
                    return None  # named day's wall time is a DST gap
                got = _pick(cands, now_utc, margin)
                if got:
                    cap = now_utc + timedelta(days=8) + margin
                    return got if got <= cap else None
            return None

        m = _RESET_CLOCK_RE.search(text)
        if m:
            if _dangling_paren(text, m):
                return None
            hm = _hm_from(m)
            if not hm:
                return None
            tz = _tz_from(m)
            local_now = now_utc.astimezone(tz)
            today = local_now.date()
            cands = _wall_candidates_utc(
                today.year, today.month, today.day, *hm, tz)
            if not cands:
                return None  # today's wall time is a DST gap — distrust
            got = _pick(cands, now_utc, margin)
            if got is None:  # already passed → tomorrow
                nxt = today + timedelta(days=1)
                cands = _wall_candidates_utc(
                    nxt.year, nxt.month, nxt.day, *hm, tz)
                if not cands:
                    return None
                got = _pick(cands, now_utc, margin)
            if got:
                cap = now_utc + timedelta(hours=25) + margin
                return got if got <= cap else None
            return None

        m = _RESET_REL_RE.search(text)
        if m and (m.group("h") or m.group("m")):
            total = timedelta(hours=int(m.group("h") or 0),
                              minutes=int(m.group("m") or 0))
            if total <= timedelta(0):
                return None
            got = now_utc + total + margin
            cap = now_utc + timedelta(days=8) + margin
            return got if got <= cap else None

        return None
    except _ExplicitTzUnloadable:
        return None
    except Exception:  # noqa: BLE001 — fail-open, never break classification
        return None


async def _retry_at_for_rate_limit(text: str,
                                   model: Optional[str]) -> Optional[datetime]:
    """retry_at for a rate-limit-classified CLI failure — LAYERED source.

    PRIMARY — api.rate_limit_probe: one bounded /v1/messages call whose
    `anthropic-ratelimit-unified-*` headers state the exact reset epoch.
    Trusted ONLY when the probe verifies the account is walled right now
    (unified-status == rejected) — a 529/overload or misclassified failure
    can therefore never inherit an invented reset time.

    FALLBACK — _reset_retry_at below: regex parsing of the CLI's
    human-readable message. Fires whenever the probe returns None for any
    reason (kill-switch, no token, network, header drift, not-walled).

    A material (>1h) disagreement between the two is logged; header wins —
    it is the API's own accounting, the text is a formatted rendering of it
    (live capture 2026-07-22: text-parse missed "resets Jul 26, 12am" and
    was 66.6h early via the 24h weekly hint).
    """
    from api import rate_limit_probe
    margin = int(_pos_env_seconds(
        "PRELUDE_RATE_LIMIT_RESET_MARGIN_SECONDS",
        _RESET_MARGIN_DEFAULT).total_seconds())
    # Explicit-token-only rule (codex): the probe never scrapes the keychain.
    # A keychain-authenticated deployment simply uses the text fallback.
    token = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN") or None
    probed, detail = await asyncio.to_thread(
        rate_limit_probe.probe_reset_at, token, model, margin)
    fallback = _reset_retry_at(text)
    if probed is None:
        logger.info(f"retry_at source=text-fallback (probe: {detail})")
        return fallback
    if fallback is not None and abs((probed - fallback).total_seconds()) > 3600:
        logger.warning(
            f"retry_at: header reset {probed.isoformat()} disagrees with "
            f"text-parsed {fallback.isoformat()} by >1h — trusting header"
        )
    logger.info(f"retry_at source=header ({detail})")
    return probed


def _reset_retry_at(text: str) -> Optional[datetime]:
    """retry_at for a rate-limited CLI failure.

    FALLBACK LAYER: called directly only by _retry_at_for_rate_limit above
    when the header probe yields nothing. Text shapes are evidence-based but
    not a contract — keep both layers.

    Parsed reset moment when the message carries one. A weekly-limit message
    we could NOT parse gets a conservative 24h retry hint instead of the 1h
    default — 10 poison-pill strikes × 24h outlast any weekly window, so an
    unparsed weekly wall can no longer kill the job. (A weekly message WITH a
    parseable clock is trusted: observed weekly displays are genuine rolling-
    window boundaries, and every retry re-parses a fresh message, bounding
    strikes to ~1/day — user decision 2026-07-17.) Everything else → None.
    """
    parsed = _parse_reset_time(text)
    if parsed is not None:
        return parsed
    # No second _is_rate_limit gate here: every call site invokes this only
    # AFTER classifying the failure as a rate limit (codex CR-001).
    # Weekly cap and monthly spend cap both block for day-scale windows and
    # state no reset time → 24h retry hints (10 poison-pill strikes × 24h
    # outlast either window). Ordinary unparsed limits keep the 1h fallback.
    if text and ("weekly" in text.lower()
                 or "monthly spend limit" in text.lower()):
        return datetime.now(timezone.utc) + _pos_env_seconds(
            "PRELUDE_RATE_LIMIT_WEEKLY_FALLBACK_SECONDS",
            _WEEKLY_FALLBACK_DEFAULT)
    return None


# Transient server-side failures the CLI surfaces (HTTP 5xx). These are
# retryable — re-queue the job with backoff instead of failing it outright.
# 429/529 are handled as rate-limit above and take precedence. Applied only
# to CLI error/envelope text (never to generated page content), so the
# prose phrases below can't false-positive on a wiki that documents servers.
TRANSIENT_5XX_SIGNALS: tuple[str, ...] = (
    "api error: 500", "api error: 502", "api error: 503", "api error: 504",
    "internal server error", "bad gateway", "service unavailable",
    "gateway timeout", "server-side issue",
)


def _is_transient_5xx(text: str) -> bool:
    if not text:
        return False
    return any(sig in text.lower() for sig in TRANSIENT_5XX_SIGNALS)


async def call_llm(
    provider: str,
    model: str,
    prompt: str,
    cwd: Optional[str] = None,
    effort: Optional[str] = None,
    allowed_tools: Optional[list] = None,
) -> str:
    """
    Call the `claude -p` subprocess and return its text response.

    Subprocess ownership: the Popen handle is held in this function and
    explicitly terminated in `finally`. This is required so that
    `asyncio.CancelledError` (from JobExecutor.cancel) actually frees the
    underlying `claude` process — `CancelledError` only interrupts the
    Python `await`, not the OS subprocess.

    Tool surface (`allowed_tools`):
    - None (default): the read-only wiki set — Read, Grep, Glob.
    - [] : NO tools at all (emits `--tools ""`). Used by the FAQ merge call,
      which must be pure text-in/JSON-out with no filesystem access
      (docs/FAQ_DESIGN.md §7.1). Merely omitting --allowedTools is NOT
      equivalent: the CLI would keep its default tool set enabled.
    - non-empty list: passed through as the --allowedTools allowlist.
    Write tools are never granted on any path (design invariant).

    Failure classification:
    - Output / exit-code matches a rate-limit signal → `RateLimitError`
      (caller transitions the job to RATE_LIMITED, executor re-queues
      after PRELUDE_RATE_LIMIT_DEFAULT_DELAY_SECONDS).
    - Other non-zero exit / timeout → after MAX_RETRIES, raises
      RuntimeError (caller transitions to FAILED).
    """
    if provider != "claude-code-subscription":
        raise ValueError(
            f"Unsupported provider: {provider!r}. "
            "Only 'claude-code-subscription' is supported."
        )

    import subprocess
    from api.job_model import RateLimitError, RetryableError

    cli_model = model or "sonnet"
    CLI_TIMEOUT = 600
    MAX_RETRIES = 2

    cli_cmd = [
        "claude", "-p",
        "--model", cli_model,
        "--output-format", "json",
    ]
    if allowed_tools is None:
        cli_cmd.extend(["--allowedTools", "Read", "Grep", "Glob"])
    elif len(allowed_tools) == 0:
        cli_cmd.extend(["--tools", ""])   # verified: "" disables all tools
    else:
        cli_cmd.extend(["--allowedTools", *allowed_tools])
    if effort:
        cli_cmd.extend(["--effort", effort])

    for attempt in range(1, MAX_RETRIES + 1):
        logger.info(
            f"Calling Claude Code CLI (attempt {attempt}/{MAX_RETRIES}) with "
            f"model={cli_model}, effort={effort or 'default'}, "
            f"prompt={len(prompt)} chars, cwd={cwd}"
        )
        proc: Optional[subprocess.Popen] = None
        try:
            # Build a clean env: start from the current process env, then
            # strip Claude Code session markers so the subprocess authenticates
            # fresh via CLAUDE_CODE_OAUTH_TOKEN rather than binding to the
            # parent session's quota (CLAUDECODE=1 / CLAUDE_CODE_SESSION_ID
            # cause the CLI to act as a sub-agent of the current session,
            # sharing its rate-limit pool).
            clean_env = {k: v for k, v in os.environ.items()
                         if k not in ("CLAUDECODE", "CLAUDE_CODE_SESSION_ID",
                                      "CLAUDE_CODE_ENTRYPOINT",
                                      "CLAUDE_CODE_EXECPATH")}
            proc = subprocess.Popen(
                cli_cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=cwd,
                text=True,
                env=clean_env,
            )

            def _communicate(p):
                return p.communicate(input=prompt, timeout=CLI_TIMEOUT)

            try:
                stdout, stderr = await asyncio.to_thread(_communicate, proc)
            except asyncio.CancelledError:
                # Async cancel (e.g. JobExecutor.cancel) — terminate the
                # subprocess so we don't leak the `claude` process and burn
                # quota in the background.
                _kill_subprocess(proc)
                raise

            rc = proc.returncode
            if rc != 0:
                # Pull diagnostic from BOTH streams. Claude Code CLI
                # routes some failure modes to stdout and stderr is
                # frequently empty — without stdout we'd lose all signal.
                err_text = (stderr or "").strip()
                out_text = (stdout or "").strip()
                combined = (err_text + "\n" + out_text).strip()
                error_msg = combined[:500] or "Unknown error"
                # Classify before retry: rate-limit gets surfaced
                # immediately so the executor can transition to
                # RATE_LIMITED rather than burning local retries against
                # a quota wall.
                if _is_rate_limit(combined):
                    raise RateLimitError(
                        retry_at=await _retry_at_for_rate_limit(
                            combined, cli_model),
                        scope="provider", provider=provider,
                        message=error_msg,
                    )
                # Silent exit non-zero (both streams empty) is the
                # signature of a Claude Code CLI quota / session-limit
                # hit — the CLI returns cleanly with no output. Treat it
                # as a rate-limit so the existing auto-resume engages
                # (RATE_LIMITED → PENDING after retry_at). Without this
                # branch, the job would FAIL terminally and never resume.
                # If it turns out to be something else (auth failure,
                # CLI bug), the operator sees the next-cycle retry and
                # can intervene; the cost of a false-positive
                # rate-limit-classification is much smaller than the
                # cost of a false-negative (lost wiki, manual restart).
                if not combined:
                    logger.warning(
                        f"Claude CLI exit {rc} with empty stdout+stderr "
                        f"(prompt={len(prompt)} chars) — treating as "
                        f"rate-limit / quota wall"
                    )
                    # Header probe can turn this heuristic classification
                    # into a precise one: if the account IS walled, we get
                    # the exact reset instead of the 1h default; if it is
                    # NOT walled (CLI bug / auth hiccup), the probe refuses
                    # (status != rejected) and retry_at stays None as before.
                    raise RateLimitError(
                        retry_at=await _retry_at_for_rate_limit(
                            "", cli_model),
                        scope="provider", provider=provider,
                        message=f"silent CLI exit {rc} (likely quota)",
                    )
                if attempt < MAX_RETRIES:
                    logger.warning(
                        f"Claude CLI failed (exit {rc}), retrying: {error_msg}"
                    )
                    await asyncio.sleep(5)
                    continue
                # Transient server-side error (HTTP 5xx). Hand it to the
                # executor as RetryableError so the whole job backs off and
                # auto-retries (retry_count up to PRELUDE_RETRY_MAX) instead
                # of failing terminally and needing a manual re-trigger.
                if _is_transient_5xx(combined):
                    raise RetryableError(
                        f"Claude Code CLI transient server error (exit {rc}) "
                        f"after {MAX_RETRIES} attempts: {error_msg}"
                    )
                raise RuntimeError(
                    f"Claude Code CLI failed after {MAX_RETRIES} attempts "
                    f"(exit {rc}): {error_msg}"
                )

            # JSON output format: extract the result text.
            # claude -p --output-format json returns:
            #   {"type":"result","subtype":"success","result":"<text>", ...}
            import json as _json
            try:
                parsed = _json.loads(stdout)
                if isinstance(parsed, dict) and "result" in parsed:
                    # Standard non-streaming output format
                    response_text = parsed["result"] or ""
                elif isinstance(parsed, list):
                    # Streaming messages array: find last assistant text block
                    assistant_texts = []
                    for msg in parsed:
                        if msg.get("role") == "assistant":
                            content = msg.get("content", "")
                            if isinstance(content, str):
                                assistant_texts.append(content)
                            elif isinstance(content, list):
                                for block in content:
                                    if isinstance(block, dict) and block.get("type") == "text":
                                        assistant_texts.append(block.get("text", ""))
                    response_text = "\n".join(assistant_texts).strip()
                else:
                    response_text = stdout.strip()
            except (_json.JSONDecodeError, KeyError, TypeError):
                response_text = stdout

            # Exit 0 can still carry an API error inside the JSON envelope
            # (e.g. {"is_error":true,"api_error_status":500,"result":
            # "API Error: 500 ..."}). Classify it instead of writing the
            # error string into the wiki as page content. Envelope-only
            # check (api_error_status int + the short result message), so
            # legit page content can't false-positive.
            try:
                _env = _json.loads(stdout)
            except Exception:
                _env = None
            if isinstance(_env, dict) and _env.get("is_error"):
                _st = _env.get("api_error_status")
                _emsg = str(_env.get("result") or "")[:200]
                if _st in (500, 502, 503, 504) or _is_transient_5xx(_emsg):
                    if attempt < MAX_RETRIES:
                        logger.warning(
                            f"Claude CLI API error {_st} (exit 0), retrying"
                        )
                        await asyncio.sleep(5)
                        continue
                    raise RetryableError(
                        f"Claude Code CLI transient server error ({_st}) "
                        f"after {MAX_RETRIES} attempts: {_emsg}"
                    )

            if not response_text.strip():
                if attempt < MAX_RETRIES:
                    logger.warning("Claude CLI returned empty response, retrying")
                    await asyncio.sleep(5)
                    continue
                raise RuntimeError(
                    "Claude Code CLI returned empty response after retries"
                )

            # Some providers signal rate-limit in stdout text rather than
            # exit code. Two tiers: an is_error JSON envelope gets the BROAD
            # signals (it is CLI error output, not content); plain text gets
            # strict patterns only — broad terms like "rate limit" (or the
            # weekly/monthly phrases) can appear in legitimate wiki content.
            # NOTE: the envelope was already unwrapped into response_text
            # above — detect it on the RAW stdout, not the unwrapped text.
            _env_text = _error_envelope_text((stdout or "")[:4000])
            if (_env_text is not None and _is_rate_limit(_env_text)) or \
                    _is_rate_limit(response_text[:2000], strict=True):
                raise RateLimitError(
                    retry_at=await _retry_at_for_rate_limit(
                        _env_text or response_text[:2000], cli_model),
                    scope="provider", provider=provider,
                    message=response_text[:200],
                )

            logger.info(f"Claude Code CLI returned {len(response_text)} chars")
            return response_text

        except subprocess.TimeoutExpired:
            _kill_subprocess(proc)
            if attempt < MAX_RETRIES:
                logger.warning(
                    f"Claude CLI timed out after {CLI_TIMEOUT}s, retrying"
                )
                await asyncio.sleep(5)
                continue
            raise RuntimeError(
                f"Claude Code CLI timed out after {CLI_TIMEOUT}s "
                f"({MAX_RETRIES} attempts)"
            )
        finally:
            # Belt-and-suspenders: if anything left the process alive, kill
            # it. Idempotent — terminate() / kill() on a finished process
            # is a no-op.
            _kill_subprocess(proc)

    raise RuntimeError("Claude Code CLI failed unexpectedly")


def _kill_subprocess(proc) -> None:
    """Terminate then kill the subprocess. Idempotent and safe on None."""
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.terminate()
    except Exception:
        pass
    try:
        proc.wait(timeout=2)
    except Exception:
        try:
            proc.kill()
            proc.wait(timeout=2)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Deep mode: per-page multi-round generation
# ---------------------------------------------------------------------------

async def deep_generate_page(
    job_id: str, job, page_info: dict,
    repo_path: str, packages_data: dict,
    request, semaphore: asyncio.Semaphore,
    callgraph: Dict[str, Any] = None,
    page_catalog: Dict[str, str] = None,
):
    """Generate a single page using multi-round direct file reading."""
    page_id = page_info["id"]
    async with semaphore:
        # No manual cancel check here. JobExecutor.cancel() raises
        # asyncio.CancelledError at the next `await`, which propagates up
        # and the executor transitions the job to CANCELLED. Subprocess
        # cleanup is handled in call_llm's finally.
        # Skip already-completed pages (from resume)
        if job.pages.get(page_id) and job.pages[page_id].status == "completed" and job.pages[page_id].content:
            logger.info(f"[{job_id}] Skipping already-completed page: {page_info['title']}")
            return

        from api.wiki_generator import PageStatus, _save_manifest, _save_page_md
        job.pages[page_id].status = "generating"
        job.current_step = f"Reading source: {page_info['title']}"
        job.updated_at = __import__('time').time()
        logger.info(f"[{job_id}] Deep generating page: {page_info['title']} (packages: {page_info.get('packages', [])})")

        try:
            # --- Step 0: Collect source files ---
            # Defense-in-depth: apply the file-level filters to the LLM-chosen
            # filePaths too (packages_data is already filtered upstream).
            from api.wiki_file_filters import FileFilter as _FF
            _ff = _FF(included_files=getattr(request, "included_files", None),
                      excluded_files=getattr(request, "excluded_files", None))
            files = collect_package_files(page_info, packages_data, repo_path,
                                          file_filter=(_ff if _ff.active else None))
            total_files = sum(len(v) for v in files.values())
            logger.info(f"[{job_id}] Collected {total_files} files for {page_info['title']}: "
                        f"controllers={len(files['controllers'])}, services={len(files['services'])}, "
                        f"entities={len(files['entities'])}, enums={len(files['enums'])}, "
                        f"dtos={len(files['dtos'])}")

            all_file_paths = [fp for cat in files.values() for fp, _ in cat]
            source_files_list = '\n'.join(f"- {fp}" for fp in all_file_paths[:30])

            # --- Round 1: API & Business Logic ---
            job.current_step = f"Analyzing API: {page_info['title']}"
            controller_content = "\n\n".join(
                f"=== {fp} ===\n{content}" for fp, content in files["controllers"]
            )[:60000]
            service_content = "\n\n".join(
                f"=== {fp} ===\n{content}" for fp, content in files["services"]
            )[:60000]

            cached = _round_cache_read(job, page_id, "round1_api.md")
            if cached:
                api_analysis = cached
                logger.info(f"[{job_id}] Round 1 (API) cache hit for {page_info['title']}: {len(cached)} chars")
            elif controller_content or service_content:
                r1_template = wiki_prompts.load("round1_api")
                r1_prompt = r1_template.format(
                    page_title=page_info["title"],
                    controller_content=controller_content or "(no controllers found)",
                    service_content=service_content or "(no services found)",
                )
                api_analysis = await call_llm(request.provider, request.model, append_guidance(r1_prompt, job.guidance), cwd=repo_path)
                logger.info(f"[{job_id}] Round 1 (API) done for {page_info['title']}: {len(api_analysis)} chars")
                _round_cache_save(job, page_id, "round1_api.md", api_analysis)
            else:
                api_analysis = "(No controllers or services found for this module)"

            # --- Round 2: Data Model ---
            job.current_step = f"Analyzing data model: {page_info['title']}"
            entity_content = "\n\n".join(
                f"=== {fp} ===\n{content}" for fp, content in files["entities"]
            )[:40000]
            enum_content = "\n\n".join(
                f"=== {fp} ===\n{content}" for fp, content in files["enums"]
            )[:20000]
            dto_content = "\n\n".join(
                f"=== {fp} ===\n{content}" for fp, content in files["dtos"]
            )[:40000]

            cached = _round_cache_read(job, page_id, "round2_data.md")
            if cached:
                data_model_analysis = cached
                logger.info(f"[{job_id}] Round 2 (data model) cache hit for {page_info['title']}: {len(cached)} chars")
            elif entity_content or enum_content or dto_content:
                r2_template = wiki_prompts.load("round2_data_model")
                r2_prompt = r2_template.format(
                    page_title=page_info["title"],
                    entity_content=entity_content or "(no entities found)",
                    enum_content=enum_content or "(no enums found)",
                    dto_content=dto_content or "(no DTOs found)",
                )
                data_model_analysis = await call_llm(request.provider, request.model, append_guidance(r2_prompt, job.guidance), cwd=repo_path)
                logger.info(f"[{job_id}] Round 2 (data model) done for {page_info['title']}: {len(data_model_analysis)} chars")
                _round_cache_save(job, page_id, "round2_data.md", data_model_analysis)
            else:
                data_model_analysis = "(No entities, enums, or DTOs found for this module)"

            # Placeholder kept so Round 4's prompt still has a {rag_context}
            # substitution target. RAG was removed when we locked to
            # claude-code-subscription — the LLM's own Read/Grep/Glob tools
            # supersede it.
            rag_context = ""

            # --- Round 3: Cross-module relations ---
            relations_analysis = "(No cross-module data available)"
            catalog_text = "(No page catalog available)"
            if callgraph and page_catalog:
                from api.wiki_analysis import format_callgraph_for_page
                job.current_step = f"Analyzing relations: {page_info['title']}"
                page_pkgs = page_info.get("packages", [])
                callgraph_context = format_callgraph_for_page(page_pkgs, callgraph, page_catalog)
                catalog_text = '\n'.join(f"- [{title}](./{ pid}.md) — packages: {pkg}"
                                         for pkg, (pid, title) in page_catalog.items() if pkg)

                cached = _round_cache_read(job, page_id, "round3_relations.md")
                if cached:
                    relations_analysis = cached
                    logger.info(f"[{job_id}] Round 3 (relations) cache hit for {page_info['title']}: {len(cached)} chars")
                elif callgraph_context and callgraph_context != "(No cross-module dependencies detected)":
                    r3_template = wiki_prompts.load("round3_relations")
                    r3_prompt = r3_template.format(
                        page_title=page_info["title"],
                        callgraph_context=callgraph_context,
                        page_catalog=catalog_text,
                    )
                    relations_analysis = await call_llm(request.provider, request.model, append_guidance(r3_prompt, job.guidance), cwd=repo_path)
                    logger.info(f"[{job_id}] Round 3 (relations) done for {page_info['title']}: {len(relations_analysis)} chars")
                    _round_cache_save(job, page_id, "round3_relations.md", relations_analysis)

            # --- Round 4: Compose final page ---
            job.current_step = f"Writing: {page_info['title']}"
            cached = _round_cache_read(job, page_id, "round4_compose.md")
            if cached:
                content = cached
                logger.info(f"[{job_id}] Round 4 (compose) cache hit for {page_info['title']}: {len(cached)} chars")
            else:
                r4_template = wiki_prompts.load("round4_compose")
                r4_prompt = r4_template.format(
                    page_title=page_info["title"],
                    api_analysis=api_analysis[:40000],
                    data_model_analysis=data_model_analysis[:30000],
                    relations_analysis=relations_analysis[:20000],
                    rag_context=rag_context[:15000],
                    source_files_list=source_files_list,
                    language_name=get_language_name(request.language),
                    page_catalog=catalog_text,
                )
                content = await call_llm(request.provider, request.model, append_guidance(r4_prompt, job.guidance), cwd=repo_path)
                logger.info(f"[{job_id}] Round 4 (compose) done for {page_info['title']}: {len(content)} chars")
                _round_cache_save(job, page_id, "round4_compose.md", content)

            # --- Round 5: Enhancement (if thin) ---
            if len(content) < 15000 and total_files > 5:
                job.current_step = f"Enhancing: {page_info['title']}"
                cached = _round_cache_read(job, page_id, "round5_enhance.md")
                if cached:
                    content = cached
                    logger.info(f"[{job_id}] Round 5 (enhance) cache hit for {page_info['title']}: {len(cached)} chars")
                else:
                    enhance_template = wiki_prompts.load("page_enhance")
                    enhance_prompt = enhance_template.format(
                        current_content=content,
                        additional_context=rag_context[:20000],
                        language_name=get_language_name(request.language),
                    )
                    content = await call_llm(request.provider, request.model, append_guidance(enhance_prompt, job.guidance), cwd=repo_path)
                    logger.info(f"[{job_id}] Enhancement done for {page_info['title']}: {len(content)} chars")
                    _round_cache_save(job, page_id, "round5_enhance.md", content)

            # Save result
            job.pages[page_id].status = "completed"
            job.pages[page_id].content = content

            for p in job.wiki_structure["pages"]:
                if p["id"] == page_id:
                    p["content"] = content
                    break

            job.pages_completed += 1
            job.progress_pct = 0.3 + 0.6 * (job.pages_completed / job.pages_total)
            job.updated_at = __import__('time').time()
            _save_page_md(job, page_id, content)
            _save_manifest(job)
            logger.info(f"[{job_id}] Deep page completed: {page_info['title']} ({job.pages_completed}/{job.pages_total})")

        except (RateLimitError, RetryableError):
            # Quota wall / transient infra is a JOB pause, never a page
            # failure. Reset the page so resume regenerates it, and raise so
            # the executor transitions the job to RATE_LIMITED. Containing
            # this per page burned pages 7-13 of nacos-cli in one 15-second
            # fast-fail storm (job 7a804cb0, 2026-07-02).
            job.pages[page_id].status = "pending"
            job.pages[page_id].error = None
            raise
        except Exception as e:
            logger.error(f"[{job_id}] Deep page generation failed for {page_id}: {e}", exc_info=True)
            job.pages[page_id].status = "failed"
            job.pages[page_id].error = str(e)


# ---------------------------------------------------------------------------
# Phase 4: Cross-reference page generation
# ---------------------------------------------------------------------------

CROSS_CUTTING_SECTION_ID = "section-cross-cutting"


_SYNTH_TITLES = {
    "architecture-overview": "Architecture Overview",
    "api-reference": "API Reference",
    "business-flows": "Business Flows",
    "data-aggregation-patterns": "Data Aggregation Patterns",
}


def _upsert_structure_page(job, page_id: str, title: str, content: str,
                           insert_first: bool = False) -> None:
    """Insert the synthesis page into wiki_structure, or refresh the CONTENT
    of an entry that already exists (stale from a prior failed pass) —
    append-only left retried pages carrying their old stub in memory."""
    for p in job.wiki_structure["pages"]:
        if p["id"] == page_id:
            p["content"] = content
            return
    entry = {
        "id": page_id, "title": title, "content": content,
        "filePaths": [], "importance": "high",
        "relatedPages": ([p["id"] for p in job.wiki_structure["pages"][1:5]]
                         if insert_first else []),
    }
    if insert_first:
        job.wiki_structure["pages"].insert(0, entry)
    else:
        job.wiki_structure["pages"].append(entry)


def _attach_to_cross_cutting(job, page_id: str) -> None:
    """Ensure the manifest has a 'Cross-cutting' section claiming this synthesis page.

    Without this, synthesis pages (Architecture Overview / API Reference / Business Flows /
    Data Aggregation Patterns) become orphans — in wiki_structure.pages but not in any
    section.pages list — so they're invisible in the frontend tree view.
    """
    ws = job.wiki_structure
    if not ws:
        return
    sections = ws.setdefault("sections", [])
    root = ws.setdefault("rootSections", [s["id"] for s in sections])
    section = next((s for s in sections if s["id"] == CROSS_CUTTING_SECTION_ID), None)
    if section is None:
        section = {
            "id": CROSS_CUTTING_SECTION_ID,
            "title": "Cross-cutting",
            "pages": [],
        }
        sections.insert(0, section)
        if CROSS_CUTTING_SECTION_ID not in root:
            root.insert(0, CROSS_CUTTING_SECTION_ID)
    if page_id not in section["pages"]:
        section["pages"].append(page_id)


async def generate_cross_references(
    job_id: str, job, analysis_report: str, request,
    callgraph: Dict[str, Any] = None,
    page_catalog: Dict[str, tuple] = None,
    repo_path: Optional[str] = None,
):
    """Generate Architecture Overview, Business Flows, and API Reference pages."""
    from api.wiki_generator import PageStatus, _save_manifest, _save_page_md, MIN_PAGE_CHARS
    import json as _json

    logger.info(f"[{job_id}] Generating cross-reference pages")

    def _synth_already_done(synth_id: str) -> bool:
        """Skip a synthesis page if it's already saved on disk with full content."""
        existing = wiki_storage.read_page(
            job.owner, job.repo, job.repo_type, job.language, synth_id,
            getattr(job, "branch", None), getattr(job, "subfolder", ""),
        )
        if existing and len(existing) >= MIN_PAGE_CHARS:
            # Restore FULL state, not just job.pages: a crash between the
            # page save and the manifest save leaves the page on disk but
            # absent from wiki_structure — skipping without upserting would
            # orphan it from navigation forever (codex round-4).
            title = next(
                (p.get("title", synth_id) for p in job.wiki_structure["pages"] if p["id"] == synth_id),
                _SYNTH_TITLES.get(synth_id, synth_id),
            )
            _upsert_structure_page(
                job, synth_id, title, existing,
                insert_first=(synth_id == "architecture-overview"))
            if synth_id not in job.pages:
                job.pages[synth_id] = PageStatus(
                    page_id=synth_id, title=title,
                    status="completed", content=existing,
                )
            _attach_to_cross_cutting(job, synth_id)
            logger.info(f"[{job_id}] Skipping already-present synthesis page: {synth_id}")
            return True
        return False

    from api.wiki_postprocess import extract_page_digest

    # Semantic digest per page — a head slice would return the page's
    # leading <details> source-file list, not its substance.
    page_summaries = []
    for pid, ps in job.pages.items():
        if ps.status == "completed" and ps.content:
            digest = extract_page_digest(ps.content, max_chars=500)
            if digest:
                page_summaries.append(f"- **{ps.title}**: {digest}")
            else:
                page_summaries.append(f"- **{ps.title}**")

    # Build catalog text for prompts
    catalog_text = ""
    if page_catalog:
        catalog_text = '\n'.join(f"- [{title}](./{pid}.md) — package: {pkg}"
                                 for pkg, (pid, title) in page_catalog.items())

    # Callgraph summary for prompts
    callgraph_summary = ""
    if callgraph:
        cg_lines = []
        for pkg, deps in callgraph.items():
            calls = deps.get("calls", [])
            called_by = deps.get("called_by", [])
            if calls or called_by:
                cg_lines.append(f"{pkg}: calls=[{','.join(calls)}] called_by=[{','.join(called_by)}]")
        callgraph_summary = '\n'.join(cg_lines)

    # Architecture Overview
    arch_page_id = "architecture-overview"
    if not _synth_already_done(arch_page_id):
        try:
            job.current_step = "Generating Architecture Overview"
            job.updated_at = __import__('time').time()
            arch_template = wiki_prompts.load("arch_overview")
            arch_prompt = arch_template.format(
                project_title=job.wiki_structure["title"],
                page_summaries='\n'.join(page_summaries),
                callgraph_summary=callgraph_summary or "(No callgraph data)",
                page_catalog=catalog_text or "(No page catalog)",
                language_name=get_language_name(request.language),
            )
            arch_content = await call_llm(request.provider, request.model, append_guidance(arch_prompt, job.guidance), cwd=repo_path)

            # Save FIRST (floor-validates) — a refused stub must leave no
            # trace in wiki_structure/pages/counters (codex: poisoned state).
            _save_page_md(job, arch_page_id, arch_content)
            _upsert_structure_page(job, arch_page_id, "Architecture Overview",
                                   arch_content, insert_first=True)
            job.pages[arch_page_id] = PageStatus(
                page_id=arch_page_id, title="Architecture Overview",
                status="completed", content=arch_content
            )
            job.pages_total += 1
            job.pages_completed += 1
            _attach_to_cross_cutting(job, arch_page_id)
            _save_manifest(job)
            logger.info(f"[{job_id}] Architecture Overview generated: {len(arch_content)} chars")
        except (RateLimitError, RetryableError):
            raise  # quota wall pauses the JOB — never costs a page
        except Exception as e:
            # Contained: one bad synthesis page must not abort the
            # module and starve the pages after it (live finding:
            # common lost business-flows + data-aggregation when
            # api-reference came back below the size floor,
            # 2026-07-02). The completion audit / next resume
            # retries it.
            logger.error(f"[{job_id}] synthesis page {arch_page_id} "
                         f"failed; continuing: {e}")

    # API Reference
    api_page_id = "api-reference"
    if not _synth_already_done(api_page_id):
        try:
            job.current_step = "Generating API Reference"
            job.updated_at = __import__('time').time()

            endpoint_lines = [line.strip() for line in analysis_report.split('\n')
                              if re.match(r'\s*(GET|POST|PUT|DELETE|PATCH|ANY)\s+/', line)]
            endpoint_list = '\n'.join(endpoint_lines) if endpoint_lines else "No REST endpoints found in analysis."

            api_template = wiki_prompts.load("api_reference")
            api_prompt = api_template.format(
                endpoint_list=endpoint_list,
                language_name=get_language_name(request.language),
            )
            api_content = await call_llm(request.provider, request.model, append_guidance(api_prompt, job.guidance), cwd=repo_path)

            _save_page_md(job, api_page_id, api_content)   # save-first
            _upsert_structure_page(job, api_page_id, "API Reference",
                                   api_content)
            job.pages[api_page_id] = PageStatus(
                page_id=api_page_id, title="API Reference",
                status="completed", content=api_content
            )
            job.pages_total += 1
            job.pages_completed += 1
            _attach_to_cross_cutting(job, api_page_id)
            _save_manifest(job)
            logger.info(f"[{job_id}] API Reference generated: {len(api_content)} chars")
        except (RateLimitError, RetryableError):
            raise  # quota wall pauses the JOB — never costs a page
        except Exception as e:
            # Contained: one bad synthesis page must not abort the
            # module and starve the pages after it (live finding:
            # common lost business-flows + data-aggregation when
            # api-reference came back below the size floor,
            # 2026-07-02). The completion audit / next resume
            # retries it.
            logger.error(f"[{job_id}] synthesis page {api_page_id} "
                         f"failed; continuing: {e}")

    # Business Flows
    flows_page_id = "business-flows"
    # Restore-check FIRST: _synth_already_done re-attaches a disk-present
    # page to structure/navigation even when the callgraph is empty this
    # pass (codex round-5 — the old order orphaned it); generation itself
    # still requires a callgraph.
    if not _synth_already_done(flows_page_id) and callgraph_summary:
        try:
            job.current_step = "Generating Business Flows"
            job.updated_at = __import__('time').time()
            flows_template = wiki_prompts.load("business_flows")
            flows_prompt = flows_template.format(
                project_title=job.wiki_structure["title"],
                page_summaries='\n'.join(page_summaries),
                callgraph_summary=callgraph_summary,
                page_catalog=catalog_text,
                language_name=get_language_name(request.language),
            )
            flows_content = await call_llm(request.provider, request.model, append_guidance(flows_prompt, job.guidance), cwd=repo_path)

            _save_page_md(job, flows_page_id, flows_content)   # save-first
            _upsert_structure_page(job, flows_page_id, "Business Flows",
                                   flows_content)
            job.pages[flows_page_id] = PageStatus(
                page_id=flows_page_id, title="Business Flows",
                status="completed", content=flows_content
            )
            job.pages_total += 1
            job.pages_completed += 1
            _attach_to_cross_cutting(job, flows_page_id)
            _save_manifest(job)
            logger.info(f"[{job_id}] Business Flows generated: {len(flows_content)} chars")
        except (RateLimitError, RetryableError):
            raise  # quota wall pauses the JOB — never costs a page
        except Exception as e:
            # Contained: one bad synthesis page must not abort the
            # module and starve the pages after it (live finding:
            # common lost business-flows + data-aggregation when
            # api-reference came back below the size floor,
            # 2026-07-02). The completion audit / next resume
            # retries it.
            logger.error(f"[{job_id}] synthesis page {flows_page_id} "
                         f"failed; continuing: {e}")

    # Data Aggregation Patterns page (Fix C)
    await _generate_data_aggregation_page(
        job_id, job, request,
        page_summaries=page_summaries,
        page_catalog_text=catalog_text,
        repo_path=repo_path,
    )

    # Phase 6: Page revision pass (cross-page knowledge propagation)
    await _revise_all_pages(job_id, job, request, callgraph or {}, page_catalog or {}, repo_path=repo_path)

    # INDEX page (programmatic, no LLM)
    from api.wiki_postprocess import generate_index_page, backfill_cross_links
    job.current_step = "Generating INDEX"
    job.updated_at = __import__('time').time()
    generate_index_page(job.owner, job.repo, job.repo_type, job.language,
                        getattr(job, "branch", None))

    # Backfill cross-links across all pages
    if page_catalog:
        job.current_step = "Backfilling cross-links"
        backfill_cross_links(job.owner, job.repo, job.repo_type, job.language,
                             page_catalog, getattr(job, "branch", None))

    logger.info(f"[{job_id}] Cross-reference generation complete")


# ---------------------------------------------------------------------------
# Data Aggregation Patterns page (Fix C)
# ---------------------------------------------------------------------------

async def _generate_data_aggregation_page(
    job_id: str, job, request,
    page_summaries: List[str],
    page_catalog_text: str,
    repo_path: Optional[str] = None,
):
    """
    Generate a Data Aggregation Patterns page that documents transitive
    reference walking (how containers like install payloads, export snapshots,
    etc. collect their contents by walking graph references).
    """
    from api.wiki_generator import PageStatus, _save_manifest, _save_page_md, MIN_PAGE_CHARS
    import time as _time

    agg_page_id = "data-aggregation-patterns"

    # Idempotency — skip if already saved with full content.
    existing = wiki_storage.read_page(
        job.owner, job.repo, job.repo_type, job.language, agg_page_id,
        getattr(job, "branch", None), getattr(job, "subfolder", ""),
    )
    if existing and len(existing) >= MIN_PAGE_CHARS:
        # Restore FULL state (structure + cross-cutting), mirroring
        # _synth_already_done — see codex round-4 orphan scenario.
        _upsert_structure_page(job, agg_page_id, "Data Aggregation Patterns",
                               existing)
        if agg_page_id not in job.pages:
            job.pages[agg_page_id] = PageStatus(
                page_id=agg_page_id, title="Data Aggregation Patterns",
                status="completed", content=existing,
            )
        _attach_to_cross_cutting(job, agg_page_id)
        logger.info(f"[{job_id}] Skipping already-present synthesis page: {agg_page_id}")
        return

    job.current_step = "Generating Data Aggregation Patterns"
    job.updated_at = _time.time()

    # Build an entity index by scanning all pages for entity names mentioned
    # in the "Core Data Model" or "Data Model" sections. Falls back to page
    # title + short summary per module.
    entity_index_lines = []
    for pid, ps in job.pages.items():
        if ps.status != "completed" or not ps.content:
            continue
        # Use text anchored at a "data model" heading when present; otherwise
        # a semantic digest (a head slice would be the <details> file list).
        content = ps.content
        marker_idx = content.lower().find("data model")
        if marker_idx > 0:
            snippet = content[marker_idx:marker_idx + 800].replace("\n", " ")[:400]
        else:
            from api.wiki_postprocess import extract_page_digest
            snippet = extract_page_digest(content, max_chars=400)
        entity_index_lines.append(f"- {ps.title}: {snippet}...")
    entity_index = "\n".join(entity_index_lines)

    prompt_template = wiki_prompts.load("data_aggregation")
    prompt = prompt_template.format(
        project_title=job.wiki_structure.get("title", "Project"),
        page_summaries="\n".join(page_summaries),
        entity_index=entity_index[:40000],
        page_catalog=page_catalog_text,
        language_name=get_language_name(request.language),
    )

    try:
        content = await call_llm(request.provider, request.model, append_guidance(prompt, job.guidance), cwd=repo_path)
        _save_page_md(job, agg_page_id, content)   # save-first (floor guard)
    except (RateLimitError, RetryableError):
        raise  # quota wall pauses the JOB — never costs a page
    except Exception as e:
        logger.error(f"[{job_id}] Data Aggregation Patterns page generation failed: {e}")
        return

    _upsert_structure_page(job, agg_page_id, "Data Aggregation Patterns",
                           content)
    job.pages[agg_page_id] = PageStatus(
        page_id=agg_page_id,
        title="Data Aggregation Patterns",
        status="completed",
        content=content,
    )
    job.pages_total += 1
    job.pages_completed += 1
    _attach_to_cross_cutting(job, agg_page_id)
    _save_manifest(job)
    logger.info(f"[{job_id}] Data Aggregation Patterns page generated: {len(content)} chars")


# ---------------------------------------------------------------------------
# Phase 6: Page revision pass (cross-page knowledge propagation)
# ---------------------------------------------------------------------------

async def _revise_all_pages(
    job_id: str, job, request,
    callgraph: Dict[str, Any],
    page_catalog: Dict[str, tuple],
    repo_path: Optional[str] = None,
):
    """
    Two-pass revision:
    Pass 1: Extract key facts from each page (warnings, contracts, gotchas)
    Pass 2: Revise each page with its neighbors' key facts
    """
    from api.wiki_generator import _save_page_md, _save_manifest
    import time as _time

    pages = job.wiki_structure.get("pages", [])
    completed_pages = {pid: ps for pid, ps in job.pages.items()
                       if ps.status == "completed" and ps.content}

    if len(completed_pages) < 3:
        logger.info(f"[{job_id}] Skipping revision pass — too few pages ({len(completed_pages)})")
        return

    logger.info(f"[{job_id}] Phase 6: Revision pass — {len(completed_pages)} pages")

    # --- Pass 1: Extract key facts from each page ---
    job.current_step = "Extracting key facts from all pages"
    job.updated_at = _time.time()

    extract_template = wiki_prompts.load("extract_key_facts")
    key_facts: Dict[str, str] = {}  # page_id → bullet list of facts

    for pid, ps in completed_pages.items():
        if pid in ("architecture-overview", "api-reference", "business-flows", "INDEX"):
            continue  # Skip synthesized pages

        job.current_step = f"Extracting facts: {ps.title}"
        job.updated_at = _time.time()

        cached_facts = _round_cache_read(job, pid, "facts.md")
        if cached_facts:
            key_facts[pid] = cached_facts
            logger.info(f"[{job_id}] Facts cache hit for {ps.title}: {len(cached_facts)} chars")
            continue

        prompt = extract_template.format(
            page_title=ps.title,
            page_content=ps.content[:20000],  # Cap to avoid huge prompts
        )
        try:
            facts = await call_llm(request.provider, request.model, append_guidance(prompt, job.guidance), cwd=repo_path)
            key_facts[pid] = facts
            logger.info(f"[{job_id}] Extracted facts from {ps.title}: {len(facts)} chars")
            _round_cache_save(job, pid, "facts.md", facts)
        except (RateLimitError, RetryableError):
            raise  # quota wall pauses the JOB (resume re-enters Phase 6)
        except Exception as e:
            logger.warning(f"[{job_id}] Failed to extract facts from {ps.title}: {e}")
            key_facts[pid] = ""

    logger.info(f"[{job_id}] Pass 1 complete: extracted facts from {len(key_facts)} pages")

    # Build package → page_id mapping for neighbor lookup
    pkg_to_page: Dict[str, str] = {}
    for p in pages:
        for pkg in p.get("packages", []):
            pkg_to_page[pkg] = p["id"]

    # Build catalog text
    catalog_text = '\n'.join(f"- [{title}](./{pid}.md) — package: {pkg}"
                             for pkg, (pid, title) in page_catalog.items())

    # Read business flows page for references
    business_flows_content = ""
    flows_ps = completed_pages.get("business-flows")
    if flows_ps and flows_ps.content:
        business_flows_content = flows_ps.content[:5000]

    # --- Pass 2: Revise each page with neighbors' facts ---
    revise_template = wiki_prompts.load("revise_page")
    revised_count = 0
    skipped_no_neighbors = 0

    for pid, ps in completed_pages.items():
        if pid in ("architecture-overview", "api-reference", "business-flows", "INDEX"):
            continue

        # Skip if this page was already revised in a prior run (the marker
        # is touched after a successful revise write below).
        if wiki_storage.has_revised_marker(
            job.owner, job.repo, job.repo_type, job.language, pid,
            getattr(job, "branch", None), getattr(job, "subfolder", ""),
        ):
            logger.info(f"[{job_id}] Skipping already-revised page: {ps.title}")
            revised_count += 1
            continue

        job.current_step = f"Revising: {ps.title}"
        job.updated_at = _time.time()

        # Find this page's neighbor pages via callgraph
        page_pkgs = []
        for p in pages:
            if p["id"] == pid:
                page_pkgs = p.get("packages", [])
                break

        neighbor_pids = set()
        for pkg in page_pkgs:
            deps = callgraph.get(pkg, {})
            for target_pkg in deps.get("calls", []):
                target_pid = pkg_to_page.get(target_pkg)
                if target_pid and target_pid != pid:
                    neighbor_pids.add(target_pid)
            for caller_pkg in deps.get("called_by", []):
                caller_pid = pkg_to_page.get(caller_pkg)
                if caller_pid and caller_pid != pid:
                    neighbor_pids.add(caller_pid)

        # Assemble neighbor facts
        neighbor_facts_parts = []
        for npid in neighbor_pids:
            n_ps = completed_pages.get(npid)
            facts = key_facts.get(npid, "")
            if n_ps and facts:
                neighbor_facts_parts.append(f"### From [{n_ps.title}](./{npid}.md):\n{facts}")

        if not neighbor_facts_parts:
            # No callgraph neighbors → nothing to cross-reference. The
            # Phase-4 page is already final, so mark it done (distinct
            # reason) instead of leaving it unmarked — otherwise the
            # resume "fully complete" check never passes for this module
            # and Phase 5 is re-run (regenerating synthesis pages with
            # real LLM calls) on every resume. Not counted as "revised"
            # so the log stays truthful.
            logger.debug(
                f"[{job_id}] No neighbor facts for {ps.title} — marking "
                f"final (nothing to cross-reference)"
            )
            wiki_storage.touch_revised_marker(
                job.owner, job.repo, job.repo_type, job.language, pid,
                reason="skipped:no-neighbors",
                branch=getattr(job, "branch", None),
                subfolder=getattr(job, "subfolder", ""),
            )
            skipped_no_neighbors += 1
            continue

        neighbor_facts = '\n\n'.join(neighbor_facts_parts)

        # Find business flows mentioning this page
        flows_refs = ""
        if business_flows_content:
            # Simple: check if page title appears in the flows page
            if ps.title.lower() in business_flows_content.lower():
                flows_refs = f"This module appears in [Business Flows](./business-flows.md). See the flows page for sequence diagrams."

        prompt = revise_template.format(
            page_title=ps.title,
            page_content=ps.content[:30000],
            neighbor_facts=neighbor_facts[:10000],
            business_flows_refs=flows_refs or "(No business flows reference this module directly)",
            page_catalog=catalog_text,
        )

        try:
            revised_content = await call_llm(request.provider, request.model, append_guidance(prompt, job.guidance), cwd=repo_path)
            if len(revised_content) > len(ps.content) * 0.8:  # Sanity check: revision shouldn't shrink page drastically
                # Save FIRST — a write failure is contained below, and the
                # in-memory page/manifest must keep the last SAVED content
                # (codex round-3: mutating before save poisoned the manifest
                # with an unsaved revision).
                _save_page_md(job, pid, revised_content)
                ps.content = revised_content
                # Update in wiki_structure too
                for p in job.wiki_structure["pages"]:
                    if p["id"] == pid:
                        p["content"] = revised_content
                        break
                wiki_storage.touch_revised_marker(
                    job.owner, job.repo, job.repo_type, job.language, pid,
                    branch=getattr(job, "branch", None),
                    subfolder=getattr(job, "subfolder", ""),
                )
                revised_count += 1
                logger.info(f"[{job_id}] Revised {ps.title}: {len(revised_content)} chars (was {len(ps.content)})")
            else:
                logger.warning(f"[{job_id}] Revision for {ps.title} was too short ({len(revised_content)} vs {len(ps.content)}), keeping original")
        except (RateLimitError, RetryableError):
            raise  # quota wall pauses the JOB (resume re-enters Phase 6)
        except Exception as e:
            logger.warning(f"[{job_id}] Failed to revise {ps.title}: {e}")

    _save_manifest(job)
    logger.info(
        f"[{job_id}] Phase 6 complete: revised {revised_count}/"
        f"{len(completed_pages)} pages "
        f"({skipped_no_neighbors} marked final — no callgraph neighbors)"
    )
