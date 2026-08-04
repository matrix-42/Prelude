"""Contracts every prompt template under api/wiki_prompts/ must satisfy.

Two classes of defect these pin, both of which are invisible at review time
because the template renders without error either way:

1. **Placeholders in the header comment.** Templates are rendered with
   `str.format()`, which does not know what an HTML comment is. A documentation
   line such as `<!-- Variables: {page_content} -->` therefore receives a second
   full copy of every value, silently doubling the payload sent to the model.
   Variable names are documented WITHOUT braces for exactly this reason.

2. **Tools a prompt claims but the call site does not grant.** `call_llm`
   grants a fixed read-only allowlist unless a caller overrides it. A prompt
   that advertises a tool outside that allowlist pushes the model into a
   permission refusal, and a short refusal is discarded as a stub — so the page
   can vanish rather than merely being wrong.
"""
import re
import string
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

PROMPT_DIR = Path(__file__).resolve().parents[2] / "api" / "wiki_prompts"

# The allowlist call_llm passes when a caller does not override it.
DEFAULT_TOOLS = {"Read", "Grep", "Glob"}

# Tool names a prompt might plausibly name. Anything here that is not in
# DEFAULT_TOOLS is un-granted on every current call path.
KNOWN_TOOL_NAMES = {
    "Read", "Grep", "Glob", "Bash", "Write", "Edit", "NotebookEdit",
    "WebFetch", "WebSearch", "Task",
}

# faq_merge is the one prompt invoked with allowed_tools=[] (api/faq_merge.py),
# i.e. no tools at all.
NO_TOOL_PROMPTS = {"faq_merge.md"}


def prompt_files():
    return sorted(PROMPT_DIR.glob("*.md"))


def header_comment(text: str) -> str:
    """The leading HTML comment block, i.e. everything before the first blank
    line that is not a comment. Templates open with `<!-- Prompt: X -->` and an
    optional `<!-- Variables ... -->` line."""
    out = []
    for line in text.split("\n"):
        if line.strip().startswith("<!--") or (out and not line.strip()):
            out.append(line)
            if out and not line.strip():
                break
        elif line.strip().startswith("<!--"):
            out.append(line)
        else:
            break
    return "\n".join(out)


def placeholders(text: str) -> set:
    return {f for _, f, _, _ in string.Formatter().parse(text) if f}


def test_prompt_dir_is_populated():
    """Guard the guard: an empty glob would make every test below vacuous."""
    assert len(prompt_files()) >= 20


@pytest.mark.parametrize("path", prompt_files(), ids=lambda p: p.name)
def test_header_comment_has_no_format_placeholders(path: Path):
    """A placeholder in the header comment duplicates the entire payload."""
    head = header_comment(path.read_text(encoding="utf-8"))
    found = placeholders(head)
    assert not found, (
        f"{path.name}: header comment contains format placeholder(s) {sorted(found)}. "
        f"str.format() substitutes these, sending a second copy of every value. "
        f"Document variable names without braces."
    )


@pytest.mark.parametrize("path", prompt_files(), ids=lambda p: p.name)
def test_prompt_claims_only_granted_tools(path: Path):
    """A prompt may not advertise a tool its call site does not grant."""
    text = path.read_text(encoding="utf-8")
    granted = set() if path.name in NO_TOOL_PROMPTS else DEFAULT_TOOLS
    claimed = {
        name for name in KNOWN_TOOL_NAMES
        # Bold or backticked mentions are how these prompts name a tool they
        # want used; prose like "read the file" must not trip this.
        if re.search(rf"\*\*{name}\*\*|`{name}`", text)
    }
    ungranted = claimed - granted
    assert not ungranted, (
        f"{path.name}: names tool(s) {sorted(ungranted)} that call_llm does not "
        f"grant (granted here: {sorted(granted) or 'none'}). The model will hit a "
        f"permission refusal, and a short refusal is discarded as a stub."
    )


def test_default_tool_allowlist_is_still_read_only():
    """Pins the allowlist the two tests above are written against, so a change
    to call_llm cannot silently make them assert the wrong contract."""
    src = (PROMPT_DIR.parent / "wiki_llm.py").read_text(encoding="utf-8")
    assert '"--allowedTools", "Read", "Grep", "Glob"' in src, (
        "call_llm's default allowlist changed; update DEFAULT_TOOLS here and "
        "re-check every prompt's tool section."
    )
