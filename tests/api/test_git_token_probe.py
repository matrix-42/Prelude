"""Probe module tests (token-expiry design, step 3): stubbed HTTP, three-value
outcomes, host derivation, and the hard fail-open rule."""
from __future__ import annotations

import io
import urllib.error
import urllib.request

import pytest

from api import git_token_probe as gtp

pytestmark = pytest.mark.unit


class _Resp:
    def __init__(self, body=b"{}", headers=None):
        self._body = body
        self.headers = headers or {}
    def read(self, n=-1): return self._body
    def __enter__(self): return self
    def __exit__(self, *a): return False


def test_host_derivation():
    f = gtp._host_from_remote
    assert f("https://dops-git106.example.com/o/r.git", "gitlab") == "dops-git106.example.com"
    assert f("https://x-token@gitlab.corp/o/r.git", "gitlab") == "gitlab.corp"
    # FAIL CLOSED for every provider when the remote is unknown (dual-review
    # fix): a public-github fallback would send a GitHub Enterprise token to
    # api.github.com — the token goes only to its OWN provider host.
    assert f(None, "github") is None
    assert f(None, "gitlab") is None            # self-hosted host unknowable


def test_gitlab_expiry_read(monkeypatch):
    # Body carries the self-token shape (id + active) — required since the
    # provider fix round's shape check (review B2).
    monkeypatch.setattr(urllib.request, "urlopen",
        lambda req, timeout: _Resp(b'{"id": 7, "active": true, "expires_at": "2026-12-31"}'))
    exp, err = gtp.probe_expiry("tok", "gitlab", "https://gl.corp/o/r.git")
    assert (exp, err) == ("2026-12-31", None)


def test_gitlab_http_scheme_preserved(monkeypatch):
    """Internal GitLab is often plain HTTP (the primary deployment is) —
    the probe must reuse the remote's scheme, not force https (review B1)."""
    seen = []
    def fake(req, timeout):
        seen.append(req.full_url)
        return _Resp(b'{"id": 7, "active": true, "expires_at": "2026-12-31"}')
    monkeypatch.setattr(urllib.request, "urlopen", fake)
    exp, err = gtp.probe_expiry("tok", "gitlab", "http://gl.corp/o/r.git")
    assert (exp, err) == ("2026-12-31", None)
    assert seen and seen[0].startswith("http://gl.corp/")


def test_gitlab_proxy_200_is_not_verification(monkeypatch):
    """A proxy/SSO page answering 200 without the self-token shape must
    stay a probe error, never "verified, no expiry" (review B2)."""
    monkeypatch.setattr(urllib.request, "urlopen",
        lambda req, timeout: _Resp(b'{"message": "welcome to the portal"}'))
    exp, err = gtp.probe_expiry("t", "gitlab", "https://gl/o/r")
    assert exp is None and err == "unexpected response shape"


def test_gitlab_no_expiry_and_inactive(monkeypatch):
    monkeypatch.setattr(urllib.request, "urlopen",
        lambda req, timeout: _Resp(b'{"id": 7, "active": true, "expires_at": null}'))
    assert gtp.probe_expiry("t", "gitlab", "https://gl/o/r") == (None, None)
    monkeypatch.setattr(urllib.request, "urlopen",
        lambda req, timeout: _Resp(b'{"id": 7, "active": false}'))
    assert gtp.probe_expiry("t", "gitlab", "https://gl/o/r") == (None, "token inactive")


def test_gitlab_pre_155_404(monkeypatch):
    def boom(req, timeout):
        raise urllib.error.HTTPError(req.full_url, 404, "nf", {}, io.BytesIO(b""))
    monkeypatch.setattr(urllib.request, "urlopen", boom)
    exp, err = gtp.probe_expiry("t", "gitlab", "https://old-gl/o/r")
    assert exp is None and err == "http 404"


def test_github_header_and_classic(monkeypatch):
    gh_remote = "https://github.com/o/r.git"
    # rate_limit-shaped body required since the shape check (review B2).
    ok_body = b'{"resources": {"core": {"limit": 5000}}}'
    monkeypatch.setattr(urllib.request, "urlopen",
        lambda req, timeout: _Resp(ok_body, headers={
            "github-authentication-token-expiration": "2026-08-01 00:00:00 UTC"}))
    exp, err = gtp.probe_expiry("t", "github", gh_remote)
    assert exp == "2026-08-01 00:00:00 UTC" and err is None
    monkeypatch.setattr(urllib.request, "urlopen",
        lambda req, timeout: _Resp(ok_body))
    assert gtp.probe_expiry("t", "github", gh_remote) == (None, None)  # classic: no info


def test_github_proxy_200_is_not_verification(monkeypatch):
    """Public github label + a 200 that is not a rate_limit body (SSO
    splash) must stay a probe error (review B2)."""
    monkeypatch.setattr(urllib.request, "urlopen",
        lambda req, timeout: _Resp(b"<html>sso</html>"))
    exp, err = gtp.probe_expiry("t", "github", "https://github.com/o/r.git")
    assert exp is None and err == "unexpected response shape"


