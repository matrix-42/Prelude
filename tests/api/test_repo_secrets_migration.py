"""Danger-zone D2 tests (token-expiry design, danger-zone registry): the repo_secrets additive
migration and probe-metadata helpers must never disturb existing secrets.

Covers: old-schema DB upgrade, migration idempotency across restarts,
ciphertext untouched by metadata writes, sibling-key resolution.
"""
from __future__ import annotations

import sqlite3

import pytest

from api.job_store import JobStore

pytestmark = pytest.mark.unit

RK_WHOLE = "github__acme__shop__b-0011223344556677__en"
RK_SUB = "github__acme__shop__b-8899aabbccddeeff__en"      # same repo, other branch/scope
RK_OTHER = "github__acme__shop2__b-0011223344556677__en"   # different repo


def _old_schema_db(path: str) -> None:
    """A pre-migration jobs.db: repo_secrets WITHOUT the probe columns."""
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE repo_secrets ("
        " repo_key TEXT NOT NULL, name TEXT NOT NULL,"
        " value_ct BLOB NOT NULL, updated_at TEXT NOT NULL,"
        " PRIMARY KEY (repo_key, name))")
    conn.execute(
        "INSERT INTO repo_secrets VALUES (?, 'git_token', X'DEADBEEF', 't0')",
        (RK_WHOLE,))
    conn.commit()
    conn.close()


def test_migration_upgrades_old_schema_and_preserves_rows(tmp_path):
    db = str(tmp_path / "jobs.db")
    _old_schema_db(db)
    store = JobStore(db_path=db)          # __init__ runs the migration
    conn = sqlite3.connect(db)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(repo_secrets)")}
    assert {"expires_at", "verified_at", "probe_error", "auth_fail_count"} <= cols
    row = conn.execute(
        "SELECT value_ct, updated_at, expires_at, auth_fail_count "
        "FROM repo_secrets").fetchone()
    assert row[0] == b"\xde\xad\xbe\xef"   # ciphertext byte-identical
    assert row[1] == "t0"                  # updated_at untouched
    assert row[2] is None                  # new column defaults NULL
    assert row[3] == 0                     # auth_fail_count defaults 0
    conn.close()


def test_migration_idempotent_across_restarts(tmp_path):
    db = str(tmp_path / "jobs.db")
    for _ in range(3):                     # three "process boots"
        JobStore(db_path=db)
    conn = sqlite3.connect(db)
    cols = [r[1] for r in conn.execute("PRAGMA table_info(repo_secrets)")]
    assert cols.count("expires_at") == 1   # no duplicate columns / no crash
    conn.close()


async def test_probe_meta_never_touches_ciphertext_or_creates_rows(tmp_path):
    store = JobStore(db_path=str(tmp_path / "jobs.db"))
    await store.put_secret_ct(RK_WHOLE, "token", b"CT1")
    before = await store.get_secret_meta(RK_WHOLE, "token")
    ok = await store.set_secret_probe_meta(
        RK_WHOLE, "token",
        expires_at="2026-12-31", verified_at="2026-07-09T00:00:00Z",
        probe_error=None)
    assert ok
    assert await store.get_secret_ct(RK_WHOLE, "token") == b"CT1"
    after = await store.get_secret_meta(RK_WHOLE, "token")
    assert after["updated_at"] == before["updated_at"]     # metadata-only write
    assert after["expires_at"] == "2026-12-31"
    # No row → no create, returns False.
    assert not await store.set_secret_probe_meta(
        "github__x__y__b-0000000000000000__en", "token",
        expires_at=None, verified_at=None, probe_error="e")


async def test_sibling_keys_same_repo_only(tmp_path):
    store = JobStore(db_path=str(tmp_path / "jobs.db"))
    for rk in (RK_WHOLE, RK_SUB, RK_OTHER):
        await store.put_secret_ct(rk, "token", b"CT")
    sibs = await store.secret_sibling_repo_keys(RK_WHOLE, "token")
    assert sibs == [RK_SUB]                # same type__owner__repo, self excluded
    assert await store.secret_sibling_repo_keys(RK_OTHER, "token") == []


