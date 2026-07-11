"""Property-based tests for wiki_llm's error-signal classifiers.

`_is_rate_limit(text, strict)` and `_is_transient_5xx(text)` are pure,
lowercased substring classifiers over signal tuples — the same shape as
git_log's pull-failure classifier. These properties pin their real
semantics: totality/robustness, case-insensitivity, marker-embedding, the
STRICT ⊆ FULL monotonicity, and the 429-vs-5xx non-overlap.
"""
from __future__ import annotations

import pytest
from hypothesis import given, settings, strategies as st

from api.wiki_llm import (
    _is_rate_limit,
    _is_transient_5xx,
    RATE_LIMIT_SIGNALS,
    RATE_LIMIT_SIGNALS_STRICT,
    TRANSIENT_5XX_SIGNALS,
)

pytestmark = pytest.mark.unit

# Bounded, self-contained profile (no global-profile clobber across files).
settings.register_profile("wiki_llm_classify", max_examples=200, deadline=None)
settings.load_profile("wiki_llm_classify")
BOUNDED = settings(max_examples=200, deadline=None)

# Every signal, lowercased — used to build guaranteed signal-FREE junk so a
# "no marker ⇒ False" property can't be defeated by an accidental substring.
_ALL_SIGNALS = tuple(
    s.lower()
    for s in (*RATE_LIMIT_SIGNALS, *RATE_LIMIT_SIGNALS_STRICT, *TRANSIENT_5XX_SIGNALS)
)
# Full rate-limit signals that are NOT in the strict subset (e.g. "429",
# "overloaded") — these must classify under non-strict only.
_FULL_ONLY = tuple(s for s in RATE_LIMIT_SIGNALS if s not in RATE_LIMIT_SIGNALS_STRICT)

# NUL is absent from every signal, so wrapping an embedded signal in NUL
# guarantees the surrounding junk can't fuse with it into a different match.
_SEP = "\x00"


def _signal_free(s: str) -> bool:
    lo = s.lower()
    return not any(sig in lo for sig in _ALL_SIGNALS)


junk = st.text(max_size=120).filter(_signal_free)


def _embed(junk_text: str, signal: str) -> str:
    return f"{junk_text}{_SEP}{signal}{_SEP}{junk_text}"


# ── STRICT ⊆ FULL invariant (guards the whole monotonicity family) ──────────

def test_strict_signals_are_a_subset_of_full():
    assert set(RATE_LIMIT_SIGNALS_STRICT).issubset(set(RATE_LIMIT_SIGNALS))


# ── Totality / robustness ───────────────────────────────────────────────────

@BOUNDED
@given(st.text())
def test_rate_limit_total(text):
    for strict in (False, True):
        assert _is_rate_limit(text, strict) in (True, False)


@BOUNDED
@given(st.text())
def test_transient_5xx_total(text):
    assert _is_transient_5xx(text) in (True, False)


@pytest.mark.parametrize("text", ["", " ", "\n", "\x00", "x" * 5000, "λüber—"])
def test_empty_and_edge_inputs(text):
    # No signal in any of these → both classifiers return False, never raise.
    assert _is_rate_limit(text) is False
    assert _is_rate_limit(text, strict=True) is False
    assert _is_transient_5xx(text) is False


# ── Case-insensitivity ──────────────────────────────────────────────────────

@BOUNDED
@given(junk, st.sampled_from(RATE_LIMIT_SIGNALS))
def test_rate_limit_case_insensitive(j, sig):
    s = _embed(j, sig)
    assert _is_rate_limit(s) == _is_rate_limit(s.upper()) == _is_rate_limit(s.swapcase())
    assert _is_rate_limit(s) is True


@BOUNDED
@given(junk, st.sampled_from(TRANSIENT_5XX_SIGNALS))
def test_transient_5xx_case_insensitive(j, sig):
    s = _embed(j, sig)
    assert _is_transient_5xx(s) == _is_transient_5xx(s.upper()) == _is_transient_5xx(s.swapcase())
    assert _is_transient_5xx(s) is True


# ── Marker-embedding: any signal in signal-free junk classifies ─────────────

@BOUNDED
@given(junk, st.sampled_from(RATE_LIMIT_SIGNALS))
def test_any_rate_limit_signal_matches_nonstrict(j, sig):
    assert _is_rate_limit(_embed(j, sig)) is True


@BOUNDED
@given(junk, st.sampled_from(TRANSIENT_5XX_SIGNALS))
def test_any_5xx_signal_matches(j, sig):
    assert _is_transient_5xx(_embed(j, sig)) is True


@BOUNDED
@given(junk)
def test_no_signal_is_false(j):
    assert _is_rate_limit(j) is False
    assert _is_rate_limit(j, strict=True) is False
    assert _is_transient_5xx(j) is False


# ── STRICT ⊆ FULL monotonicity, both poles ──────────────────────────────────

@BOUNDED
@given(st.text())
def test_strict_implies_nonstrict(text):
    # Anything the strict check flags, the non-strict check must also flag.
    if _is_rate_limit(text, strict=True):
        assert _is_rate_limit(text, strict=False)


@BOUNDED
@given(junk, st.sampled_from(RATE_LIMIT_SIGNALS_STRICT))
def test_strict_signal_matches_both(j, sig):
    s = _embed(j, sig)
    assert _is_rate_limit(s, strict=True) is True
    assert _is_rate_limit(s, strict=False) is True


@BOUNDED
@given(junk, st.sampled_from(_FULL_ONLY))
def test_full_only_signal_matches_nonstrict_only(j, sig):
    s = _embed(j, sig)
    assert _is_rate_limit(s, strict=False) is True
    assert _is_rate_limit(s, strict=True) is False


# ── 429/529 are rate-limit, never counted as a transient 5xx ────────────────

@pytest.mark.parametrize("code", ["429", "529"])
def test_rate_limit_codes_are_not_transient_5xx(code):
    msg = f"api error: {code} too many requests"
    assert _is_rate_limit(msg) is True
    assert _is_transient_5xx(msg) is False
