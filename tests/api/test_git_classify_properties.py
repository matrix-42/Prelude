"""Property-based tests for git-pull stderr AUTH classification.

Target: `api.git_log._classify_pull_failure(stderr, *, had_token)` and its
three marker tuples. The classifier is a pure function, so its contract is a
good fit for Hypothesis. The properties below are derived from the actual
source semantics (verified against `git_log.py`), which are:

    s = (stderr or "").lower()
    if any AUTH marker in s:                     -> AUTH_OR_PERMISSION
    if had_token and any AUTH_IF_TOKEN in s:     -> AUTH_OR_PERMISSION
    if any BENIGN marker in s:                   -> SKIPPED
    else:                                        -> FAILED

Key consequences exercised here:
- None-safe and total: any input returns a PullStatus, never raises.
- Depends only on `stderr.lower()` (case-insensitive).
- AUTH markers are checked first and unconditionally -> they always win.
- AUTH_IF_TOKEN markers upgrade to AUTH only when had_token is True.
- Setting had_token True can only ADD an AUTH verdict, never remove one.
- The classifier never returns OK (that is reserved for rc == 0 in `pull`).
"""
from __future__ import annotations

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from api.git_log import (
    PullStatus,
    _AUTH_IF_TOKEN_MARKERS,
    _AUTH_PULL_MARKERS,
    _BENIGN_PULL_MARKERS,
    _classify_pull_failure,
)

pytestmark = pytest.mark.unit


# Bounded profile so the whole file runs in a couple of seconds while still
# sampling the marker space broadly. `filter_too_much` is suppressed because
# the marker-free `JUNK` strategy uses a .filter() (rejection rate is tiny in
# practice, but the guard keeps CI deterministic).
settings.register_profile(
    "git_classify",
    max_examples=200,
    deadline=None,
    suppress_health_check=[HealthCheck.filter_too_much],
)
settings.load_profile("git_classify")


ALL_MARKERS = (
    *_AUTH_PULL_MARKERS,
    *_AUTH_IF_TOKEN_MARKERS,
    *_BENIGN_PULL_MARKERS,
)

# NUL appears in no marker, so wrapping an embedded marker in NUL guarantees
# that no marker phrase can span the junk<->marker boundary. Combined with junk
# that is itself marker-free, the ONLY marker substrings present in a built
# string are exactly the ones we deliberately embed.
SEP = "\x00"
assert all(SEP not in m for m in ALL_MARKERS)

# Arbitrary text: full unicode incl. control chars and NUL, minus lone
# surrogates (category Cs), which are not meaningful stderr content.
_ANY_CHAR = st.characters(
    min_codepoint=0, max_codepoint=0x10FFFF, exclude_categories=("Cs",)
)
ANY_TEXT = st.text(alphabet=_ANY_CHAR, max_size=300)

# ASCII round-trips perfectly under upper()/lower()/swapcase(), so it is the
# correct domain for the strict case-invariance property.
ASCII_TEXT = st.text(
    alphabet=st.characters(min_codepoint=0, max_codepoint=0x7F), max_size=300
)


def _contains_no_marker(s: str) -> bool:
    lo = s.lower()
    return all(m not in lo for m in ALL_MARKERS)


# Junk guaranteed marker-free (case-insensitively).
JUNK = st.text(alphabet=_ANY_CHAR, max_size=120).filter(_contains_no_marker)

# Case transforms that all preserve `.lower()` for an ASCII marker, so the
# classifier (which lowercases) still matches the embedded marker.
_CASE_TX = st.sampled_from(
    [
        lambda x: x,
        lambda x: x.upper(),
        lambda x: x.title(),
        lambda x: x.swapcase(),
    ]
)


def _embed(pre: str, marker: str, post: str) -> str:
    """Embed `marker` between NUL-delimited marker-free junk."""
    return pre + SEP + marker + SEP + post


# Text that is guaranteed to classify AUTH under had_token=False (an
# unconditional AUTH marker is embedded).
AUTH_TEXT = st.builds(
    _embed, JUNK, st.sampled_from(_AUTH_PULL_MARKERS), JUNK
)
MIXED_TEXT = st.one_of(ANY_TEXT, AUTH_TEXT)


# ---------------------------------------------------------------------------
# Totality / robustness
# ---------------------------------------------------------------------------

@given(text=ANY_TEXT, had_token=st.booleans())
def test_totality_never_raises_returns_member(text, had_token):
    result = _classify_pull_failure(text, had_token=had_token)
    assert isinstance(result, PullStatus)
    # The failure classifier never yields OK (only rc==0 in pull() does).
    assert result in (
        PullStatus.AUTH_OR_PERMISSION,
        PullStatus.SKIPPED,
        PullStatus.FAILED,
    )


@pytest.mark.parametrize(
    "bad",
    [None, "", "   ", "\x00", "\n\t\r", "x" * 200_000],
)
@pytest.mark.parametrize("had_token", [False, True])
def test_totality_edge_inputs_are_failed(bad, had_token):
    # None / empty / whitespace / NUL / very-long junk all lack any marker,
    # so they fall through to FAILED without raising.
    result = _classify_pull_failure(bad, had_token=had_token)
    assert isinstance(result, PullStatus)
    assert result == PullStatus.FAILED


# ---------------------------------------------------------------------------
# Case-insensitivity
# ---------------------------------------------------------------------------