async def test_sibling_keys_repo_name_with_double_underscore(tmp_path):
    """codex S1 review: repo names may contain '__' — sibling derivation must
    split from the RIGHT so foo__bar never matches foo__baz."""
    store = JobStore(db_path=str(tmp_path / "jobs.db"))
    a1 = "github__acme__foo__bar__b-0011223344556677__en"
    a2 = "github__acme__foo__bar__b-8899aabbccddeeff__en"   # true sibling
    b1 = "github__acme__foo__baz__b-0011223344556677__en"   # different repo!
    for rk in (a1, a2, b1):
        await store.put_secret_ct(rk, "token", b"CT")
    assert await store.secret_sibling_repo_keys(a1, "token") == [a2]
    assert await store.secret_sibling_repo_keys(b1, "token") == []


async def test_sibling_keys_head_equality_repo_vs_prefix_extension(tmp_path):
    """Dual-review finding: repo `foo` and repo `foo__bar` share a PREFIX
    (`t__o__foo__` prefix-matches every `t__o__foo__bar__...` key), so a
    prefix-only match would leak `foo__bar` keys into `foo`'s sibling set.
    The store's fix re-derives each candidate's own rsplit-head and requires
    exact EQUALITY, so both directions stay disjoint.

    NOTE (2026-07-10): make_repo_key now REJECTS "__" in owner/repo, so a
    `foo__bar` key can no longer be minted through it (asserted below). The
    store's head-equality guard is kept and still exercised here as
    defense-in-depth — such a key could still arrive from legacy data — by
    building the legacy-shape keys directly via scope_id (byte-identical to
    what make_repo_key used to emit)."""
    from api.job_model import make_repo_key, scope_id
    store = JobStore(db_path=str(tmp_path / "jobs.db"))
    foo_main = make_repo_key("github", "acme", "foo", "en", "main")
    foo_dev = make_repo_key("github", "acme", "foo", "en", "dev")
    # `foo__bar` can no longer be constructed through make_repo_key…
    with pytest.raises(ValueError):
        make_repo_key("github", "acme", "foo__bar", "en", "main")
    # …so build the legacy-shape keys directly to exercise the store's guard.
    foobar_main = f"github__acme__foo__bar__{scope_id('main', '')}__en"
    foobar_dev = f"github__acme__foo__bar__{scope_id('dev', '')}__en"
    for rk in (foo_main, foo_dev, foobar_main, foobar_dev):
        await store.put_secret_ct(rk, "token", b"CT")

    # `foo` keys see ONLY true `foo` siblings — never a `foo__bar` key.
    assert await store.secret_sibling_repo_keys(foo_main, "token") == [foo_dev]
    assert await store.secret_sibling_repo_keys(foo_dev, "token") == [foo_main]

    # And vice versa: `foo__bar` keys never see `foo` keys.
    assert await store.secret_sibling_repo_keys(
        foobar_main, "token") == [foobar_dev]
    assert await store.secret_sibling_repo_keys(
        foobar_dev, "token") == [foobar_main]


# ---------------------------------------------------------------------------
# put_secret_ct_many — transactional multi-key write (primary + siblings)
# ---------------------------------------------------------------------------

async def test_put_secret_ct_many_writes_all_keys_and_resets_meta(tmp_path):
    """One transaction writes the SAME ciphertext under every key, and each
    row's probe metadata is reset (a replacement credential's expiry is
    unknown until re-verified) — including rows that carried stale expiry
    or a failing-auth counter, and keys with no prior row."""
    store = JobStore(db_path=str(tmp_path / "jobs.db"))
    # RK_WHOLE: existing row with stale (expired) metadata + auth failures.
    await store.put_secret_ct(RK_WHOLE, "token", b"OLD-1")
    await store.set_secret_probe_meta(
        RK_WHOLE, "token", expires_at="2020-01-01",
        verified_at="2020-01-01T00:00:00Z", probe_error="expired")
    assert await store.record_secret_auth_result(
        RK_WHOLE, "token", failed=True) == 1
    # RK_SUB: existing clean row. RK_OTHER: no row yet (INSERT path).
    await store.put_secret_ct(RK_SUB, "token", b"OLD-2")

    keys = [RK_WHOLE, RK_SUB, RK_OTHER]
    await store.put_secret_ct_many(keys, "token", b"CT-NEW")

    for rk in keys:
        assert await store.get_secret_ct(rk, "token") == b"CT-NEW", rk
        meta = await store.get_secret_meta(rk, "token")
        assert meta["expires_at"] is None, rk
        assert meta["verified_at"] is None, rk
        assert meta["probe_error"] is None, rk
        assert meta["auth_fail_count"] == 0, rk
    # Ciphertext identical across all keys (it is the same token).
    cts = {await store.get_secret_ct(rk, "token") for rk in keys}
    assert cts == {b"CT-NEW"}


