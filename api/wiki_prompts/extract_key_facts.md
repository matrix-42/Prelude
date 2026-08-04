<!-- Prompt: EXTRACT_KEY_FACTS_PROMPT -->
<!-- Variables (names only — braces here would be format-substituted): page_title, page_content -->

Read this context page for **{page_title}** and extract the most important facts that OTHER modules need to know when interacting with this one.

<page_content>
{page_content}
</page_content>

Extract up to 10 items in these categories:

1. **WARNINGS** — constraints, gotchas, "must do" rules (e.g., "all queries MUST filter by adom_id")
2. **CONTRACTS** — API contracts, required parameters, expected input/output formats
3. **SHARED STATE** — shared entities, global caches, event bus patterns that affect callers
4. **SIDE EFFECTS** — actions that trigger changes in other modules (e.g., "deleting a policy triggers UsageUpdateEvent")

Format each as a single concise line:
- ⚠️ [CATEGORY] brief fact (source: ClassName or endpoint)

Return ONLY the bullet list, no other text. Max 10 items.
