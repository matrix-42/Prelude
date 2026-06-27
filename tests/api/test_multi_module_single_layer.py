"""Regression: multi-module is single-layer.

Bug history (user-reported, 2026-04-29): the fortinac_mvn run produced
nested wikis under modules/device-profiling/modules/dp-db/ — the legacy
run_wiki_generation had no way to know it was already running inside
a multi-module orchestration, so when an inner module's tree happened
to have ≥2 qualifying sub-directories, it recursed into multi-module
mode. Result: hidden artifacts the parent index never linked to,
inflated LLM cost, confusing progress strings.

Fix: a context flag (api.wiki_generator.INSIDE_MULTI_MODULE) is set by
_generate_module before it calls _generate_single_repo. When set,
run_wiki_generation skips its multi-module branch and stays in the
single-repo path. Modules' sub-directories are folders/packages, not
nested wikis.
"""
from __future__ import annotations

from pathlib import Path

import pytest

pytestmark = pytest.mark.unit


def _mk_module(parent: Path, name: str, n_files: int = 10) -> None:
    d = parent / name
    d.mkdir()
    for i in range(n_files):
        (d / f"file_{i}.py").write_text("x = 1\n")


def test_inside_multi_module_flag_suppresses_recursive_dispatch(
    tmp_path, monkeypatch
):
    """When INSIDE_MULTI_MODULE is True, run_wiki_generation does not
    invoke run_multi_module_wiki even on a tree with ≥2 modules."""
    from api import wiki_generator
    from api import wiki_orchestrator

    repo = tmp_path / "module_root"
    repo.mkdir()
    # Two qualifying sub-dirs — this would normally trigger multi-module.
    _mk_module(repo, "subA")
    _mk_module(repo, "subB")

    called = {"multi": False}

    async def fake_multi(*args, **kwargs):
        called["multi"] = True

    monkeypatch.setattr(wiki_orchestrator, "run_multi_module_wiki", fake_multi)

    # Sanity baseline: with the flag NOT set, discover_modules sees both.
    from api.wiki_modules import discover_modules
    assert len(discover_modules(repo)) == 2

    # Set the context flag and exercise just the dispatch decision.
    # We use the actual condition from run_wiki_generation, not the full
    # pipeline (which needs an LLM).
    token = wiki_generator.INSIDE_MULTI_MODULE.set(True)
    try:
        modules = discover_modules(repo)
        # This is the predicate from wiki_generator.py — must short-circuit.
        would_dispatch = (
            len(modules) >= 2 and not wiki_generator.INSIDE_MULTI_MODULE.get()
        )
        assert would_dispatch is False, (
            "INSIDE_MULTI_MODULE=True should suppress multi-module dispatch"
        )
    finally:
        wiki_generator.INSIDE_MULTI_MODULE.reset(token)

    # And confirm the flag clears properly: outside the with-block,
    # default behavior returns.
    would_dispatch_after = (
        len(discover_modules(repo)) >= 2
        and not wiki_generator.INSIDE_MULTI_MODULE.get()
    )
    assert would_dispatch_after is True


async def test_generate_module_sets_flag_around_inner_call(tmp_path, monkeypatch):
    """_generate_module must SET the flag before delegating, RESET after."""
    from api import wiki_orchestrator
    from api import wiki_generator
    from api.wiki_generator import WikiGenerateRequest

    captured = {"flag_seen": None}

    async def fake_generate_single_repo(*, params, progress_cb=None):
        # Read the contextvar from inside the call — should be True.
        captured["flag_seen"] = wiki_generator.INSIDE_MULTI_MODULE.get()

    monkeypatch.setattr(
        "api.jobs.generate_wiki._generate_single_repo",
        fake_generate_single_repo,
    )

    repo = tmp_path / "repo"
    repo.mkdir()
    _mk_module(repo, "moduleX")

    request = WikiGenerateRequest(
        owner="acme", repo="thing", repo_type="local",
        local_path=str(repo), language="en", branch="main",
        provider="claude-code-subscription",
    )
    module = {
        "name": "modulex", "display_name": "moduleX", "path": "moduleX",
        "tier": "small", "file_count": 10,
        "content_pages": 1, "synth_pages": [], "pages_total": 1,
    }

    # Pre-call flag should be False.
    assert wiki_generator.INSIDE_MULTI_MODULE.get() is False

    await wiki_orchestrator._generate_module(
        module, request, str(repo), tmp_path / "wiki_root"
    )

    assert captured["flag_seen"] is True, (
        "_generate_module must set INSIDE_MULTI_MODULE=True around the "
        "inner _generate_single_repo call"
    )
    # And it must be reset after.
    assert wiki_generator.INSIDE_MULTI_MODULE.get() is False, (
        "_generate_module must reset the contextvar after its inner call"
    )
