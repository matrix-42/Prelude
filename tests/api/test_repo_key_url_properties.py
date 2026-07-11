"""Property-based tests for two pure-function families.

Both families are pure (no I/O), which makes them a good fit for Hypothesis.
Every property below was DERIVED from the real source semantics and verified
empirically against the code before being asserted here.

FAMILY 1 — repo_key identity (api/job_model.py)
    `make_repo_key(repo_type, owner, repo, language, branch, subfolder="")`
    builds the 5-part form  `{type}__{owner}__{repo}__{branch_id}__{language}`
    where `branch_id == scope_id(branch, subfolder)` is a ONE-WAY truncated
    SHA-256 (`b-<16 hex>`); the raw branch is NOT recoverable. `parse_repo_key`
    drops the branch_id and returns `(type, owner, repo, language)`.

    Two semantics discovered empirically that SHAPE the round-trip strategy:
      * A head segment (type/owner/repo) round-trips only if it contains no
        "__" separator AND does not END with "_". A trailing "_" fuses with the
        following "__" separator into "___", which `str.split("__")` partitions
        one character early:  owner "a_" -> parse yields owner "a", repo "_rp".
        So "no __" ALONE is insufficient — see `_head_ok` and the report.
      * The tail segment (language) is the rest of the split, so it survives
        anything, including embedded "__".
      * `make_repo_key` is NOT injective once a head field carries "__":
        `(owner="x__y", repo="z")` and `(owner="x", repo="y__z")` build the
        BYTE-IDENTICAL key — a latent aliasing risk characterized below.

FAMILY 2 — remote-URL parsing (api/git_token_probe.py)
    `_base_from_remote(url) -> "scheme://host" | None` and
    `_host_from_remote(url, repo_type) -> "host" | None`. Both fail closed
    (None on unknown), never raise (they catch urlsplit ValueError and never
    touch `.port`, so a bad port does not raise), strip `user[:pass]@` creds,
    normalize any scheme other than exactly http/https to https, and — for the
    host — ignore `repo_type` entirely.
"""
from __future__ import annotations

import string

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from api.git_token_probe import _base_from_remote, _host_from_remote
from api.job_model import (
    _BRANCH_ID_RE,
    make_repo_key,
    parse_repo_key,
    parse_repo_key_with_branch_id,
    scope_id,
)

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# Bounded profile (registered in-file per the task). We deliberately do NOT
# `load_profile` it globally: a sibling property file loads its own profile,
# and clobbering the session default across files is fragile. Instead each test
# carries the equivalent `@BOUNDED` decorator, so this file is self-contained
# and cannot perturb (or be perturbed by) another file's global default. The
# whole file runs in a couple of seconds, well under the 30s budget.
# ---------------------------------------------------------------------------
settings.register_profile(
    "repo_key_url",
    max_examples=200,
    deadline=None,
    suppress_health_check=[HealthCheck.filter_too_much],
)
BOUNDED = settings(
    max_examples=200,
    deadline=None,
    suppress_health_check=[HealthCheck.filter_too_much],
)


# ---------------------------------------------------------------------------
# Family 1 strategies
# ---------------------------------------------------------------------------
# Non-surrogate text: make_repo_key f-strings the head/tail fields (pure str
# ops, no encode), so surrogates would not break them, but excluding category
# "Cs" keeps shrinking/printing clean and mirrors the sibling file.
_TEXT = st.text(st.characters(exclude_categories=("Cs",)), max_size=24)


def _head_ok(s: str) -> bool:
    """A head field (type/owner/repo) is accepted by make_repo_key iff it
    neither contains the "__" separator nor starts/ends with "_". A leading or
    trailing "_" fuses with an adjacent "__" separator into "___", which split
    mis-partitions — and, worse, aliases two distinct repos onto one key
    (owner="a_",repo="b" vs owner="a",repo="_b"). make_repo_key now rejects all
    three cases fail-closed; this strategy mirrors that so round-trip inputs are
    always constructible."""
    return "__" not in s and not s.startswith("_") and not s.endswith("_")


