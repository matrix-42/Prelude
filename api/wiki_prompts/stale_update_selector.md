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

These wiki pages reference at least one file that changed. Use this as a starting point — you can confirm, drop, or add pages.

{candidate_block}

# Your task

Decide which pages need refreshing based on whether the actual code changes are *semantically meaningful* for what each page documents. A formatting-only change to `auth.py` does not require updating the auth page. A new endpoint added to a controller probably DOES require updating the API page.

You may add pages NOT in the candidate list if your investigation reveals cross-cutting impact (e.g., a new module needs a mention in the architecture overview).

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

Priority 1 = most urgent (the change is large or central). Priority 5 = nice-to-have. The orchestrator will cap the run at the top N pages by priority.

Page IDs follow the wiki's existing convention — read the manifest at `{manifest_path}` if you need to verify exact IDs. For multi-module wikis, IDs are namespaced as `<module>__<page>` or `__repo__<page>` for top-level synthesis pages.

If no pages need updating (e.g., the diff is purely cosmetic), return an empty `to_update` list with a summary explaining why.

Output ONLY the JSON object. No markdown, no commentary.
