"""Opportunistic git-token expiry probe (token-expiry design, section 2 / problem 2).

Given a live token, best-effort fetch its expiry date from the provider:

- GitLab:  GET <scheme>://<host>/api/v4/personal_access_tokens/self with the
  PRIVATE-TOKEN header → JSON `expires_at` (and `active`). Introduced in
  GitLab 15.5 — older self-hosted instances 404, which lands in probe_error.
- GitHub:  any authenticated REST call returns the
  `github-authentication-token-expiration` response header for
  fine-grained / expiring tokens; classic non-expiring tokens omit it.
  Treated as best-effort (not a documented contract).
- Everything else (bitbucket, local): no probe — (None, "unsupported").

The probe base (scheme + host + port) comes from the clone's ACTUAL remote
URL: self-hosted GitLab is often served over plain HTTP on internal
networks (the primary deployment is exactly that), so forcing https would
kill the probe for the main use case (provider-diff review B1). A response
counts as VERIFIED only when its body has the provider's expected shape —
a proxy/SSO page answering 200 must not clear probe_error (review B2).

HARD RULES (danger zones D3/D4): never raises, never blocks beyond the
timeout, and the caller records failures as probe_error — a probe failure
must never affect the job or request that triggered it. The token is sent
only to its OWN provider host (the remote's host), never logged.
"""
from __future__ import annotations

import json
import logging
import urllib.error
import urllib.parse
import urllib.request
from typing import Optional, Tuple

logger = logging.getLogger(__name__)

PROBE_TIMEOUT_SECONDS = 5


def _base_from_remote(remote_url: Optional[str]) -> Optional[str]:
    """Derive `scheme://host[:port]` from the clone's remote URL (never
    hardcode — self-hosted GitLab AND GitHub Enterprise live on arbitrary
    hosts, and internal instances may be plain HTTP). FAIL CLOSED when the
    remote is unknown, for every provider: falling back to a public host
    would send a self-hosted token to the wrong provider — violating "the
    token is sent only to its OWN provider host" (dual-review finding)."""
    if not remote_url:
        return None
    try:
        parts = urllib.parse.urlsplit(remote_url)
    except ValueError:
        return None
    # strip credentials@ if present (defensive; our remotes are clean)
    host = parts.netloc.rsplit("@", 1)[-1]
    if not host:
        return None
    scheme = parts.scheme if parts.scheme in ("http", "https") else "https"
    return f"{scheme}://{host}"


def _host_from_remote(remote_url: Optional[str], repo_type: str) -> Optional[str]:
    """Host-only view of _base_from_remote (kept for callers/tests that
    reason about the host)."""
    base = _base_from_remote(remote_url)
    return base.split("://", 1)[1] if base else None


def probe_expiry(token: str, repo_type: str,
                 remote_url: Optional[str] = None,
                 ) -> Tuple[Optional[str], Optional[str]]:
    """Return (expires_at_iso, probe_error). Exactly one is usually set;
    (None, None) means \"verified, but the provider reports no expiry\"
    (e.g. a GitHub classic token) — the UI shows 'no expiry info'.
    """
    if not token:
        return None, "no token"
    try:
        if repo_type == "gitlab":
            return _probe_gitlab(token, remote_url)
        if repo_type == "github":
            return _probe_github(token, remote_url)
        return None, "unsupported"
    except Exception as e:  # noqa: BLE001 — hard fail-open rule
        return None, f"probe raised: {type(e).__name__}"


def _probe_gitlab(token: str, remote_url: Optional[str]):
    base = _base_from_remote(remote_url)
    if not base:
        return None, "no host"
    req = urllib.request.Request(
        f"{base}/api/v4/personal_access_tokens/self",
        headers={"PRIVATE-TOKEN": token})
    try:
        with urllib.request.urlopen(req, timeout=PROBE_TIMEOUT_SECONDS) as r:
            body = json.loads(r.read(65536))
    except urllib.error.HTTPError as e:
        return None, f"http {e.code}"          # 404 = pre-15.5 / deploy token
    except Exception as e:  # noqa: BLE001
        return None, f"{type(e).__name__}"
    # Shape check (review B2): the self-token payload always carries an id
    # and an active flag. A proxy/SSO page answering 200 with something
    # else must stay a probe error, not become "verified, no expiry".
    if not isinstance(body, dict) or "id" not in body or "active" not in body:
        return None, "unexpected response shape"
    if body.get("active") is False:
        return None, "token inactive"
    exp = body.get("expires_at")
    return (str(exp), None) if exp else (None, None)


def _probe_github(token: str, remote_url: Optional[str]):
    base = _base_from_remote(remote_url)
    if not base:
        return None, "no host"
    host = base.split("://", 1)[1]
    public = host in ("github.com", "api.github.com")
    api_base = "https://api.github.com" if public \
        else f"{base}/api/v3"                  # GitHub Enterprise layout
    req = urllib.request.Request(
        f"{api_base}/rate_limit",              # cheapest authenticated endpoint
        headers={"Authorization": f"Bearer {token}",
                 "Accept": "application/vnd.github+json"})
    chain = False
    try:
        with urllib.request.urlopen(req, timeout=PROBE_TIMEOUT_SECONDS) as r:
            raw = r.read(65536)
            exp = r.headers.get("github-authentication-token-expiration")
    except urllib.error.HTTPError as e:
        # Chain condition (codex tightening + LIVE e2e finding 2026-07-10):
        # path-not-found/gone answers (404/405/410) mean "this host is not
        # a live GitHub API" — 410 is what REAL GitLab returns for the
        # retired /api/v3 path (observed on the production internal GitLab;
        # 404-only missed it). A GHE 401/500 is a real GitHub speaking and
        # must NOT be re-probed as GitLab.
        chain = not public and e.code in (404, 405, 410)
        err = f"http {e.code}"
    except urllib.error.URLError as e:
        # Connection-level failure (e.g. the GHE path guessed https where
        # the host only serves http, or the /api/v3 port is closed). For a
        # non-public host this is the other "not actually GitHub" signal.
        chain = not public
        err = f"URLError: {getattr(e, 'reason', '')}" [:60].strip()
    except Exception as e:  # noqa: BLE001
        return None, f"{type(e).__name__}"
    else:
        # Shape check (review B2): a real GitHub rate_limit body is a JSON
        # object with "resources". Anything else (SSO portal, proxy splash)
        # is NOT a verification even without the expiration header — and it
        # does NOT chain to GitLab either (codex final gate #3): a 200 from
        # a proxy proves nothing about what sits behind it, and the chain
        # contract is strictly 404/405/URLError.
        try:
            parsed = json.loads(raw)
        except Exception:  # noqa: BLE001
            parsed = None
        if not isinstance(parsed, dict) or "resources" not in parsed:
            return None, "unexpected response shape"
        return (exp, None) if exp else (None, None)
    # Self-hosted host labeled 'github' that is not answering as GitHub is
    # very often a self-hosted GitLab: the landing page historically labeled
    # EVERY remote onboard 'github' (dead settings modal pinned the platform
    # default), so the primary internal-GitLab wikis carry repo_type github.
    # Chain ONE GitLab self-probe against the SAME base — the token travels
    # only to the host that already receives it for git operations.
    if chain:
        exp2, err2 = _probe_gitlab(token, remote_url)
        if err2 is None:
            return exp2, None
    return None, err
