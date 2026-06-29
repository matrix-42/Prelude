"""Regression: the structure parser must tolerate an LLM preamble before
<wiki_structure>. The model commonly prepends a sentence (esp. on small
repos); requiring the tag at the very START caused spurious 3-attempt
generation failures. parse_wiki_structure_xml extracts the tag block from
anywhere, so a preamble is valid; only true head-truncation (no opening
tag at all) should be rejected.
"""
from __future__ import annotations

import pytest

from api.wiki_analysis import parse_wiki_structure_xml

pytestmark = pytest.mark.unit

_BODY = ("<wiki_structure><title>T</title><pages>"
         "<page><id>page-1</id><title>P1</title></page>"
         "<page><id>page-2</id><title>P2</title></page>"
         "</pages></wiki_structure>")


def test_parses_with_leading_preamble():
    resp = "Sure! Here's the structure I'll use.\n\n" + _BODY
    out = parse_wiki_structure_xml(resp, expect_sections=False)
    assert out["title"] == "T"
    assert len(out["pages"]) == 2


def test_parses_with_preamble_and_code_fence():
    resp = "Working from the file tree:\n```xml\n" + _BODY + "\n```"
    out = parse_wiki_structure_xml(resp, expect_sections=False)
    assert len(out["pages"]) == 2


def test_gate_present_check_distinguishes_truncation():
    # The run-loop gate uses `"<wiki_structure>" in stripped`. Preamble keeps
    # the tag present (accept); true head-truncation drops it (reject).
    preamble = "blah blah\n" + _BODY
    truncated = "title>T</title></wiki_structure>"  # opening tag lost
    assert "<wiki_structure>" in preamble
    assert "<wiki_structure>" not in truncated
