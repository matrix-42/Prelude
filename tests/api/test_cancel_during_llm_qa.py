"""Cancel-during-LLM tests — TEST_COVERAGE.md §5.4.

SCHEDULER.md "Subprocess ownership" boundary contract:
  > Handlers own subprocess lifetimes. asyncio.CancelledError does NOT
  > reach the OS — handlers MUST terminate() (then kill() after grace)
  > in a finally.

Slice 7 implemented this in `wiki_llm.call_llm` via Popen + `_kill_subprocess`.
These tests assert the contract end-to-end without touching the real
`claude` binary:

  1. CancelledError fired into `wiki_llm.call_llm` triggers `_kill_subprocess`.
  2. `_kill_subprocess` is idempotent on a finished process and on None.
  3. End-to-end: DELETE /api/wiki/jobs/{id} on a running handler that
     uses `call_llm` results in `proc.terminate()` being called.

Stubs: replace `subprocess.Popen` so we don't actually spawn `claude`.
"""
from __future__ import annotations

import asyncio
import subprocess
from unittest.mock import MagicMock

import pytest

from api.job_model import (
    JobStatus,
    JobType,
    Priority,
    TriggerType,
    make_repo_key,
)


pytestmark = [pytest.mark.api, pytest.mark.real_llm]


REPO = make_repo_key("local", "alice", "myrepo", "en", "main")
PROVIDER = "claude-code-subscription"
PARAMS = {"owner": "alice", "repo": "myrepo", "repo_type": "local",
          "language": "en", "local_path": "/tmp/x", "provider": PROVIDER}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

class FakePopen:
    """Behaviorally equivalent enough subprocess.Popen for `call_llm` to
    drive without touching a real binary. communicate() blocks until either
    `release()` is called (returns canned stdout/rc) or terminate() is
    triggered (raises to simulate the kill path)."""

    def __init__(self, *args, **kwargs):
        self.terminate_called = False
        self.kill_called = False
        self.poll_value = None  # None = still running
        self.returncode = None
        self._release = asyncio.Event()
        self._stdout = ""
        self._stderr = ""

    def release(self, stdout: str = "", stderr: str = "", rc: int = 0):
        self._stdout = stdout
        self._stderr = stderr
        self.returncode = rc
        self.poll_value = rc
        self._release.set()

    def poll(self):
        return self.poll_value

    def terminate(self):
        self.terminate_called = True
        self.poll_value = -15
        self.returncode = -15
        self._release.set()

    def kill(self):
        self.kill_called = True
        self.poll_value = -9
        self.returncode = -9
        self._release.set()

    def wait(self, timeout=None):
        # Synchronous: spin briefly waiting for release() / terminate().
        # In tests this resolves quickly.
        import time
        start = time.monotonic()
        while not self._release.is_set():
            if timeout is not None and time.monotonic() - start > timeout:
                raise subprocess.TimeoutExpired(cmd="claude", timeout=timeout)
            time.sleep(0.005)
        return self.returncode

    def communicate(self, input=None, timeout=None):
        # Block until release() OR terminate(); if terminated, simulate the
        # `claude` process exiting non-zero.
        import time
        start = time.monotonic()
        while not self._release.is_set():
            if self.terminate_called or self.kill_called:
                # Caller is unwinding via cancel — return what would have
                # been on stdout/stderr.
                return ("", "killed")
            if timeout is not None and time.monotonic() - start > timeout:
                raise subprocess.TimeoutExpired(cmd="claude", timeout=timeout)
            time.sleep(0.005)
        return (self._stdout, self._stderr)

    # Context-manager support — `subprocess.run` and other helpers use
    # `with Popen(...) as p:` internally. Without these, any unrelated
    # subprocess.run call (e.g. git fetch during lifespan startup) crashes.
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.terminate()
        return False


# ---------------------------------------------------------------------------
# 1. Direct: cancel call_llm → _kill_subprocess fires.
# ---------------------------------------------------------------------------

async def test_cancel_during_call_llm_terminates_subprocess(monkeypatch):
    """Fire CancelledError into call_llm; the held Popen reference must
    receive terminate() before the function returns.
    """
    from api import wiki_llm

    fakes: list[FakePopen] = []

    def fake_popen(*args, **kwargs):
        f = FakePopen(*args, **kwargs)
        fakes.append(f)
        return f

    monkeypatch.setattr(subprocess, "Popen", fake_popen)

    task = asyncio.create_task(
        wiki_llm.call_llm(PROVIDER, "sonnet", "hello world", cwd=None),
    )
    # Let the task spawn the Popen and enter to_thread.
    for _ in range(50):
        await asyncio.sleep(0.01)
        if fakes:
            break
        if task.done():
            # Surface whatever the task raised so we can debug.
            task.result()
    assert fakes, "Popen was never invoked"

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert fakes[0].terminate_called, (
        "call_llm did not terminate() the subprocess on CancelledError"
    )