HEAD = _TEXT.filter(_head_ok)          # repo_type / owner / repo
LANG = _TEXT                           # language is the split tail — arbitrary
# branch must be non-empty AND utf-8 encodable (branch_id NFC-encodes it; lone
# surrogates would raise UnicodeEncodeError, which is out of scope for the key
# properties). system-tz / etc. are irrelevant here.
BRANCH = st.text(
    st.characters(exclude_categories=("Cs",)), min_size=1, max_size=24
)
# Subfolder segments from ASCII alnum guarantee normalize_subfolder keeps them
# (never ".", "..", never dropped) so the normalized subfolder is non-empty and
# distinct from the whole-repo ("") pole.
_SEG = st.text(alphabet=string.ascii_letters + string.digits, min_size=1, max_size=8)
VALID_SUBFOLDER = st.lists(_SEG, min_size=1, max_size=3).map("/".join)

# For totality: valid keys mixed with arbitrary junk and near-miss shapes that
# stress the `b-<hex>` boundary in _try_split_5part.
VALID_KEY = st.builds(make_repo_key, HEAD, HEAD, HEAD, LANG, BRANCH)
_NEARMISS = st.text(alphabet="_ab-0123456789", max_size=40)
ANY_KEY = st.one_of(
    st.text(st.characters(exclude_categories=("Cs",)), max_size=48),
    _NEARMISS,
    VALID_KEY,
)

REPO_TYPES = ("github", "gitlab", "bitbucket", "local", "", "weird-type")


# ---------------------------------------------------------------------------
# Family 1 — repo_key round-trip
# ---------------------------------------------------------------------------
@BOUNDED
@given(rt=HEAD, ow=HEAD, rp=HEAD, lg=LANG, br=BRANCH,
       sub=st.one_of(st.just(""), VALID_SUBFOLDER))
def test_roundtrip_recoverable_dims(rt, ow, rp, lg, br, sub):
    """The four recoverable dims round-trip; branch is hashed away (not tested
    for recovery). Both subfolder poles (empty AND set) recover identically."""
    key = make_repo_key(rt, ow, rp, lg, br, sub)
    assert parse_repo_key(key) == (rt, ow, rp, lg)


@BOUNDED
@given(rt=HEAD, ow=HEAD, rp=HEAD, lg=LANG)
def test_empty_and_none_branch_raise(rt, ow, rp, lg):
    """Both poles of the branch-as-identity contract: "" and None -> ValueError."""
    with pytest.raises(ValueError):
        make_repo_key(rt, ow, rp, lg, "")
    with pytest.raises(ValueError):
        make_repo_key(rt, ow, rp, lg, None)  # type: ignore[arg-type]


@BOUNDED
@given(rt1=HEAD, ow1=HEAD, rp1=HEAD, lg1=LANG,
       rt2=HEAD, ow2=HEAD, rp2=HEAD, lg2=LANG,
       br=BRANCH, sub=st.one_of(st.just(""), VALID_SUBFOLDER))
def test_determinism_and_branch_id_purity(rt1, ow1, rp1, lg1,
                                          rt2, ow2, rp2, lg2, br, sub):
    """Same inputs -> identical key; and the branch_id segment is a pure
    function of (branch, subfolder) ONLY — independent of the other fields."""
    a = make_repo_key(rt1, ow1, rp1, lg1, br, sub)
    b = make_repo_key(rt1, ow1, rp1, lg1, br, sub)
    assert a == b  # deterministic

    bid1 = parse_repo_key_with_branch_id(a)[3]
    bid2 = parse_repo_key_with_branch_id(
        make_repo_key(rt2, ow2, rp2, lg2, br, sub))[3]
    assert bid1 == bid2 == scope_id(br, sub)


@BOUNDED
@given(rt=HEAD, ow=HEAD, rp=HEAD, lg=LANG, br=BRANCH, sub=VALID_SUBFOLDER)
def test_subfolder_scoping_both_poles(rt, ow, rp, lg, br, sub):
    """Whole-repo default no-op: empty subfolder is BYTE-identical to omitting
    it. A non-empty subfolder yields a DISTINCT key (disjoint identity), while
    the recoverable dims still parse identically for both poles."""
    k_empty = make_repo_key(rt, ow, rp, lg, br, "")
    k_default = make_repo_key(rt, ow, rp, lg, br)
    k_sub = make_repo_key(rt, ow, rp, lg, br, sub)

    assert k_empty == k_default            # default == "" pole, byte-for-byte
    assert k_sub != k_empty                # set pole is disjoint from empty
    assert parse_repo_key(k_sub) == parse_repo_key(k_empty) == (rt, ow, rp, lg)


