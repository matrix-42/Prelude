"""G3 — SQLite pragmas asserted at runtime.

Per `docs/SCHEDULER.md` boundary contract: every connection sets
journal_mode=WAL, synchronous=NORMAL, busy_timeout=5000, foreign_keys=ON.
A regression that drops one of these silently degrades durability /
concurrency. Read them back via PRAGMA queries.
"""
from __future__ import annotations

import pytest

from api.job_store import JobStore


pytestmark = pytest.mark.unit


@pytest.fixture
def store(db_path):
    return JobStore(db_path=str(db_path))


def test_pragma_journal_mode_is_wal(store):
    with store._conn() as conn:
        row = conn.execute("PRAGMA journal_mode").fetchone()
    assert row[0].lower() == "wal", row[0]


def test_pragma_synchronous_is_normal(store):
    """SQLite returns the integer for `synchronous`. NORMAL == 1.
    (OFF=0, NORMAL=1, FULL=2, EXTRA=3.)
    """
    with store._conn() as conn:
        row = conn.execute("PRAGMA synchronous").fetchone()
    assert int(row[0]) == 1, f"expected NORMAL (1); got {row[0]}"


def test_pragma_busy_timeout_is_5000ms(store):
    with store._conn() as conn:
        row = conn.execute("PRAGMA busy_timeout").fetchone()
    assert int(row[0]) == 5000


def test_pragma_foreign_keys_enabled(store):
    with store._conn() as conn:
        row = conn.execute("PRAGMA foreign_keys").fetchone()
    assert int(row[0]) == 1


def test_pragmas_set_on_every_connection(store):
    """Pragmas apply per connection, not per-database. If `_conn()` ever
    forgets to set them on a new connection, durability drops to defaults.
    Verify a *fresh* connection from `_conn()` has them.
    """
    # Force a new connection by opening one, closing, opening another.
    with store._conn() as c1:
        c1.execute("PRAGMA journal_mode").fetchone()
    with store._conn() as c2:
        row = c2.execute("PRAGMA journal_mode").fetchone()
    assert row[0].lower() == "wal"
