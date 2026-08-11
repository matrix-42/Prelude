"""Behavior of wiki_postprocess.extract_page_digest and its parity with the
1-line summary extractor.

Synthesis prompts must receive a page's substance; R4 pages open with a
`<details>` source-file block, so any head slice of the raw markdown is a
file list, not a summary. The digest extractor is the guarded path.
"""
from __future__ import annotations

import pytest

from api.wiki_postprocess import _extract_page_summary, extract_page_digest

pytestmark = pytest.mark.unit

PAGE = (
    "<details>\n<summary>Source Files</summary>\n\n"
    "- `src/main/java/com/x/DirectoryActionsService.java`\n"
    "- `src/main/java/com/x/LDAPConfigDto.java`\n"
    "</details>\n\n"
    "# Authentication Module\n\n"
    "Handles LDAP and RADIUS directory configuration.\n\n"
    "It validates connections before saving.\n"
)


class TestExtractPageDigest:
    def test_skips_details_file_list(self):
        digest = extract_page_digest(PAGE, max_chars=500)
        assert "DirectoryActionsService" not in digest
        assert digest.startswith("Handles LDAP")

    def test_joins_prose_lines_within_budget(self):
        digest = extract_page_digest(PAGE, max_chars=500)
        assert "validates connections" in digest

    def test_respects_budget(self):
        digest = extract_page_digest(PAGE, max_chars=30)
        # A single overlong first line truncates to budget + ellipsis.
        assert len(digest) <= 31

    def test_empty_page_yields_empty(self):
        assert extract_page_digest("", max_chars=500) == ""

    def test_page_without_prose_yields_empty(self):
        only_structure = (
            "<details>\n- `A.java`\n</details>\n\n# Title\n\n| a | b |\n> quote\n"
        )
        assert extract_page_digest(only_structure) == ""

    def test_prose_before_main_heading_is_ignored(self):
        page = "Some LLM chatter first.\n\n# Title\n\nReal first paragraph.\n"
        assert extract_page_digest(page).startswith("Real first paragraph")

    def test_fenced_bodies_are_excluded(self):
        page = (
            "# Title\n\nIntro prose.\n\n"
            "```mermaid\ngraph TD\n  PolicyController --> PolicyService\n```\n\n"
            "~~~java\nint x = 1; # not a heading\n~~~\n\n"
            "Closing prose.\n"
        )
        digest = extract_page_digest(page, max_chars=500)
        assert "PolicyController" not in digest
        assert "int x" not in digest
        assert digest == "Intro prose. Closing prose."

    def test_heading_inside_fence_does_not_unlock_prose(self):
        page = "```\n# fake heading in code\nnoise\n```\n\npreamble prose\n\n# Real\n\nBody.\n"
        assert extract_page_digest(page) == "Body."

    def test_longer_fence_swallows_shorter_fence_lines(self):
        # CommonMark: a ````-opened fence closes only on >= 4 backticks.
        page = "# T\n\nIntro.\n\n````python\nsecret_one\n```\nsecret_two\n````\n\nClosing.\n"
        assert extract_page_digest(page, max_chars=500) == "Intro. Closing."

    def test_other_marker_inside_fence_is_content(self):
        # A ~~~ line inside a backtick fence is content, not a closer.
        page = "# T\n\nIntro.\n\n```python\nsecret_one\n~~~\nsecret_two\n```\n\nClosing.\n"
        assert extract_page_digest(page, max_chars=500) == "Intro. Closing."

    def test_four_space_indented_marker_does_not_open_a_fence(self):
        # CommonMark: >3 leading spaces = indented code line, not a fence.
        page = "# T\n\nIntro.\n\n    ```\nVisible prose.\nClosing prose.\n"
        assert extract_page_digest(page, max_chars=500) == (
            "Intro. Visible prose. Closing prose.")

    def test_four_space_indented_marker_does_not_close_a_fence(self):
        page = ("# T\n\nIntro.\n\n```\nsecret\n    ```\nstill secret\n```\n\n"
                "Closing.\n")
        assert extract_page_digest(page, max_chars=500) == "Intro. Closing."


class TestSummaryDigestParity:
    def test_summary_first_line_matches_digest_start(self):
        summary = _extract_page_summary(PAGE)
        digest = extract_page_digest(PAGE, max_chars=500)
        assert summary.startswith("Handles LDAP")
        assert digest.startswith(summary[:40])
