You are updating one wiki page in place. Preserve everything not affected by the changes; modify only what the changes actually affect.

# Page

Page ID: `{page_id}`
Page file (absolute path; read it with `Read`): `{page_path}`
Wiki pages directory (other pages live here, use `Grep` for cross-references): `{wiki_root}`

# Why this page was selected

{selection_reason}

# Changes the page should reflect

Source files this page references (per the manifest):

{page_sources}

Recent commits ({commit_count}, between `{since_short}` and `{head_short}`):

{commit_log}

Diff ({diff_scope}):

```
{page_diff}
```

# Tools

`Read`, `Grep`, `Glob`. Use them to:
- Read the existing page (always do this first).
- Read changed source files at the repo root if you need to understand the new behavior.
- Grep other wiki pages for incoming cross-references to this page (links you must keep working).

**If the diff above is empty, module-scoped, or does not explain the selection
reason: INVESTIGATE before deciding.** The manifest's source list for this page
may be incomplete — an empty per-file diff is NOT evidence that the page is
current. Grep the repo for the symbols/components named in the selection reason
and the commit subjects, read the relevant changed source, and compare against
what the page claims. Only after that investigation may you conclude "no
changes needed" — and say what you checked in the summary.

You CANNOT write or edit files. Output your changes as a structured JSON response below.

# Output format — pick one mode

Output a single JSON object, no surrounding prose, no code fences.

## Mode `edits` (preferred when changes are bounded)

```
{{
  "mode": "edits",
  "edits": [
    {{
      "op": "replace_section_body",
      "heading_path": ["Authentication", "Token validation"],
      "new_body": "Updated paragraph...\\n\\nMore details..."
    }},
    {{
      "op": "append_after_section",
      "heading_path": ["API"],
      "new_markdown": "## New endpoint\\n\\nDescription..."
    }},
    {{
      "op": "remove_section",
      "heading_path": ["Deprecated"]
    }}
  ],
  "summary": "<one human sentence: what changed and why>"
}}
```

Three operations:
- `replace_section_body` — replace everything between the heading and the next same-or-higher-level heading. Subsections are folded into the parent's body extent (intentional — matches markdown's "section" semantics).
- `append_after_section` — insert markdown at the end of a section.
- `remove_section` — drop the heading and its body.

`heading_path` is the chain of heading titles from outermost to the target. Suffix matches against actual section paths, so you can supply just the trailing few titles when they're unique. If a heading is ambiguous, supply more of the path.

## Mode `full_rewrite` (use when changes are pervasive — > 50% of the page would be touched)

```
{{
  "mode": "full_rewrite",
  "content": "<full new markdown of the page, including its top-level heading>",
  "summary": "<one human sentence>"
}}
```

# Rules

- Preserve sections unaffected by the diff verbatim. The point of in-place update is NOT to re-derive the page from scratch; it's to apply only what the diff implies.
- Preserve cross-references to other wiki pages. If you change a section header that other pages link to, that breaks links.
- Do not invent code that isn't in the diff or the source. Read the source if you need to be sure.
- If the diff is purely cosmetic (formatting, comments, renames that don't surface in the wiki), output `{{"mode": "edits", "edits": [], "summary": "..."}}` — empty edits with a clear summary.

Output ONLY the JSON object.
