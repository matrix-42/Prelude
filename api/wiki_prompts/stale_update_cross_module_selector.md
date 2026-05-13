You are maintaining a multi-module code wiki. Module-level pages have already been
updated. Now decide which top-level *synthesis* pages (architecture overviews,
cross-module summaries) also need refreshing given the same set of changes.

# Repo

Repo name: {repo_display_name}
Repo root: {repo_root}
Wiki root: {wiki_root}
Cross-module pages live at: {repo_pages_dir}

# Changes since last update

{commit_count} commits between `{since_short}` and `{head_short}`:

{commit_log}

Files changed:

{changed_files}

# Module-level pages already updated this run

{module_updates_block}

# Your task

Use `Read`, `Grep`, `Glob` to inspect the cross-module pages at `{repo_pages_dir}`.
Decide which ones are now stale given the changes above. Typical candidates:
architecture overviews that mention the changed modules, API reference pages that
aggregate across modules, or data-flow diagrams that touch changed services.

Output a single JSON object:

{{
  "to_update": [
    {{"page_id": "__repo__<stem>", "priority": <1..5>, "reason": "<one sentence>"}},
    ...
  ],
  "summary": "<one sentence>"
}}

Cap: you may select at most {max_cross_module} pages. If none need updating, return
an empty `to_update` list.

Output ONLY the JSON object.