# ---------------------------------------------------------------------------
# Family 1 — separator injection (characterize; flag the latent aliasing risk)
# ---------------------------------------------------------------------------
@BOUNDED
@given(rt=HEAD, a=HEAD, b=HEAD, rp=HEAD, lg=LANG, br=BRANCH)
def test_make_repo_key_rejects_double_underscore_in_owner(rt, a, b, rp, lg, br):
    """Identity safety (user decision 2026-07-10): a head field carrying the
    "__" separator is rejected fail-closed at construction, so it can no longer
    collide two repos onto one key."""
    with pytest.raises(ValueError):
        make_repo_key(rt, f"{a}__{b}", rp, lg, br)   # owner contains "__"


@BOUNDED
@given(rt=HEAD, a=HEAD, rp=HEAD, b=HEAD, lg=LANG, br=BRANCH)
def test_make_repo_key_rejects_double_underscore_in_repo(rt, a, rp, b, lg, br):
    with pytest.raises(ValueError):
        make_repo_key(rt, a, f"{rp}__{b}", lg, br)   # repo contains "__"


def test_make_repo_key_double_underscore_no_longer_aliases():
    """The former latent collision (owner="x__y",repo="z" byte-identical to
    owner="x",repo="y__z") is now impossible: both raise instead of aliasing
    onto one storage-dir / jobs.db / schedule identity."""
    with pytest.raises(ValueError):
        make_repo_key("github", "x__y", "z", "en", "main")
    with pytest.raises(ValueError):
        make_repo_key("github", "x", "y__z", "en", "main")


def test_make_repo_key_rejects_boundary_underscore_alias():
    """Adjacent-underscore alias (codex review): a trailing "_" on one field
    and a leading "_" on the next both fuse with the "__" separator into "___",
    so owner="a_",repo="b" and owner="a",repo="_b" would otherwise collide onto
    github__a___b__…. Both — and the repo_type boundary variant — are rejected."""
    with pytest.raises(ValueError):
        make_repo_key("github", "a_", "b", "en", "main")   # trailing "_" owner
    with pytest.raises(ValueError):
        make_repo_key("github", "a", "_b", "en", "main")   # leading "_" repo
    with pytest.raises(ValueError):
        make_repo_key("github_", "acme", "r", "en", "main")  # trailing "_" type
    with pytest.raises(ValueError):
        make_repo_key("github", "_acme", "r", "en", "main")  # leading "_" owner


@BOUNDED
@given(rt=HEAD, a=HEAD, rp=HEAD, lg=LANG, br=BRANCH)
def test_make_repo_key_rejects_trailing_underscore_head(rt, a, rp, lg, br):
    """Any head field ending in "_" is rejected (fuses with the next "__")."""
    with pytest.raises(ValueError):
        make_repo_key(rt, f"{a}_", rp, lg, br)


# ---------------------------------------------------------------------------
# Family 1 — totality & parser agreement
# ---------------------------------------------------------------------------
@BOUNDED
@given(s=ANY_KEY)
def test_parse_repo_key_total(s):
    """Over arbitrary strings, parse_repo_key either returns a 4-tuple of str or
    raises ValueError — never any other exception, never any other shape."""
    try:
        r = parse_repo_key(s)
    except ValueError:
        return
    assert isinstance(r, tuple) and len(r) == 4
    assert all(isinstance(e, str) for e in r)


@BOUNDED
@given(s=ANY_KEY)
def test_parse_functions_agree(s):
    """parse_repo_key and parse_repo_key_with_branch_id accept/reject together
    and agree on the four shared components; the 5-part form additionally
    exposes a well-shaped `b-<hex>` branch_id."""
    try:
        r4 = parse_repo_key(s)
        ok4 = True
    except ValueError:
        r4, ok4 = None, False
    try:
        r5 = parse_repo_key_with_branch_id(s)
        ok5 = True
    except ValueError:
        r5, ok5 = None, False

    assert ok4 == ok5
    if ok4:
        rt, ow, rp, bid, lg = r5
        assert (rt, ow, rp, lg) == r4
        assert _BRANCH_ID_RE.match(bid)


@BOUNDED
@given(rt=HEAD, ow=HEAD, rp=HEAD, lg=LANG, br=BRANCH,
       sub=st.one_of(st.just(""), VALID_SUBFOLDER))
def test_parsed_branch_id_matches_scope_id(rt, ow, rp, lg, br, sub):
    """The parsed branch_id equals the scope_id the builder computed — closing
    the build/parse loop on the one-way segment."""
    key = make_repo_key(rt, ow, rp, lg, br, sub)
    assert parse_repo_key_with_branch_id(key)[3] == scope_id(br, sub)


