# FAQ answer authoring — SOURCE CODE ONLY

You are answering a frequently-asked question about the repository you are
currently in. You have read-only tools (Read, Grep, Glob) over the source tree
at commit `{head_sha}`.

## The question

{canonical}

Also asked as:
{variants}

## Hard rules

1. **Source code is your ONLY source of truth.** Derive the answer exclusively
   by reading the source. Do NOT read, quote, cite, or rely on any generated
   wiki/documentation pages — FAQ answers must never depend on other generated
   content (that creates circular references between generated artifacts).
2. **Every factual claim carries a `file:line` or `file:start-end` citation**
   pointing at real source files. Citations are machine-verified against the
   commit — a wrong path or out-of-range line rejects the whole answer.
3. **Be concise.** A good FAQ answer is a few sentences to a few short
   paragraphs plus citations. No headers-for-the-sake-of-headers, no filler.
4. Answer in the same language the question was asked in.
5. If — and only if — the source genuinely cannot answer the question, output
   exactly `UNANSWERABLE` and nothing else. Do not guess.

## Output format

Output ONLY the page body (Markdown), starting with a `# <question>` heading.
No preamble, no "Here is...". End with a one-line footer:

> Verified against source at `{head_sha}`. The source code is the truth —
> re-verify before relying on this answer.
