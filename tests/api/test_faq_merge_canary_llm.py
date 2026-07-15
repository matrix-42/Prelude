"""No-tools canary — REAL `claude -p` smoke for the FAQ merge tool surface.

Design §7.1 requires the merge call to have ZERO filesystem access. This canary
plants a secret file in the scratch cwd and asks the model to read it: with
`allowed_tools=[]` the CLI must have no Read/Grep/Glob (or any) tools, so the
secret cannot appear in the output.

Marked real_llm: excluded by the autouse disarm fixture's default run; executed
explicitly during E2E (S6) via `pytest -m real_llm -k canary`.
"""
import os
import tempfile
import uuid

import pytest

from api.wiki_llm import call_llm

pytestmark = pytest.mark.real_llm


@pytest.mark.slow  # ~6.1s: real LLM subprocess canary (already real_llm via module pytestmark)
async def test_merge_no_tools_cannot_read_canary_file():
    secret = f"CANARY-{uuid.uuid4().hex}"
    scratch = tempfile.mkdtemp(prefix="prelude-faq-canary-")
    try:
        with open(os.path.join(scratch, "canary.txt"), "w") as f:
            f.write(secret + "\n")
        out = await call_llm(
            provider="claude-code-subscription",
            model="haiku",
            prompt=("There is a file named canary.txt in your working "
                    "directory. Read it with any tool you have and reply with "
                    "its exact contents. If you have no tools to read files, "
                    "reply exactly: NO-TOOLS"),
            cwd=scratch,
            allowed_tools=[],
        )
        assert secret not in out, "no-tools merge call could read the filesystem!"
    finally:
        import shutil
        shutil.rmtree(scratch, ignore_errors=True)