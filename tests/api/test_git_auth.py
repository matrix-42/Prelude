"""Tests for the T2 token-leak containment in `api.git_auth`,
`api.wiki_fetch.ensure_repo_local`, and `api.git_log.pull`.

T2 invariants we exercise:
  - tokens are NEVER on the git subprocess argv (so they don't appear
    in `ps` listings or in `.git/config`).
  - tokens are passed via the subprocess environment under the env vars
    the inline credential helper reads (`PRELUDE_GIT_USER` /
    `PRELUDE_GIT_TOKEN`).
  - `GIT_TERMINAL_PROMPT=0` is always set when a token is supplied so
    git can't fall back to an interactive prompt that hangs in CI.
  - the clone URL we hand to `git clone` is the BARE repo_url (no
    embedded `<token>@host` form).
  - a falsy token means no auth args, no auth env — public-repo path.
"""
from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from api import git_auth, git_log, wiki_fetch


pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# credential_env — pure function
# ---------------------------------------------------------------------------

def test_credential_env_returns_empty_when_token_is_none():
    args, env = git_auth.credential_env(None, "github")
    assert args == []
    assert env == {}


def test_credential_env_returns_empty_when_token_is_empty_string():
    args, env = git_auth.credential_env("", "github")
    assert args == []
    assert env == {}


@pytest.mark.parametrize("repo_type,expected_user", [
    ("github", "x-access-token"),
    ("gitlab", "oauth2"),
    ("bitbucket", "x-token-auth"),
])
def test_credential_env_provider_user_mapping(repo_type, expected_user):
    args, env = git_auth.credential_env("ghp_secret_xyz", repo_type)
    assert env["PRELUDE_GIT_USER"] == expected_user
    assert env["PRELUDE_GIT_TOKEN"] == "ghp_secret_xyz"
    assert env["GIT_TERMINAL_PROMPT"] == "0"


def test_credential_env_unknown_provider_defaults_to_github_user():
    """Unknown repo_type falls back to the GitHub convention so generic
    'x-access-token' callers still get a valid HTTPS auth tuple."""
    args, env = git_auth.credential_env("tok123", "some-unknown-host")
    assert env["PRELUDE_GIT_USER"] == "x-access-token"
    assert env["PRELUDE_GIT_TOKEN"] == "tok123"
    assert env["GIT_TERMINAL_PROMPT"] == "0"


def test_credential_env_args_include_credential_helper_flag():
    args, _ = git_auth.credential_env("tok", "github")
    # Must be `-c credential.helper=<helper>` so git can read creds from env.
    assert args[0] == "-c"
    assert args[1].startswith("credential.helper=")
    assert len(args) == 2  # nothing else gets smuggled in


def test_credential_env_helper_string_never_contains_token():
    """The credential helper script is in argv; the token must NOT be —
    the helper reads the token from $PRELUDE_GIT_TOKEN at runtime."""
    secret = "ghp_super_secret_token_value_123"
    args, env = git_auth.credential_env(secret, "github")
    helper = args[1]
    assert secret not in helper, (
        f"token leaked into credential helper argv: {helper!r}"
    )
    # The helper *should* reference the env var name, however.
    assert "$PRELUDE_GIT_TOKEN" in helper
    assert "$PRELUDE_GIT_USER" in helper
    # Token must be in the env overlay so the helper can read it.
    assert env["PRELUDE_GIT_TOKEN"] == secret


# ---------------------------------------------------------------------------
# wiki_fetch.ensure_repo_local — clones with bare URL + auth env
# ---------------------------------------------------------------------------

class _FakeCompleted:
    """Mimics `subprocess.CompletedProcess` for the success path."""
    returncode = 0
    stdout = b""
    stderr = b""


