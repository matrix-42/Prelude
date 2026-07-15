"""
wiki_fetch.py — git-repo fetching for non-local repo_types.

Adapted from prelude-backup-20260416/api/data_pipeline.py:download_repo,
trimmed to only the clone path (no per-file API helpers, no RAG plumbing).

Consumers:

    from api.wiki_fetch import ensure_repo_local
    repo_dir = ensure_repo_local(
        repo_url="https://github.com/owner/repo.git",
        repo_type="github",
        owner="owner",
        repo="repo",
        access_token=optional_token,
    )
    # repo_dir is now a checked-out directory ready for fetch_local_repo_structure().

Conventions:
- Clones live under ~/.prelude/clones/<repo_type>__<owner>__<repo>/
- Shallow clone (--depth 1 --single-branch). Resumable runs reuse the
  existing checkout silently; pass refresh=True to re-clone.
- Tokens are URL-encoded into the clone URL per provider convention
  (github / gitlab / bitbucket); never logged.
- Subprocess errors have any token strings scrubbed before re-raising.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
from pathlib import Path
from typing import Optional
from urllib.parse import quote  # used by _scrub_token only

logger = logging.getLogger(__name__)


SUPPORTED_REPO_TYPES = ("github", "gitlab", "bitbucket")


def _clone_root() -> Path:
    from api.wiki_storage import get_prelude_root

    return Path(get_prelude_root()) / "clones"


def clone_dir_for(
    repo_type: str, owner: str, repo: str,
    branch: Optional[str] = None,
) -> Path:
    """Deterministic on-disk location for a cloned repo.

    Phase 4 (branch-as-identity): when `branch` is provided, the clone
    dir is keyed by the 5-part branch-aware repo_key so different
    branches of the same repo get SEPARATE clones. Without this,
    onboarding repo X on branch `main` and then on branch `7.6`
    silently REUSES main's checkout — the wiki for "7.6" ends up
    generated from main's tree, mislabeled. Bug observed May 2026
    when the user onboarded a repo on 7.6 and got main's
    content under a 7.6-keyed wikicache dir.
    """
    if branch:
        from api.job_model import make_repo_key as _mk
        # Use the 5-part repo_key as the clone dir name so it 1:1
        # matches the wikicache dir for the same (repo, branch) pair.
        key = _mk(repo_type, owner, repo, "en", branch)
    else:
        key = f"{repo_type}__{owner}__{repo}"
    return _clone_root() / key


# NOTE: token-in-URL embedding was removed (T2 fix). Tokens are now injected
# ephemerally into the git subprocess via api.git_auth.credential_env, so
# they never land in the working tree's .git/config. See git_auth.py.


def _scrub_token(message: str, access_token: Optional[str]) -> str:
    """Remove any literal or URL-encoded copy of access_token from message
    before logging or re-raising. Defense against token leakage in errors."""
    if not access_token:
        return message
    out = message.replace(access_token, "***TOKEN***")
    out = out.replace(quote(access_token, safe=""), "***TOKEN***")
    return out


def _norm_repo_path(url: str) -> tuple[str, str]:
    """(host, path) normalized for identity comparison: credentials and
    scheme dropped, path lowercased with `.git` / trailing slash stripped."""
    from urllib.parse import urlsplit
    try:
        parts = urlsplit(url)
    except ValueError:
        return "", ""
    host = parts.netloc.rsplit("@", 1)[-1].lower()
    path = parts.path.strip("/").lower()
    if path.endswith(".git"):
        path = path[:-4]
    return host, path


def _guard_checkout_remote(dest: Path, repo_url: str) -> None:
    """Checkout-reuse guard (provider-diff review A1). GitLab nested groups
    collapse to (last-subgroup, repo) in the identity today, so two
    DIFFERENT repos (groupA/tools/api vs groupB/tools/api) can key the same
    clone dir — blind reuse would silently generate a wiki from the wrong
    repo's source. Rule:
      - same host, different path  -> REFUSE loudly (credible collision).
      - different host             -> WARN and reuse: the param URL is
        often synthesized (github.com fallback for github-labeled
        self-hosted wikis) while the existing clone is the ground truth.
      - remote unreadable / no URL -> reuse as before (fail-open).
    """
    if not repo_url:
        return
    try:
        r = subprocess.run(
            ["git", "-C", str(dest), "config", "--get", "remote.origin.url"],
            capture_output=True, text=True, timeout=5, check=False)
        existing = r.stdout.strip()
    except Exception:  # noqa: BLE001 — guard is best-effort
        return
    if not existing:
        return
    ex_host, ex_path = _norm_repo_path(existing)
    rq_host, rq_path = _norm_repo_path(repo_url)
    if not ex_host or not rq_host:
        return
    if ex_host == rq_host and ex_path != rq_path:
        raise ValueError(
            f"clone-dir collision: existing checkout at {dest} tracks "
            f"'{ex_path}' on {ex_host}, but this request is for "
            f"'{rq_path}' on the same host. These are DIFFERENT repositories "
            "colliding on one identity (likely GitLab nested groups sharing "
            "the last subgroup name). Refusing to reuse the checkout — "
            "onboard the second repo under a distinct name."
        )
    if ex_host != rq_host:
        logger.warning(
            f"checkout at {dest} tracks host {ex_host} but the request "
            f"names {rq_host}; keeping the existing checkout (the stored "
            "remote is authoritative — the requested URL is likely a "
            "reconstructed public-host fallback)."
        )


def ensure_repo_local(
    repo_url: str,
    repo_type: str,
    owner: str,
    repo: str,
    access_token: Optional[str] = None,
    *,
    branch: Optional[str] = None,
    refresh: bool = False,
) -> Path:
    """Make sure a working checkout exists for (repo_type, owner, repo)
    and return its path. If a non-empty checkout already lives at the
    deterministic clone-dir, reuse it (idempotent — safe for resume).

    Raises ValueError on:
      - unsupported repo_type
      - missing/uninstallable git
      - clone failure (with token-scrubbed stderr)
    """
    if repo_type not in SUPPORTED_REPO_TYPES:
        raise ValueError(
            f"Unsupported repo_type: {repo_type!r}. "
            f"Use one of {SUPPORTED_REPO_TYPES} or pass repo_type='local' "
            "with a local_path."
        )
    if not repo_url:
        raise ValueError("repo_url is required for non-local repo_type")

    # Phase 4: per-branch clone dir so branch identity is preserved.
    # Without `branch` in the key, two branches of the same repo would
    # silently share a checkout — the second onboard would generate
    # its wiki from the first branch's tree.
    dest = clone_dir_for(repo_type, owner, repo, branch=branch)

    # Reuse existing checkout unless explicit refresh.
    if dest.exists() and any(dest.iterdir()):
        if refresh:
            logger.info(f"refresh=True; removing existing checkout at {dest}")
            shutil.rmtree(dest)
        else:
            _guard_checkout_remote(dest, repo_url)
            logger.info(f"reusing existing checkout at {dest}")
            return dest

    # Verify git is on PATH before we make a mess.
    try:
        subprocess.run(
            ["git", "--version"], check=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
    except (subprocess.CalledProcessError, FileNotFoundError) as e:
        raise ValueError(f"git not available on PATH: {e}")

    dest.parent.mkdir(parents=True, exist_ok=True)

    # T2: clone with the BARE repo_url (no token embedded). Credentials are
    # injected into the git subprocess via an inline credential helper that
    # reads them from the process env — never written into .git/config.
    from api.git_auth import credential_env
    auth_args, auth_env = credential_env(access_token, repo_type)
    logger.info(f"cloning {repo_url} → {dest}")
    try:
        clone_cmd = ["git", *auth_args, "clone", "--depth=1", "--single-branch"]
        if branch:
            clone_cmd += ["--branch", branch]
        clone_cmd += [repo_url, str(dest)]
        subprocess_env = (
            {**os.environ, **auth_env} if auth_env else None
        )
        subprocess.run(
            clone_cmd,
            check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=subprocess_env,
        )
    except subprocess.CalledProcessError as e:
        # Best-effort cleanup; don't propagate cleanup errors.
        if dest.exists():
            try:
                shutil.rmtree(dest)
            except OSError:
                pass
        stderr = e.stderr.decode("utf-8", errors="replace") if e.stderr else ""
        raise ValueError(
            f"git clone failed for {repo_url}: "
            f"{_scrub_token(stderr.strip(), access_token)}"
        )

    logger.info(f"clone OK → {dest}")
    return dest
