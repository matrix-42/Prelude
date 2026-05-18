"""Ephemeral HTTPS credential injection for git subprocesses.

T2 fix: do NOT embed tokens into clone/remote URLs (which persist in
`.git/config` on disk). Instead inject credentials into the running git
subprocess via an inline credential helper that reads them from the
process env — never written to the working tree, never visible in
`ps` (token isn't on the argv command line).

Used by both clone (wiki_fetch.ensure_repo_local) and pull
(git_log.pull) so private-repo operations work without persisting
credentials to disk.

Portable across Linux/macOS/Docker (POSIX shell function syntax).
"""
from __future__ import annotations

from typing import Optional


# Provider conventions for the username field on HTTPS auth.
_PROVIDER_USER: dict[str, str] = {
    "github": "x-access-token",
    "gitlab": "oauth2",
    "bitbucket": "x-token-auth",
}

# Inline credential helper: a POSIX shell function that echoes username +
# password from env vars when git asks for credentials. Token is never on
# the command line (so it can't appear in `ps` listings) and never written
# into the working tree's .git/config.
_HELPER = (
    '!f() { '
    'echo "username=$PRELUDE_GIT_USER"; '
    'echo "password=$PRELUDE_GIT_TOKEN"; '
    '}; f'
)


def credential_env(
    token: Optional[str],
    repo_type: str,
) -> tuple[list[str], dict[str, str]]:
    """Return (extra_git_args, env_overlay) for ephemeral HTTPS auth.

    When `token` is falsy returns ([], {}) — caller invokes git plainly,
    suitable for public repos / local paths.

    Caller usage::

        args, env_overlay = credential_env(token, repo_type)
        env = {**os.environ, **env_overlay} if env_overlay else None
        subprocess.run(["git", *args, "clone", ..., bare_url, dest],
                       env=env, ...)

    The `bare_url` (no token embedded) is what ends up in `.git/config`.
    """
    if not token:
        return [], {}
    user = _PROVIDER_USER.get(repo_type, "x-access-token")
    return (
        ["-c", f"credential.helper={_HELPER}"],
        {
            "PRELUDE_GIT_USER": user,
            "PRELUDE_GIT_TOKEN": token,
            # Prevent interactive prompt fallback if the helper fails.
            "GIT_TERMINAL_PROMPT": "0",
        },
    )
