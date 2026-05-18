"""Regression: a multi-module wiki must produce generation.yaml at the
wiki root, even when the orchestrator gets no git_info.

Bug history (user-reported, 2026-04-29): the fortinac_mvn run completed
successfully but never appeared on the home page. Root cause: the only
code path that wrote `generation.yaml` lived inside the `if git_info:`
block at the *end* of run_multi_module_wiki, and was further gated on
`gen_path.is_file()` — i.e. it only updated an existing file. For a
fresh multi-module wiki with no git_info, no marker file was ever
written, and `wiki_storage.list_all_wikis()` (which uses that file as
the multi-module marker) skipped the directory.

Fix: write a minimal generation.yaml at the start of
run_multi_module_wiki, before any module work. The directory is then
discoverable as soon as it has any artifacts.
"""
from __future__ import annotations

from pathlib import Path

import pytest


pytestmark = pytest.mark.unit


async def test_run_multi_module_wiki_creates_generation_yaml(tmp_path, monkeypatch):
    from api import wiki_orchestrator
    from api import wiki_storage
    from api.wiki_generator import WikiGenerateRequest, WikiJob, JobStatus

    # Redirect storage to tmp.
    monkeypatch.setattr(
        wiki_storage, "get_prelude_root", lambda: str(tmp_path)
    )

    request = WikiGenerateRequest(
        owner="acme", repo="thing", repo_type="local",
        local_path=str(tmp_path / "src"), language="en",
        provider="claude-code-subscription",
        branch="main",  # Phase 4 E: branch identity is part of every wiki.
    )
    job = WikiJob(
        job_id="t1", status=JobStatus.GENERATING_PAGES,
        owner="acme", repo="thing", repo_type="local",
        language="en", branch="main",
    )

    # Two stub modules — both classified as "skip" so we don't actually
    # run any LLM. The early generation.yaml write happens before that
    # loop, so we don't need real generation work here.
    modules = [
        {"name": "m1", "display_name": "m1", "tier": "skip",
         "file_count": 0, "content_pages": 0, "synth_pages": [],
         "pages_total": 0, "abs_path": str(tmp_path / "src" / "m1")},
        {"name": "m2", "display_name": "m2", "tier": "skip",
         "file_count": 0, "content_pages": 0, "synth_pages": [],
         "pages_total": 0, "abs_path": str(tmp_path / "src" / "m2")},
    ]

    # _generate_landing reads the wiki_root for module overviews; with
    # no successful modules it returns early, so no LLM is called.
    await wiki_orchestrator.run_multi_module_wiki(
        job_id="t1", job=job, request=request,
        repo_path=str(tmp_path / "src"), modules=modules,
        git_info=None,
    )

    storage_dir = Path(wiki_storage.get_storage_dir(
        request.owner, request.repo, request.repo_type, request.language,
        request.branch,  # Phase 4 E: branch-aware storage dir.
    ))
    gen_path = storage_dir / "generation.yaml"
    assert gen_path.is_file(), (
        f"generation.yaml not written at {gen_path}. "
        f"list_all_wikis() needs this file as the multi-module marker."
    )

    # And confirm list_all_wikis picks it up.
    wikis = wiki_storage.list_all_wikis()
    assert any(w["repo"] == "thing" for w in wikis), (
        f"completed multi-module wiki not in list_all_wikis(): {wikis}"
    )
