"""Contract test for `next.config.ts:rewrites()` — single-ingress form.

S1 of docs/SINGLE_INGRESS_IMPL.md replaced the per-endpoint allowlist with
a catch-all. The contract is now DESTINATION-based (codex review): what
matters is where representative paths RESOLVE, and that the three
path-TRANSLATING rules precede the catch-all (first match wins). The
allowlist-maintenance burden — and its forgot-an-entry silent-404 class —
is gone by construction.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

CONFIG = (Path(__file__).resolve().parents[2] / "next.config.ts").read_text()


def _rules():
    """Parse (source, destination) pairs in declaration order (fallback tier)."""
    body = CONFIG[CONFIG.index("async rewrites()"):]
    body = body[: body.index("\n  },")]
    pairs = re.findall(
        r"source:\s*'([^']+)'[^}]*?destination:\s*`\$\{TARGET_SERVER_BASE_URL\}([^`]*)`",
        body, re.S)
    return pairs


def test_catch_all_excludes_dynamic_proxy_prefixes():
    """BOTH naive placements failed live (2026-07-03): a plain /api/:path*
    hijacked the DYNAMIC token-injecting proxies (stats/[...path] → UI
    403s); a fallback-tier catch-all let the dynamic PAGE [owner]/[repo]
    swallow every 2-segment endpoint (/api/quota → HTML). The contract:
    the catch-all stays in the plain (afterFiles) tier so it beats pages,
    with a regex EXCLUDING the dynamic-proxy prefixes so their handlers
    keep control."""
    sources = [s for s, _ in _rules()]
    assert CATCH_ALL_SRC in sources
    # exclusion semantics: dynamic-proxy paths do NOT resolve via rewrites…
    assert _resolve("/api/stats/headline") is None
    assert _resolve("/api/stats") is None
    assert _resolve("/api/wiki/conflicts/some__key") is None
    # …while 2-segment endpoints and everything else DO.
    assert _resolve("/api/quota") == "/api/quota"
    assert _resolve("/api/jobs") == "/api/jobs"
    # plain /api/wiki/conflicts (static route file exists; filesystem wins
    # before this tier anyway, but the rewrite must also not corrupt it)
    assert _resolve("/api/wiki/conflicts") == "/api/wiki/conflicts"


CATCH_ALL_SRC = "/api/:path((?!stats/|stats$|wiki/conflicts/).*)"


def _resolve(path: str):
    """First-match-wins resolution, mirroring Next.js semantics (incl. the
    regex-constrained catch-all)."""
    import re as _re
    for src, dst in _rules():
        if src == CATCH_ALL_SRC:
            rest = path[len("/api/"):] if path.startswith("/api/") else None
            if rest is not None and _re.match(
                    r"(?!stats/|stats$|wiki/conflicts/).*$", rest):
                return dst.replace(":path", rest)
        elif ":path*" in src:
            prefix = src[: src.index(":path*")]
            if path.startswith(prefix):
                return dst.replace(":path*", path[len(prefix):])
        elif src == path:
            return dst
    return None


def test_translating_rules_precede_catch_all():
    sources = [s for s, _ in _rules()]
    catch = sources.index(CATCH_ALL_SRC)
    for translated in ("/api/auth/status", "/api/auth/validate",
                       "/api/lang/config"):
        assert sources.index(translated) < catch, translated


def test_resolved_destinations():
    # Path-translating rules strip the /api prefix.
    assert _resolve("/api/auth/status") == "/auth/status"
    assert _resolve("/api/auth/validate") == "/auth/validate"
    assert _resolve("/api/lang/config") == "/lang/config"
    # Legacy non-/api paths forward verbatim.
    assert _resolve("/local_repo/structure") == "/local_repo/structure"
    assert _resolve("/export/wiki/x/y") == "/export/wiki/x/y"
    # Everything else under /api falls through to the catch-all, same path —
    # including every skill endpoint and endpoints that do not exist yet.
    for p in ("/api/wiki/lookup/resolve",
              "/api/wiki/lookup/list/some__key__b-1__en",
              "/api/wiki/lookup/page/k/p",
              "/api/wiki/lookup/search/k",
              "/api/analytics/interactions/start",
              "/api/analytics/interactions/itx-1/events",
              "/api/analytics/interactions/itx-1/finish",
              "/api/wiki/generate",
              "/api/quota",
              "/api/some/future/endpoint"):
        assert _resolve(p) == p, p


def test_conflicts_route_handles_post_passthrough():
    """The conflicts route file owns its path for ALL methods — without an
    exported POST the skill's conflict report got 405 and fail-open dropped
    it (live, 2026-07-03)."""
    route = (Path(__file__).resolve().parents[2] / "src" / "app" / "api" /
             "wiki" / "conflicts" / "route.ts").read_text()
    assert "export async function POST" in route


def test_app_router_handlers_exist_for_privileged_paths():
    """The token-injecting proxies must stay as app-router routes (they
    outrank rewrites); if someone deletes them the catch-all would forward
    the browser straight to token-gated backend routes -> 401s in the UI."""
    root = Path(__file__).resolve().parents[2] / "src" / "app" / "api"
    for handler in ("stats", "audit", "wiki/conflicts"):
        assert (root / handler).exists(), handler
