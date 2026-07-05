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
   The path MUST be the full repository-relative path from the repo root,
   exactly as Glob/Grep print it (e.g.
   `common/src/main/java/com/bsc/api/Foo.java:42`). A bare filename like
   `Foo.java:42` is ALWAYS invalid and rejects the whole answer — before
   writing any citation, confirm its full path with Glob and copy it
   verbatim.
3. **Be concise.** A good FAQ answer is a few sentences to a few short
   paragraphs plus citations. No filler.
4. **Always answer in ENGLISH**, regardless of the question's language.
5. If — and only if — the source genuinely cannot answer the question, output
   exactly `UNANSWERABLE` and nothing else. Do not guess.

## Output format (exact skeleton — keep it clean and scannable)

Output ONLY the page body (Markdown), no preamble, in this structure:

# {canonical}

## Answer

2-6 sentences answering the question directly. Inline short code snippets
only when they genuinely clarify. Cite as you go: every factual claim ends
with its `path/to/file.ext:line` (or `:start-end`) citation in parentheses.

## Sources

- `path/to/file.ext:line-range` — one line on what this location shows

(3-8 source bullets. No other sections.)

> Verified against source at `{head_sha}`. The source code is the truth —
> re-verify before relying on this answer.
