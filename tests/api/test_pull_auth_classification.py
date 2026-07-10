"""Danger-zone D1 tests (token-expiry design, danger-zone registry): the AUTH_OR_PERMISSION
pull classification must be conservative, and every consumer of
PullStatus.FAILED must treat AUTH the same way — above all the
refuse-false-up-to-date guard in stale_update.
"""
from __future__ import annotations

import pytest

from api.git_log import PullStatus, _classify_pull_failure

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("stderr", [
    "fatal: Authentication failed for 'https://host/o/r.git/'",
    "remote: HTTP Basic: Access denied",
    "fatal: could not read Username for 'https://host': terminal prompts disabled",
    "remote: Invalid username or password.",
    "remote: Support for password authentication was removed on August 13, 2021.",
    # GitLab flavor — the primary deployment is SELF-HOSTED GitLab, so its
    # real multi-line stderr shapes are first-class citizens here:
    # (1) gitlab.com / self-hosted bad-token pull: full "HTTP Basic" advisory
    #     line followed by git's own Authentication-failed fatal.
    "remote: HTTP Basic: Access denied. The provided password or token is "
    "incorrect or your account has 2FA enabled and you must use a personal "
    "access token instead of a password. See https://gitlab.example.com/help/"
    "topics/git/troubleshooting_git#error-on-git-fetch-http-basic-access-denied\n"
    "fatal: Authentication failed for 'https://gitlab.example.com/acme/shop.git/'",
    # (2) self-hosted GitLab on a non-standard port, nested group path.
    "fatal: Authentication failed for "
    "'https://gitlab.internal.corp:8443/group/subgroup/project.git/'",
    # (3) GitLab: authenticated but lacking repository permission (PAT below
    #     read_repository, or membership revoked) — provider-diff review A3.
    "remote: You are not allowed to download code from this project.\n"
    "fatal: unable to access 'https://gitlab.internal.corp/acme/shop.git/': "
    "The requested URL returned error: 403",
])
def test_auth_markers_classify_auth(stderr):
    assert _classify_pull_failure(stderr) is PullStatus.AUTH_OR_PERMISSION


def test_repository_not_found_is_auth_only_with_token():
    err = "remote: Repository not found.\nfatal: repository 'https://x/o/r.git/' not found"
    assert _classify_pull_failure(err, had_token=True) is PullStatus.AUTH_OR_PERMISSION
    # Public/no-token pull hitting a truly-missing repo: NOT an auth signal.
    assert _classify_pull_failure(err, had_token=False) is PullStatus.FAILED


def test_gitlab_masked_not_found_is_auth_only_with_token():
    """GitLab's 404-mask for a rejected credential (provider-diff review A3;
    confirmed by three independent reviews). The fatal line puts the URL
    between 'repository' and 'not found', so the GitHub marker never
    matches — the GitLab remote: line is the reliable signal."""
    err = ("remote: The project you were looking for could not be found "
           "or you don't have permission to view it.\n"
           "fatal: repository 'https://gitlab.internal.corp/acme/shop.git/' "
           "not found")
    assert _classify_pull_failure(err, had_token=True) is PullStatus.AUTH_OR_PERMISSION
    # No token: a genuinely missing/private project is not an auth signal.
    assert _classify_pull_failure(err, had_token=False) is PullStatus.FAILED


@pytest.mark.parametrize("stderr,expected", [
    # Bare status codes must NOT trigger AUTH (proxy/SSO/rate-limit noise).
    ("error: RPC failed; HTTP 403 curl 22", PullStatus.FAILED),
    ("The requested URL returned error: 401", PullStatus.FAILED),
    # Benign local conditions keep their SKIPPED classification.
    ("fatal: Not possible to fast-forward, aborting.", PullStatus.SKIPPED),
    ("error: Your local changes would be overwritten by merge", PullStatus.SKIPPED),
    # Plain network failure unchanged.
    ("fatal: unable to access 'https://x/': Could not resolve host", PullStatus.FAILED),
])
def test_non_auth_classifications_unchanged(stderr, expected):
    assert _classify_pull_failure(stderr, had_token=True) is expected


# ---------------------------------------------------------------------------
# Danger zone D4: the in-job probe is strictly fail-open
# ---------------------------------------------------------------------------

async def test_probe_helper_records_success_and_preserves_on_error(tmp_path, monkeypatch):
    from api.job_store import JobStore
    import api.jobs.stale_update as su

    monkeypatch.delenv("PRELUDE_TOKEN_PROBE_DISABLED", raising=False)
    store = JobStore(db_path=str(tmp_path / "jobs.db"))
    rk = "github__acme__shop__b-0011223344556677__en"
    await store.put_secret_ct(rk, "token", b"CT")

    class _Job:  # minimal shape the helper touches
        job_id = "j1"; repo_key = rk

    # Success path: expiry recorded, error cleared.
    import api.git_token_probe as gtp
    orig = gtp.probe_expiry
    gtp.probe_expiry = lambda *a, **k: ("2026-12-31", None)
    try:
        await su._probe_and_record_token_expiry(store, _Job(), str(tmp_path), "github", "T")
    finally:
        gtp.probe_expiry = orig
    meta = await store.get_secret_meta(rk, "token")
    assert meta["expires_at"] == "2026-12-31" and meta["probe_error"] is None

    # Failure path: probe_error recorded, previous expiry PRESERVED.
    gtp.probe_expiry = lambda *a, **k: (None, "http 500")
    try:
        await su._probe_and_record_token_expiry(store, _Job(), str(tmp_path), "github", "T")
    finally:
        gtp.probe_expiry = orig
    meta = await store.get_secret_meta(rk, "token")
    assert meta["expires_at"] == "2026-12-31"      # not erased by transient failure
    assert meta["probe_error"] == "http 500"


# NOTE: the no-token-means-no-probe guard is pinned BEHAVIORALLY in
# tests/api/test_stale_update.py::test_no_stored_token_means_no_probe_call
# (spy on probe_expiry through a real handler run, both poles). The former
# source-text-scanning test that lived here (counting "if token:" within a
# character distance of the call site) was deleted as brittle — it broke on
# any refactor of the surrounding code without proving the behavior.
