"""Single-instance guard.

Prelude is a single-instance application: one job executor and one scheduler own
the SQLite control-plane (`jobs.db`) and the wiki cache under `~/.prelude`.
Running two processes/containers against the same data volume would double-fire
the scheduler, race the executor, and corrupt `jobs.db`. This is easy to do by
accident under Docker (e.g. a redeploy that starts a new container before the
old one stops, or two containers pointed at the same named volume).

We guard against it with an exclusive, OS-level advisory lock (`flock`) on a
file in the prelude root. A second instance refuses to start. The lock is held
for the life of the process via a module-global file handle; the kernel releases
it automatically when the process exits — even on SIGKILL — so there are no
stale locks to clean up.

On startup we retry briefly so a rolling redeploy (old container draining while
the new one boots) doesn't fail spuriously: the new instance waits for the old
to release, then takes over.

Set `PRELUDE_DISABLE_SINGLE_INSTANCE=1` to bypass (tests / special cases).
"""
from __future__ import annotations

import errno
import fcntl
import logging
import os
import time
from typing import Optional, IO

logger = logging.getLogger(__name__)

# Held for the process lifetime so the lock isn't released by GC.
_lock_fh: Optional[IO] = None


class SingleInstanceError(RuntimeError):
    """Raised when another live instance already holds the data-volume lock."""


def _default_retry_seconds() -> float:
    """Fail-FAST by default (codex, R5 chaos finding): a 90s wait let a rogue
    second instance trade the flock with the real one across dev-reload gaps
    for days — masking crash detection via shared server_state. 10s tolerates
    a same-host worker respawn; overlapping/rolling deploys opt into a longer
    drain window via PRELUDE_LOCK_WAIT_SECONDS."""
    try:
        return float(os.environ.get("PRELUDE_LOCK_WAIT_SECONDS", "10"))
    except ValueError:
        return 10.0


def acquire_single_instance_lock(
    prelude_root: str,
    *,
    retry_seconds: Optional[float] = None,
    poll_interval: float = 3.0,
) -> None:
    """Take an exclusive advisory lock on ``<prelude_root>/instance.lock``.

    Retries for up to ``retry_seconds`` (to tolerate a draining predecessor
    during a redeploy), then raises :class:`SingleInstanceError` if another live
    instance still holds it. Safe to call once at startup; a no-op if already
    held by this process or if ``PRELUDE_DISABLE_SINGLE_INSTANCE=1``.
    """
    global _lock_fh
    if os.environ.get("PRELUDE_DISABLE_SINGLE_INSTANCE") == "1":
        logger.info(
            "single-instance lock disabled via PRELUDE_DISABLE_SINGLE_INSTANCE"
        )
        return
    if _lock_fh is not None:
        return  # already held in this process

    os.makedirs(prelude_root, exist_ok=True)
    lock_path = os.path.join(prelude_root, "instance.lock")
    fh = open(lock_path, "a+")
    if retry_seconds is None:
        retry_seconds = _default_retry_seconds()
    deadline = time.monotonic() + max(0.0, retry_seconds)
    warned = False
    while True:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except OSError as e:
            if e.errno not in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                fh.close()
                raise
            if time.monotonic() >= deadline:
                fh.close()
                raise SingleInstanceError(
                    f"another Prelude instance already holds {lock_path!r}. "
                    f"Refusing to start a second instance against the same data "
                    f"volume — it would corrupt jobs.db and double-run the "
                    f"scheduler. Run exactly ONE container per data volume."
                )
            if not warned:
                logger.warning(
                    "single-instance lock is held by another process; waiting "
                    "for it to exit (redeploy drain?) before starting…"
                )
                warned = True
            time.sleep(poll_interval)

    # Record our pid for human debugging; the flock — not the contents — is what
    # actually enforces single-instance.
    try:
        fh.seek(0)
        fh.truncate()
        fh.write(f"{os.getpid()}\n")
        fh.flush()
    except OSError:
        pass
    _lock_fh = fh
    logger.info(f"single-instance lock acquired: {lock_path}")


def release_single_instance_lock() -> None:
    """Release the lock (mainly for tests; the OS releases it on exit anyway)."""
    global _lock_fh
    if _lock_fh is not None:
        try:
            fcntl.flock(_lock_fh.fileno(), fcntl.LOCK_UN)
            _lock_fh.close()
        except OSError:
            pass
        _lock_fh = None
