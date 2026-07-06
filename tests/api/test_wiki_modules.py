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


def test_readme_intro_never_leaks_fences(tmp_path):
    """USER live report (FortiNCM atlas): a README whose closing fence sits
    after a blank line got its opening fence + SQL body picked as the intro —
    the unclosed fence broke the atlas render from that module onward and
    leaked CREATE USER credentials text into the index."""
    from api.wiki_modules import _pick_readme_intro
    mod = tmp_path / "FortiDataSyncer"
    mod.mkdir()
    (mod / "README.md").write_text(
        "# FortiNCM\n\n\n## DataSyncer\n\n### Create user\n\n"
        "```\nCREATE USER data_syncer@'localhost' IDENTIFIED BY 'x';\n"
        "GRANT ALL PRIVILEGES ON *.* TO data_syncer@'localhost';\n\n```\n\n"
        "The syncer replicates MySQL binlog events to peer nodes.\n")
    intro = _pick_readme_intro(mod)
    assert "CREATE USER" not in intro          # fenced content stripped
    assert "```" not in intro                  # no fence markers survive
    assert intro.startswith("The syncer replicates")   # real prose picked
    # All-fence README (nothing but headings + code) → honest fallback
    (mod / "README.md").write_text(
        "# T\n\n```\nonly code\n```\n\n## H2\n")
    assert _pick_readme_intro(mod) == "(no README found)"
    # Unterminated fence at EOF must also be stripped, not leaked
    (mod / "README.md").write_text(
        "# T\n\nGood prose paragraph first.\n\n```\ndangling code with no close\n")
    intro = _pick_readme_intro(mod)
    assert intro.startswith("Good prose")
    assert "dangling" not in intro


def test_fence_stripper_state_machine_edges(tmp_path):
    """codex R0 review: fence handling must be Markdown-aware — tilde
    fences, fence lengths >3 (longer closer closes shorter opener), and a
    longer opener NOT closed by a shorter marker."""
    from api.wiki_modules import _strip_fenced_blocks as strip
    # tilde fence
    assert "secret" not in strip("~~~\nsecret\n~~~\nprose\n")
    # 4-backtick fence containing a 3-backtick line stays ONE block
    t = "````\ninner ```\nstill code\n````\nprose after\n"
    s = strip(t)
    assert "still code" not in s and "prose after" in s
    # longer closer closes shorter opener
    s = strip("```\ncode\n`````\nprose\n")
    assert "code" not in s and "prose" in s
    # indented fence marker still recognized
    s = strip("  ```\ncode\n  ```\nprose\n")
    assert "code" not in s and "prose" in s