@given(text=ASCII_TEXT, had_token=st.booleans())
def test_case_invariant_ascii(text, had_token):
    base = _classify_pull_failure(text, had_token=had_token)
    assert _classify_pull_failure(text.upper(), had_token=had_token) == base
    assert _classify_pull_failure(text.lower(), had_token=had_token) == base
    assert _classify_pull_failure(text.swapcase(), had_token=had_token) == base


@given(text=ANY_TEXT, had_token=st.booleans())
def test_classification_depends_only_on_lowercase(text, had_token):
    # `.lower()` is idempotent, so this holds for arbitrary unicode too.
    assert _classify_pull_failure(text, had_token=had_token) == (
        _classify_pull_failure(text.lower(), had_token=had_token)
    )


# ---------------------------------------------------------------------------
# Marker embedding
# ---------------------------------------------------------------------------

@given(
    marker=st.sampled_from(_AUTH_PULL_MARKERS),
    tx=_CASE_TX,
    pre=JUNK,
    post=JUNK,
    had_token=st.booleans(),
)
def test_auth_marker_always_auth(marker, tx, pre, post, had_token):
    # Unconditional AUTH markers classify AUTH regardless of surrounding junk,
    # case, or had_token.
    s = _embed(pre, tx(marker), post)
    assert _classify_pull_failure(s, had_token=had_token) == (
        PullStatus.AUTH_OR_PERMISSION
    )


@given(
    marker=st.sampled_from(_BENIGN_PULL_MARKERS),
    tx=_CASE_TX,
    pre=JUNK,
    post=JUNK,
    had_token=st.booleans(),
)
def test_benign_marker_skipped(marker, tx, pre, post, had_token):
    # A benign marker with no AUTH / AUTH_IF_TOKEN marker present classifies
    # SKIPPED irrespective of had_token (no if-token marker to upgrade).
    s = _embed(pre, tx(marker), post)
    assert _classify_pull_failure(s, had_token=had_token) == PullStatus.SKIPPED


@given(junk=JUNK, had_token=st.booleans())
def test_no_marker_is_failed(junk, had_token):
    assert _classify_pull_failure(junk, had_token=had_token) == PullStatus.FAILED


# ---------------------------------------------------------------------------
# had_token behaviour (both poles + monotonicity)
# ---------------------------------------------------------------------------

@given(
    marker=st.sampled_from(_AUTH_IF_TOKEN_MARKERS),
    tx=_CASE_TX,
    pre=JUNK,
    post=JUNK,
)
def test_token_conditional_both_poles(marker, tx, pre, post):
    # An AUTH_IF_TOKEN marker with otherwise marker-free surroundings:
    #   had_token=True  -> AUTH (the token makes the 404-mask an auth signal)
    #   had_token=False -> FAILED (no benign marker present, so it falls
    #                              through; the if-token marker is inert)
    s = _embed(pre, tx(marker), post)
    assert _classify_pull_failure(s, had_token=True) == (
        PullStatus.AUTH_OR_PERMISSION
    )
    assert _classify_pull_failure(s, had_token=False) == PullStatus.FAILED


@given(text=MIXED_TEXT)
def test_had_token_only_adds_auth(text):
    without = _classify_pull_failure(text, had_token=False)
    with_token = _classify_pull_failure(text, had_token=True)
    # Monotonicity: an AUTH verdict without a token survives with one.
    if without == PullStatus.AUTH_OR_PERMISSION:
        assert with_token == PullStatus.AUTH_OR_PERMISSION
    # The ONLY way the two disagree is a non-AUTH result being upgraded to
    # AUTH, and only because an if-token marker is present.
    if with_token != without:
        assert without != PullStatus.AUTH_OR_PERMISSION
        assert with_token == PullStatus.AUTH_OR_PERMISSION
        assert any(m in text.lower() for m in _AUTH_IF_TOKEN_MARKERS)


# ---------------------------------------------------------------------------
# Precedence
# ---------------------------------------------------------------------------

@given(
    auth=st.sampled_from(_AUTH_PULL_MARKERS),
    benign=st.sampled_from(_BENIGN_PULL_MARKERS),
    auth_first=st.booleans(),
    pre=JUNK,
    mid=JUNK,
    post=JUNK,
    had_token=st.booleans(),
)
def test_precedence_auth_over_benign(
    auth, benign, auth_first, pre, mid, post, had_token
):
    # When both an AUTH and a BENIGN marker are present, AUTH wins regardless
    # of order in the string or had_token.
    if auth_first:
        s = pre + SEP + auth + SEP + mid + SEP + benign + SEP + post
    else:
        s = pre + SEP + benign + SEP + mid + SEP + auth + SEP + post
    assert _classify_pull_failure(s, had_token=had_token) == (
        PullStatus.AUTH_OR_PERMISSION
    )


@given(
    if_token=st.sampled_from(_AUTH_IF_TOKEN_MARKERS),
    benign=st.sampled_from(_BENIGN_PULL_MARKERS),
    pre=JUNK,
    mid=JUNK,
    post=JUNK,
)
def test_precedence_if_token_over_benign_depends_on_token(
    if_token, benign, pre, mid, post
):
    # Both an AUTH_IF_TOKEN and a BENIGN marker present:
    #   had_token=True  -> AUTH wins (if-token check precedes benign)
    #   had_token=False -> the if-token marker is inert, so BENIGN -> SKIPPED
    s = pre + SEP + if_token + SEP + mid + SEP + benign + SEP + post
    assert _classify_pull_failure(s, had_token=True) == (
        PullStatus.AUTH_OR_PERMISSION
    )
    assert _classify_pull_failure(s, had_token=False) == PullStatus.SKIPPED