# ---------------------------------------------------------------------------
# record_secret_auth_result — the consecutive-AUTH-failure counter
# ---------------------------------------------------------------------------

async def test_record_secret_auth_result_bump_bump_reset(tmp_path):
    store = JobStore(db_path=str(tmp_path / "jobs.db"))
    await store.put_secret_ct(RK_WHOLE, "token", b"CT")
    before = await store.get_secret_meta(RK_WHOLE, "token")

    assert await store.record_secret_auth_result(
        RK_WHOLE, "token", failed=True) == 1
    assert await store.record_secret_auth_result(
        RK_WHOLE, "token", failed=True) == 2
    assert await store.record_secret_auth_result(
        RK_WHOLE, "token", failed=False) == 0
    # Reset at zero is a stable no-op.
    assert await store.record_secret_auth_result(
        RK_WHOLE, "token", failed=False) == 0

    # Metadata-only bookkeeping: ciphertext and updated_at untouched.
    assert await store.get_secret_ct(RK_WHOLE, "token") == b"CT"
    after = await store.get_secret_meta(RK_WHOLE, "token")
    assert after["updated_at"] == before["updated_at"]


async def test_record_secret_auth_result_no_row_returns_zero_creates_nothing(
    tmp_path,
):
    store = JobStore(db_path=str(tmp_path / "jobs.db"))
    missing = "github__x__y__b-0000000000000000__en"
    assert await store.record_secret_auth_result(
        missing, "token", failed=True) == 0
    assert await store.record_secret_auth_result(
        missing, "token", failed=False) == 0
    # UPDATE-only: no row was conjured into existence.
    assert await store.get_secret_meta(missing, "token") is None
    conn = sqlite3.connect(str(tmp_path / "jobs.db"))
    n = conn.execute("SELECT COUNT(*) FROM repo_secrets").fetchone()[0]
    conn.close()
    assert n == 0


async def test_probe_meta_version_guard_skips_rotated_credential(tmp_path):
    """Codex final gate #1: a long-running job's metadata writes are
    versioned against the credential it actually used. After the token is
    replaced (updated_at changes), both set_secret_probe_meta and
    record_secret_auth_result with the OLD version must no-op — the old
    token's health record never stamps the new one."""
    store = JobStore(db_path=str(tmp_path / "jobs.db"))
    from api.job_model import make_repo_key
    key = make_repo_key("github", "acme", "shop", "en", "main")
    await store.put_secret_ct(key, "token", b"ct-old")
    old_version = (await store.get_secret_meta(key, "token"))["updated_at"]

    # Versioned writes with the CURRENT version apply.
    assert await store.set_secret_probe_meta(
        key, "token", expires_at="2026-01-01", verified_at="2026-01-01",
        probe_error=None, expected_updated_at=old_version) is True
    assert await store.record_secret_auth_result(
        key, "token", failed=True, expected_updated_at=old_version) == 1

    # Rotate the credential — resets metadata AND changes updated_at.
    import asyncio
    await asyncio.sleep(0.01)   # ensure a distinct updated_at timestamp
    await store.put_secret_ct(key, "token", b"ct-new")
    meta = await store.get_secret_meta(key, "token")
    assert meta["expires_at"] is None and meta["auth_fail_count"] == 0
    assert meta["updated_at"] != old_version

    # Stale-versioned writes (the still-running job) silently no-op.
    assert await store.set_secret_probe_meta(
        key, "token", expires_at="2020-01-01", verified_at="2020-01-01",
        probe_error="stale", expected_updated_at=old_version) is False
    n = await store.record_secret_auth_result(
        key, "token", failed=True, expected_updated_at=old_version)
    assert n == 0                       # count unchanged (returns current)
    meta2 = await store.get_secret_meta(key, "token")
    assert meta2["expires_at"] is None
    assert meta2["probe_error"] is None
    assert meta2["auth_fail_count"] == 0

    # Unversioned writes (PUT-time, same-request semantics) still apply.
    assert await store.set_secret_probe_meta(
        key, "token", expires_at="2027-01-01", verified_at="2026-07-09",
        probe_error=None) is True