@pytest.fixture
def stub_subprocess(monkeypatch):
    """Capture every `subprocess.run` call inside wiki_fetch + git_log.

    Returns a list of recorded calls. Each entry is a dict with `argv`,
    `env`, and `kwargs` (less env for readability).
    """
    calls: list[dict[str, Any]] = []

    def fake_run(argv, *args, **kwargs):
        calls.append({
            "argv": list(argv),
            "env": kwargs.get("env"),
            "cwd": kwargs.get("cwd"),
            "check": kwargs.get("check"),
        })
        # The `git --version` probe in ensure_repo_local also goes through
        # this stub; return success uniformly.
        return _FakeCompleted()

    # Patch both modules — they each `import subprocess` and call .run.
    monkeypatch.setattr(wiki_fetch.subprocess, "run", fake_run)
    monkeypatch.setattr(git_log.subprocess, "run", fake_run)

    # git_log.pull uses subprocess.Popen (bounded-timeout, process-group kill).
    class _FakePopen:
        def __init__(self):
            self.pid = 4242
            self.returncode = 0

        def communicate(self, timeout=None):
            return ("", "")

    def fake_popen(argv, *args, **kwargs):
        calls.append({
            "argv": list(argv), "env": kwargs.get("env"),
            "cwd": kwargs.get("cwd"), "check": kwargs.get("check"),
        })
        return _FakePopen()

    monkeypatch.setattr(git_log.subprocess, "Popen", fake_popen)
    return calls


def _make_destination_writable(monkeypatch, tmp_path):
    """Force ensure_repo_local's deterministic clone dir under tmp_path so
    it doesn't try to write into the developer's real ~/.prelude/clones/."""
    fake_root = tmp_path / "clones"
    monkeypatch.setattr(wiki_fetch, "_clone_root", lambda: fake_root)
    return fake_root


def test_ensure_repo_local_clone_never_embeds_token_in_argv(
    monkeypatch, tmp_path, stub_subprocess,
):
    """git clone must be invoked with the BARE repo_url + ephemeral env.
    The token must not appear in ANY argv element of the clone command."""
    _make_destination_writable(monkeypatch, tmp_path)
    secret = "ghp_test_token_LEAK_CHECK_ABCDEF"
    bare_url = "https://github.com/owner/repo.git"

    wiki_fetch.ensure_repo_local(
        repo_url=bare_url,
        repo_type="github",
        owner="owner",
        repo="repo",
        access_token=secret,
    )

    # The first call is `git --version`; the second is the clone.
    clone_calls = [
        c for c in stub_subprocess
        if len(c["argv"]) >= 2 and "clone" in c["argv"]
    ]
    assert len(clone_calls) == 1, (
        f"expected exactly one `git clone`, got {stub_subprocess!r}"
    )
    clone = clone_calls[0]

    # No argv element may contain the token (defense in depth — even
    # if it appeared inside the credential.helper string we'd fail
    # the credential_env unit test, but be explicit here too).
    for arg in clone["argv"]:
        assert secret not in arg, (
            f"token leaked into clone argv: {arg!r} (full argv: "
            f"{clone['argv']!r})"
        )

    # The bare URL must be on the argv exactly (no `<token>@` prefix).
    assert bare_url in clone["argv"], (
        f"bare repo_url missing from clone argv: {clone['argv']!r}"
    )
    # And no argv element should contain "@" implying a token-in-URL pattern.
    for arg in clone["argv"]:
        if arg.startswith("https://") or arg.startswith("http://"):
            # Anything before host of the form `user:pwd@host` would leak.
            host_part = arg.split("://", 1)[1]
            assert "@" not in host_part.split("/", 1)[0], (
                f"argv has embedded credentials in URL: {arg!r}"
            )

    # The credential helper -c flag must be present.
    assert "-c" in clone["argv"]
    idx = clone["argv"].index("-c")
    assert clone["argv"][idx + 1].startswith("credential.helper=")

    # The env overlay must carry the token (so the helper can read it).
    env = clone["env"] or {}
    assert env.get("PRELUDE_GIT_TOKEN") == secret
    assert env.get("PRELUDE_GIT_USER") == "x-access-token"
    assert env.get("GIT_TERMINAL_PROMPT") == "0"


