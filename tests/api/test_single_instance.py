"""Single-instance guard (api/single_instance.py).

Prelude must run exactly ONE process per data volume — two would corrupt
jobs.db and double-run the scheduler. The guard takes an exclusive flock on
<prelude_root>/instance.lock. These tests re-enable the guard (the suite-wide
autouse fixture disables it) and verify: it locks, a second holder is excluded,
release frees it, the retry path raises, and the disable switch is a no-op.
"""
from __future__ import annotations

import fcntl
import os

import pytest

from api import single_instance as si

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _enable_guard(monkeypatch):
    # The api conftest disables the guard suite-wide; re-enable for this file
    # and ensure a clean module-global between tests.
    monkeypatch.delenv("PRELUDE_DISABLE_SINGLE_INSTANCE", raising=False)
    si.release_single_instance_lock()
    yield
    si.release_single_instance_lock()


def _held_by_other(lock_path: str) -> bool:
    """True if an exclusive flock cannot be taken via a fresh fd (i.e. someone
    else — here, our guard — holds it)."""
    fh = open(lock_path, "a+")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        return False
    except OSError:
        return True
    finally:
        fh.close()


def test_acquire_creates_and_holds_lock(tmp_path):
    root = str(tmp_path)
    si.acquire_single_instance_lock(root)
    lock_path = os.path.join(root, "instance.lock")
    assert os.path.isfile(lock_path)
    # A second holder must be excluded while we hold it.
    assert _held_by_other(lock_path) is True
    # The pid is recorded for debugging.
    assert open(lock_path).read().strip() == str(os.getpid())


def test_release_frees_the_lock(tmp_path):
    root = str(tmp_path)
    si.acquire_single_instance_lock(root)
    lock_path = os.path.join(root, "instance.lock")
    assert _held_by_other(lock_path) is True
    si.release_single_instance_lock()
    assert _held_by_other(lock_path) is False


def test_second_acquire_raises_when_held_elsewhere(tmp_path):
    """When another open file description already holds the lock, acquire must
    give up after its retry window and raise SingleInstanceError."""
    root = str(tmp_path)
    lock_path = os.path.join(root, "instance.lock")
    os.makedirs(root, exist_ok=True)
    blocker = open(lock_path, "a+")
    fcntl.flock(blocker.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        with pytest.raises(si.SingleInstanceError):
            si.acquire_single_instance_lock(
                root, retry_seconds=0.3, poll_interval=0.1
            )
    finally:
        fcntl.flock(blocker.fileno(), fcntl.LOCK_UN)
        blocker.close()


def test_disable_env_is_noop(tmp_path, monkeypatch):
    monkeypatch.setenv("PRELUDE_DISABLE_SINGLE_INSTANCE", "1")
    root = str(tmp_path)
    si.acquire_single_instance_lock(root)
    # No lock taken → the file (if any) is not exclusively held.
    lock_path = os.path.join(root, "instance.lock")
    if os.path.isfile(lock_path):
        assert _held_by_other(lock_path) is False
