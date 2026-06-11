You are maintaining a code wiki for a software repository. The repo has changed since the wiki was last updated, and you need to decide which wiki pages to refresh.

# Repo

Repo name: {repo_display_name}
Repo root (absolute path on disk): {repo_root}
Wiki pages live at (absolute path): {wiki_root}

You have `Read`, `Grep`, and `Glob` tools. Use them to investigate.

# Changes since last update

{commit_count} commits between `{since_short}` and `{head_short}`:

{commit_log}

Files changed (relative to repo root):

{changed_files}

# Mechanically computed candidate pages

These wiki pages reference at least one file that changed. Use this as a starting point — candidates are a hint, not a constraint.

**This list has known poor recall:** many pages have missing or incomplete
source metadata, so absence from this list is WEAK evidence that a page is
unaffected. Do not anchor on it — judge the commit log and changed-file set
on their own merits.

{candidate_block}

# Your task

**Step 1 — Explore freely.**
You have `Read`, `Grep`, and `Glob` tools. The wiki pages live at `{wiki_root}`.
Read any page you want. Grep for symbols, function names, or concepts that appear
in the changed files. Traverse the index at `{wiki_root}/modules/*/pages/` to see
what each page covers.

**Step 2 — Decide what needs updating.**
The mechanically computed candidate list above is a starting point — pages whose
source files changed. It is not a constraint. You may:
- Confirm a candidate (add it to `to_update`)
- Drop a candidate (the diff is cosmetic; add it to `skipped_candidates`)
- Add a page that is NOT a candidate if your investigation shows it is affected
  (e.g., an architecture overview page that now mentions a module you changed)

Do NOT update pages for purely cosmetic diffs (formatting, comment rewords, renames
that don't change documented behaviour). The reader should only notice a page changed
if the change is meaningful.

**Coverage check (required):** before finalizing, group the commit log into its
major themes (e.g. protocol fixes, UI changes, integration work, infra). For each
theme, name the wiki page(s) that document that area — or note that none exists.
Any named page whose documented behaviour the theme changes belongs in `to_update`,
whether or not it was a candidate.

**Step 3 — Output JSON.**
Priority 1 = most urgent (the change is large or central). Priority 5 = nice-to-have.
The orchestrator caps the run at the top {max_pages} pages by priority.

Output a single JSON object, no surrounding prose, no code fences:

```
{{
  "to_update": [
    {{"page_id": "<id>", "priority": <1..5>, "reason": "<one short sentence>"}},
    ...
  ],
  "skipped_candidates": [
    {{"page_id": "<id>", "reason": "<one short sentence>"}},
    ...
  ],
  "summary": "<one human-readable sentence summarizing the update intent>"
}}
```

Page IDs follow the wiki's existing convention — read the manifest at `{manifest_path}` if you need to verify exact IDs. For multi-module wikis, IDs are namespaced as `<module>__<page>` or `__repo__<page>` for top-level synthesis pages.

If no pages need updating (e.g., the diff is purely cosmetic), return an empty `to_update` list with a summary explaining why.

Output ONLY the JSON object. No markdown, no commentary.