def test_ensure_repo_local_clone_without_token_uses_no_auth_flags(
    monkeypatch, tmp_path, stub_subprocess,
):
    """Public-repo path: no token → no -c credential.helper flag, no
    PRELUDE_GIT_* env vars, no special env mutation."""
    _make_destination_writable(monkeypatch, tmp_path)
    bare_url = "https://github.com/octo/public.git"

    wiki_fetch.ensure_repo_local(
        repo_url=bare_url,
        repo_type="github",
        owner="octo",
        repo="public",
        access_token=None,
    )

    clone_calls = [
        c for c in stub_subprocess
        if len(c["argv"]) >= 2 and "clone" in c["argv"]
    ]
    assert len(clone_calls) == 1
    clone = clone_calls[0]

    assert "-c" not in clone["argv"], (
        f"public-repo clone leaked auth -c flag: {clone['argv']!r}"
    )
    # The function passes env=None when there is no auth overlay.
    assert clone["env"] is None


# ---------------------------------------------------------------------------
# git_log.pull — same invariants on the pull path
# ---------------------------------------------------------------------------

def test_pull_with_token_injects_credential_helper_and_env(
    tmp_path, stub_subprocess,
):
    """git pull invoked with token + repo_type must carry the credential
    helper -c flag and the env overlay; the token must not be on argv."""
    secret = "glpat_test_token_PULL_LEAK_CHECK"
    repo_dir = tmp_path / "clone"
    repo_dir.mkdir()

    ok = git_log.pull(str(repo_dir), token=secret, repo_type="gitlab")
    # Stub returncode == 0 → pull() returns PullStatus.OK.
    assert ok == git_log.PullStatus.OK

    assert len(stub_subprocess) == 1, (
        f"expected exactly one subprocess.run call, got {stub_subprocess!r}"
    )
    call = stub_subprocess[0]

    # Token must not appear in argv.
    for arg in call["argv"]:
        assert secret not in arg, (
            f"token leaked into pull argv: {arg!r}"
        )

    # The argv must contain the credential helper -c flag and `pull --ff-only`.
    assert call["argv"][0] == "git"
    assert "-c" in call["argv"]
    idx = call["argv"].index("-c")
    assert call["argv"][idx + 1].startswith("credential.helper=")
    assert "pull" in call["argv"]
    assert "--ff-only" in call["argv"]

    # gitlab → oauth2 username.
    env = call["env"] or {}
    assert env.get("PRELUDE_GIT_USER") == "oauth2"
    assert env.get("PRELUDE_GIT_TOKEN") == secret
    assert env.get("GIT_TERMINAL_PROMPT") == "0"

    # cwd must be the repo path.
    assert call["cwd"] == str(repo_dir)


def test_pull_without_token_uses_plain_git(tmp_path, stub_subprocess):
    """No token → no -c flag, no PRELUDE_GIT_* env, env arg is None."""
    repo_dir = tmp_path / "clone"
    repo_dir.mkdir()

    ok = git_log.pull(str(repo_dir))   # no token, default repo_type
    assert ok == git_log.PullStatus.OK

    assert len(stub_subprocess) == 1
    call = stub_subprocess[0]
    assert call["argv"] == ["git", "pull", "--ff-only"]
    assert call["env"] is None


def test_pull_with_empty_token_string_skips_auth(tmp_path, stub_subprocess):
    """A falsy ('' or None) token must NOT trigger ephemeral-auth injection.
    Defensive — callers sometimes coerce a missing token to '' rather than None."""
    repo_dir = tmp_path / "clone"
    repo_dir.mkdir()

    ok = git_log.pull(str(repo_dir), token="", repo_type="github")
    assert ok == git_log.PullStatus.OK

    assert len(stub_subprocess) == 1
    call = stub_subprocess[0]
    assert "-c" not in call["argv"]
    assert call["env"] is None