# ---------------------------------------------------------------------------
# 2. _kill_subprocess is idempotent on None and on already-finished.
# ---------------------------------------------------------------------------

def test_kill_subprocess_handles_none():
    """No-op on None — used in `finally` blocks where Popen may not have
    been assigned (e.g. exception before the call)."""
    from api.wiki_llm import _kill_subprocess
    _kill_subprocess(None)  # must not raise


def test_kill_subprocess_skips_finished_process():
    """If poll() returns a non-None code (process already finished), the
    function must NOT call terminate() / kill().
    """
    from api.wiki_llm import _kill_subprocess
    fake = MagicMock()
    fake.poll.return_value = 0  # finished
    _kill_subprocess(fake)
    fake.terminate.assert_not_called()
    fake.kill.assert_not_called()


def test_kill_subprocess_falls_back_to_kill_on_terminate_timeout():
    """If terminate() doesn't drop the process within wait timeout, kill()
    is called as escalation. SCHEDULER.md "Subprocess ownership" — terminate
    THEN kill after grace.
    """
    from api.wiki_llm import _kill_subprocess
    fake = MagicMock()
    fake.poll.return_value = None  # still alive
    # First wait (after terminate) raises TimeoutExpired → kill path.
    fake.wait.side_effect = [
        subprocess.TimeoutExpired(cmd="x", timeout=2),
        0,  # second wait (after kill) succeeds
    ]
    _kill_subprocess(fake)
    fake.terminate.assert_called_once()
    fake.kill.assert_called_once()


# ---------------------------------------------------------------------------
# 3. End-to-end: DELETE /api/wiki/jobs/{id} on a running handler that calls
#    `call_llm` causes Popen.terminate() to fire.
# ---------------------------------------------------------------------------

async def test_executor_cancel_kills_in_flight_subprocess(monkeypatch, db_path):
    """End-to-end via JobExecutor (no FastAPI lifespan).

    Handler calls the real `wiki_llm.call_llm` against a stubbed
    `subprocess.Popen`. We dequeue + spawn the job through the executor,
    then call `executor.cancel(job_id)`. The CancelledError must propagate
    into call_llm and trigger `Popen.terminate()`. This proves the
    SCHEDULER.md "Subprocess ownership" boundary contract end-to-end
    without the lifespan teardown costs that flake on a stuck handler.
    """
    from api import jobs as jobs_pkg, wiki_llm
    from api.job_executor import JobExecutor
    from api.job_model import PreludeJob, TriggerType, Priority
    from api.job_store import JobStore

    import api.job_executor as je
    monkeypatch.setattr(je, "DEQUEUE_IDLE_SLEEP_SECONDS", 0.02)

    fakes: list[FakePopen] = []

    def fake_popen(*args, **kwargs):
        f = FakePopen(*args, **kwargs)
        fakes.append(f)
        return f
    monkeypatch.setattr(subprocess, "Popen", fake_popen)

    async def handler(job: PreludeJob, store):
        await wiki_llm.call_llm(PROVIDER, "sonnet", "stuff", cwd=None)

    snapshot = dict(jobs_pkg.JOB_HANDLERS)
    jobs_pkg.JOB_HANDLERS[JobType.GENERATE_WIKI] = handler
    try:
        store = JobStore(db_path=str(db_path))
        executor = JobExecutor(store, candidate_providers={PROVIDER})
        loop_task = asyncio.create_task(executor.run())
        try:
            job = await store.create_job(
                job_type=JobType.GENERATE_WIKI, repo_key=REPO,
                trigger=TriggerType.MANUAL, priority=Priority.HIGH,
                provider=PROVIDER, params=PARAMS,
            )

            # Wait until the FakePopen has been spawned by the handler.
            for _ in range(200):
                await asyncio.sleep(0.02)
                if fakes:
                    break
            assert fakes, "Handler never reached call_llm"

            ok = await executor.cancel(job.job_id)
            assert ok, "executor.cancel returned False"

            # Wait for terminate() to land.
            for _ in range(200):
                await asyncio.sleep(0.02)
                if fakes[0].terminate_called:
                    break
            assert fakes[0].terminate_called, (
                "Cancel propagated through the executor but never reached "
                "Popen.terminate() — subprocess ownership contract broken"
            )
        finally:
            executor._draining.set()
            loop_task.cancel()
            try:
                await asyncio.wait_for(loop_task, timeout=1.0)
            except (asyncio.CancelledError, asyncio.TimeoutError):
                pass
    finally:
        jobs_pkg.JOB_HANDLERS.clear()
        jobs_pkg.JOB_HANDLERS.update(snapshot)