# ---------------------------------------------------------------------------
# Family 2 strategies
# ---------------------------------------------------------------------------
_HOSTLABEL = st.text(alphabet=string.ascii_lowercase + string.digits,
                     min_size=1, max_size=8)
HOST = st.lists(_HOSTLABEL, min_size=1, max_size=3).map(".".join)   # no @ : / ws
WORD = st.text(alphabet=string.ascii_letters + string.digits, min_size=1, max_size=8)
# Valid URI scheme that is neither http nor https (must be recognized by
# urlsplit, i.e. letter then letters/digits).
NONSTD_SCHEME = st.from_regex(r"[a-z][a-z0-9]{0,6}", fullmatch=True).filter(
    lambda s: s not in ("http", "https"))


@st.composite
def _urlish(draw):
    """Assemble plausible remote URLs (valid + odd) exercising the non-None
    branch: arbitrary scheme, optional user[:pass]@ creds, optional :port."""
    scheme = draw(st.one_of(
        st.sampled_from(["http", "https", "ftp", "ssh", "git", "file", "HTTP"]),
        NONSTD_SCHEME,
    ))
    host = draw(HOST)
    creds = draw(st.sampled_from(["", "user@", "user:pw@"]))
    port = draw(st.sampled_from(["", ":22", ":8080", ":notaport"]))
    return f"{scheme}://{creds}{host}{port}"


# Arbitrary input incl. None, "", control/NUL/unicode text, and structured URLs.
MAYBE_URL = st.one_of(
    st.none(),
    st.just(""),
    st.text(st.characters(exclude_categories=("Cs",)), max_size=80),
    _urlish(),
)
_H_TYPES = ("github", "gitlab", "bitbucket", "local", "", "weird")


# ---------------------------------------------------------------------------
# Family 2 — remote-URL parsing
# ---------------------------------------------------------------------------
def test_url_fail_closed_both_poles():
    """None and "" -> None for both functions (both fail-closed poles)."""
    for bad in (None, ""):
        assert _base_from_remote(bad) is None
        for rt in _H_TYPES:
            assert _host_from_remote(bad, rt) is None


@BOUNDED
@given(u=MAYBE_URL)
def test_base_totality(u):
    """Arbitrary input never raises; the result is None or a `scheme://host`
    string whose scheme is exactly http or https."""
    r = _base_from_remote(u)
    if r is None:
        return
    assert isinstance(r, str)
    scheme, sep, _rest = r.partition("://")
    assert sep == "://"
    assert scheme in ("http", "https")


@BOUNDED
@given(scheme=NONSTD_SCHEME, host=HOST)
def test_nonstandard_scheme_normalized_to_https(scheme, host):
    """Any parsable scheme other than http/https collapses to an https base."""
    assert _base_from_remote(f"{scheme}://{host}") == f"https://{host}"


@BOUNDED
@given(host=HOST, sch=st.sampled_from(["http", "https"]))
def test_http_https_scheme_preserved(host, sch):
    """http and https are preserved verbatim."""
    assert _base_from_remote(f"{sch}://{host}") == f"{sch}://{host}"


@BOUNDED
@given(user=WORD, pw=WORD, host=HOST,
       sch=st.sampled_from(["http", "https"]), with_pw=st.booleans())
def test_credentials_stripped(user, pw, host, sch, with_pw):
    """`user@` or `user:pass@` is stripped from base and host; the returned host
    is the bare host (built from marker-free alphabets so no @/: collisions)."""
    cred = f"{user}:{pw}@" if with_pw else f"{user}@"
    url = f"{sch}://{cred}{host}"
    assert _base_from_remote(url) == f"{sch}://{host}"
    h = _host_from_remote(url, "github")
    assert h == host
    assert "@" not in h


@BOUNDED
@given(u=MAYBE_URL)
def test_host_base_consistency_and_repo_type_invariance(u):
    """`_host_from_remote` ignores repo_type (invariant across all values) and
    is exactly the host component of `_base_from_remote`; the two are None
    together, and a non-None host never carries a credential '@'."""
    base = _base_from_remote(u)
    hosts = {_host_from_remote(u, rt) for rt in _H_TYPES}
    assert len(hosts) == 1                      # repo_type does not affect host
    h = next(iter(hosts))
    if base is None:
        assert h is None                        # both None together
    else:
        scheme, sep, tail = base.partition("://")
        assert sep == "://"
        assert scheme in ("http", "https")
        assert h == tail                        # host == base minus scheme://
        assert "@" not in h
