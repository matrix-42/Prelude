"""Unit tests for wiki_modules.ensure_modules().

ensure_modules() guarantees at least one module for the orchestrator.
- len >= 2: pass through unchanged
- len < 2 and no include filter: synthesize a single synthetic-root module
- len < 2 and include set: return as-is (user-scoped generation, honour it)
"""
from __future__ import annotations

import pytest

pytestmark = pytest.mark.unit


REPO = "myrepo"


def _make_module(name: str) -> dict:
    return {"name": name, "display_name": name, "path": name,
            "file_count": 5, "has_descriptor": False}


class TestEnsureModules:
    def test_two_or_more_modules_pass_through_unchanged(self, tmp_path):
        from api.wiki_modules import ensure_modules
        modules = [_make_module("a"), _make_module("b")]
        result = ensure_modules(tmp_path, modules, REPO)
        assert result == modules

    def test_three_modules_pass_through_unchanged(self, tmp_path):
        from api.wiki_modules import ensure_modules
        modules = [_make_module("a"), _make_module("b"), _make_module("c")]
        result = ensure_modules(tmp_path, modules, REPO)
        assert len(result) == 3
        assert result is modules  # same object, no copy

    def test_empty_modules_synthesizes_root(self, tmp_path):
        from api.wiki_modules import ensure_modules
        (tmp_path / "main.py").write_text("x = 1\n")
        result = ensure_modules(tmp_path, [], REPO, include=None)
        assert len(result) == 1
        root = result[0]
        assert root.get("synthetic_root") is True
        assert root["path"] == "."
        assert root["display_name"] == REPO

    def test_single_module_synthesizes_root(self, tmp_path):
        from api.wiki_modules import ensure_modules
        result = ensure_modules(tmp_path, [_make_module("only")], REPO, include=None)
        assert len(result) == 1
        assert result[0].get("synthetic_root") is True

    def test_include_filter_returns_as_is_for_single_match(self, tmp_path):
        """When include is non-empty, honour scope — no synthetic root."""
        from api.wiki_modules import ensure_modules
        one = [_make_module("webservice")]
        result = ensure_modules(tmp_path, one, REPO, include=["webservice"])
        assert result == one
        assert not result[0].get("synthetic_root")

    def test_include_filter_empty_list_still_synthesizes_root(self, tmp_path):
        """include=[] (empty) is falsy — treated same as None."""
        from api.wiki_modules import ensure_modules
        result = ensure_modules(tmp_path, [], REPO, include=[])
        assert len(result) == 1
        assert result[0].get("synthetic_root") is True

    def test_slug_is_kebab_case_from_repo_name(self, tmp_path):
        from api.wiki_modules import ensure_modules
        result = ensure_modules(tmp_path, [], "MyApp Service", include=None)
        slug = result[0]["name"]
        assert slug == slug.lower()
        assert " " not in slug

    def test_file_count_populated(self, tmp_path):
        from api.wiki_modules import ensure_modules
        (tmp_path / "a.py").write_text("pass\n")
        (tmp_path / "b.py").write_text("pass\n")
        result = ensure_modules(tmp_path, [], REPO, include=None)
        assert result[0]["file_count"] >= 0  # count runs without error