def test_github_selfhosted_200_wrong_shape_never_chains(monkeypatch):
    """Codex final gate #3: a NON-public github-labeled host answering 200
    with a non-GitHub body must NOT trigger the GitLab chain — the chain
    contract is strictly 404/405/URLError. A proxy's 200 proves nothing
    about what sits behind it."""
    def fake(req, timeout):
        assert "/api/v4/" not in req.full_url, "must not chain to GitLab"
        return _Resp(b"<html>corporate sso portal</html>")
    monkeypatch.setattr(urllib.request, "urlopen", fake)
    exp, err = gtp.probe_expiry(
        "t", "github", "https://dops-git106.corp/o/r.git")
    assert exp is None and err == "unexpected response shape"


def test_github_no_remote_fails_closed(monkeypatch):
    def never(req, timeout):                     # probe must not even try
        raise AssertionError("no request may leave when the host is unknown")
    monkeypatch.setattr(urllib.request, "urlopen", never)
    assert gtp.probe_expiry("t", "github", None) == (None, "no host")


def test_github_label_on_selfhosted_gitlab_chains_to_gitlab(monkeypatch):
    """Wikis onboarded while the landing page labeled every remote 'github'
    may actually live on a self-hosted GitLab. The GHE path 404s there; the
    probe chains ONE GitLab self-probe against the SAME host and gets the
    real expiry. Both requests must target the remote's own host."""
    seen = []

    def fake(req, timeout):
        seen.append(req.full_url)
        if "/api/v3/" in req.full_url:            # GHE layout -> GitLab 404s it
            raise urllib.error.HTTPError(req.full_url, 404, "nf", {},
                                         io.BytesIO(b""))
        assert "/api/v4/personal_access_tokens/self" in req.full_url
        return _Resp(b'{"id": 7, "active": true, "expires_at": "2026-10-01"}')

    monkeypatch.setattr(urllib.request, "urlopen", fake)
    exp, err = gtp.probe_expiry(
        "t", "github", "https://dops-git106.corp/o/r.git")
    assert (exp, err) == ("2026-10-01", None)
    assert all("dops-git106.corp" in u for u in seen)   # never a foreign host

    # LIVE-DISCOVERED (2026-07-10, production internal GitLab): the retired
    # /api/v3 path answers 410 Gone, not 404 — the chain must fire on it.
    seen.clear()
    def fake_410(req, timeout):
        seen.append(req.full_url)
        if "/api/v3/" in req.full_url:
            raise urllib.error.HTTPError(req.full_url, 410, "gone", {},
                                         io.BytesIO(b""))
        return _Resp(b'{"id": 7, "active": true, "expires_at": "2026-10-01"}')
    monkeypatch.setattr(urllib.request, "urlopen", fake_410)
    exp, err = gtp.probe_expiry(
        "t", "github", "https://dops-git106.corp/o/r.git")
    assert (exp, err) == ("2026-10-01", None)
    assert all("dops-git106.corp" in u for u in seen)

    # HTTP-only internal host (the real deployment): the GHE guess fails at
    # the connection level (URLError) — the chain must still fire, over the
    # remote's own http scheme.
    seen.clear()
    def fake_http(req, timeout):
        seen.append(req.full_url)
        if "/api/v3/" in req.full_url:
            raise urllib.error.URLError("connection refused")
        return _Resp(b'{"id": 7, "active": true, "expires_at": "2026-10-01"}')
    monkeypatch.setattr(urllib.request, "urlopen", fake_http)
    exp, err = gtp.probe_expiry(
        "t", "github", "http://dops-git106.corp/o/r.git")
    assert (exp, err) == ("2026-10-01", None)
    assert all(u.startswith("http://dops-git106.corp") for u in seen)

    # A REAL GitHub Enterprise speaking (401/500 on /api/v3) must NOT be
    # re-probed as GitLab (codex tightening: chain only on 404/405/URLError).
    def ghe_real(req, timeout):
        assert "/api/v3/" in req.full_url, "must not chain to GitLab"
        raise urllib.error.HTTPError(req.full_url, 401, "bad", {},
                                     io.BytesIO(b""))
    monkeypatch.setattr(urllib.request, "urlopen", ghe_real)
    assert gtp.probe_expiry("t", "github", "https://ghe.corp/o/r.git") \
        == (None, "http 401")

    # Public github.com must NOT chain — an HTTP error stays an error.
    def gh_fail(req, timeout):
        assert "api.github.com" in req.full_url
        raise urllib.error.HTTPError(req.full_url, 401, "bad", {},
                                     io.BytesIO(b""))
    monkeypatch.setattr(urllib.request, "urlopen", gh_fail)
    assert gtp.probe_expiry("t", "github", "https://github.com/o/r.git") \
        == (None, "http 401")


def test_fail_open_never_raises(monkeypatch):
    def explode(req, timeout):
        raise RuntimeError("kaboom")
    monkeypatch.setattr(urllib.request, "urlopen", explode)
    exp, err = gtp.probe_expiry("t", "gitlab", "https://gl/o/r")
    assert exp is None and "RuntimeError" in err
    assert gtp.probe_expiry("", "gitlab", None) == (None, "no token")
    assert gtp.probe_expiry("t", "bitbucket", None) == (None, "unsupported")
