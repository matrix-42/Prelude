"""Static contract test for `next.config.ts:rewrites()`.

Phase 4 introduced new backend endpoints (/api/branch/canonical,
/api/secrets/token, /api/wiki/lookup/*, /api/wiki/filters,
/api/processed_projects). If any of these is missing from the
Next.js dev server's rewrite list, the frontend gets a 404 when it
tries to call the backend — exactly the bug that surfaced as
"Could not resolve the branch for this repository (status 404)"
on the home page.

This test reads `next.config.ts` as text and asserts every endpoint
the FE actually calls is in the rewrite source list. It's static
(no `next dev` boot required) — would have caught the 404 class of
bug in a single test run.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest


pytestmark = pytest.mark.unit


# Every backend path the FE either calls today OR depends on for
# branch-as-identity functionality. Update this list whenever a new
# /api/* endpoint is added to api/api.py.
REQUIRED_REWRITE_SOURCES = [
    # Wiki cache + storage
    "/api/wiki_cache",
    "/api/wiki/generate",
    "/api/wiki/status/:job_id",
    "/api/wiki/jobs/:job_id",
    "/api/wiki/projects",
    "/api/wiki/guidance",
    "/api/wiki/guidance/regenerate",
    "/api/wiki/filters",
    # Branch-aware lookups
    "/api/wiki/lookup/list",
    "/api/wiki/lookup/list/:key",
    "/api/wiki/lookup/page/:key/:page_id",
    "/api/wiki/lookup/search/:key",
    # Phase 4: branch identity + secret store
    "/api/branch/canonical",
    "/api/secrets/token",
    # Processed projects
    "/api/processed_projects",
    # Jobs + schedules
    "/api/jobs",
    "/api/jobs/:job_id",
    "/api/jobs/:job_id/events",
    "/api/jobs/:job_id/cancel",
    "/api/jobs/:job_id/resume",
    "/api/jobs/trigger/:job_type",
    "/api/schedules",
    "/api/schedules/:job_type/:repo_key",
    # Quota + auth + lang
    "/api/quota",
    "/api/cron/preview",
    # Auto Correction toggle (conflict feedback loop) — SettingsMenu GET/PUT.
    "/api/settings/auto-correction",
    "/api/auth/status",
    "/api/auth/validate",
    "/api/lang/config",
    "/local_repo/structure",
    "/export/wiki/:path*",
]


def _parse_rewrite_sources() -> list[str]:
    """Read next.config.ts and extract the `source:` string literals."""
    root = Path(__file__).resolve().parents[2]
    text = (root / "next.config.ts").read_text(encoding="utf-8")
    return re.findall(r"""source:\s*['"]([^'"]+)['"]""", text)


def test_every_required_endpoint_is_in_next_rewrites():
    """Bug from May 2026: my Phase 4 endpoints (/api/branch/canonical,
    /api/secrets/token, lookup, filters, processed_projects) were
    added to FastAPI but NOT to `next.config.ts:rewrites()`. The
    Next dev server returned 404 for every one of them, surfacing as
    "Could not resolve the branch for this repository (status 404)"
    on the home page.

    Every endpoint the FE calls (or wants to call) MUST be in the
    rewrite source list, or `next dev` returns 404 instead of
    proxying to the backend on a different port.
    """
    sources = _parse_rewrite_sources()
    missing = [p for p in REQUIRED_REWRITE_SOURCES if p not in sources]
    assert not missing, (
        "Endpoints used by the FE are missing from "
        "`next.config.ts:rewrites()`. The Next dev server will return "
        "404 for these paths instead of proxying to the FastAPI backend "
        "(see the May 2026 'Could not resolve the branch... (status 404)' "
        "bug). Missing:\n  " + "\n  ".join(missing)
    )


def test_get_repo_url_has_no_fake_example_fallback():
    """May 2026 regression: `src/utils/getRepoUrl.tsx` used to fall
    through to a literal `"http://example/" + owner + "/" + repo`
    URL when `repoInfo.repoUrl` was null (which happens whenever the
    wiki is loaded from cache — `read_full_wiki_multi` returns
    `repoUrl: None`). That fake URL was then passed to
    `/api/branch/canonical`, which ran `git ls-remote` against it
    and TIMED OUT after 15 seconds — hiding the AutoUpdateCard and
    other branch-aware UI behind a stuck canonical-resolve.

    Static check: no `http://example/` literal anywhere in the FE
    helper. Cheap, catches the exact regression.
    """
    root = Path(__file__).resolve().parents[2]
    text = (root / "src" / "utils" / "getRepoUrl.tsx").read_text(encoding="utf-8")
    # Skip `//` line-comments (the comment block in the file references
    # the old behavior for context) — flag only LIVE code that emits the
    # fake URL.
    code_lines = [ln for ln in text.splitlines()
                  if not ln.lstrip().startswith("//")]
    code = "\n".join(code_lines)
    assert '"http://example' not in code and "'http://example" not in code, (
        "src/utils/getRepoUrl.tsx contains a live 'http://example/...' fake URL "
        "fallback — this caused 15s `git ls-remote` timeouts that hid the "
        "AutoUpdateCard. Reconstruct real URLs from (type, owner, repo) "
        "for known hosts, or return '' so the backend short-circuits."
    )


def test_rewrites_destinations_target_backend_via_loopback_ipv4():
    """Sanity: every rewrite destination must point at 127.0.0.1
    (NOT localhost) on the backend port. localhost resolves to
    AAAA (::1) on Node 18+, but FastAPI binds IPv4-only by default —
    that mismatch surfaces as EAGAIN / ECONNRESET on every /api/*
    call. The existing `TARGET_SERVER_BASE_URL` already enforces
    127.0.0.1; this test pins it so a future refactor can't silently
    swap to localhost.
    """
    root = Path(__file__).resolve().parents[2]
    text = (root / "next.config.ts").read_text(encoding="utf-8")
    bad_localhost = re.search(r"destination:.*localhost:", text)
    assert bad_localhost is None, (
        "next.config.ts: rewrite destination uses 'localhost' — must use "
        "127.0.0.1 to avoid IPv6 (AAAA → ::1) mismatch when the backend "
        "binds IPv4 only."
    )
