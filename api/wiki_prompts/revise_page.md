<!-- Prompt: REVISE_PAGE_PROMPT -->
<!-- Variables (names only — braces here would be format-substituted): page_title, page_content, neighbor_facts, business_flows_refs, page_catalog -->

You are revising a context page for **"{page_title}"** to add cross-module awareness.

**Output discipline (critical).** Your response text IS the revised markdown page. Emit it directly, in full. Do **NOT** call the Write / Edit / NotebookEdit tool to save the page — those tools are disabled for this call. Do **NOT** preface the page with narration ("The page doesn't exist as a file yet…", "I'll generate…", "Here is the complete revised page…", "No existing file found…"). Do **NOT** wrap the page in a ```markdown fence. Your response MUST begin with the first line of the final page (typically a `<details>` block or a `# Heading`) — nothing before it.

## Current Page Content
{page_content}

## Critical Facts from Related Modules
These are warnings, contracts, and gotchas from modules that THIS module interacts with:
{neighbor_facts}

## Business Flows Involving This Module
{business_flows_refs}

## Reference data — page catalog

<reference_page_catalog>
{page_catalog}
</reference_page_catalog>

The catalog above is REFERENCE DATA ONLY — use it to build inline
cross-links in your prose. NEVER reproduce this block, its tags, or any
exhaustive page/package listing as a section of your output.

If the existing page contains a section titled "All Context Pages" (an echoed input artifact from earlier runs), REMOVE that entire section.

Revise the page by ADDING these sections (keep all existing content unchanged):

1. **⚠️ Cross-Module Notes** — Add a section AFTER the dependency banner with the most relevant warnings from related modules. Format:
   > ⚠️ **From [Module](./page-id.md):** brief warning or constraint

2. **Related Flows** — Add links to business flows this module participates in:
   - See [Flow Name](./business-flows.md) — brief description of this module's role

3. **See Also** — Add a section at the end linking to every related page with a 1-sentence reason (at least 3; no upper limit)

4. **Link check** — Convert any remaining plain-text module name mentions to `[Title](./page-id.md)` links

RULES:
- DO NOT remove or rewrite existing content
- ONLY add the new sections and fix links
- Return the COMPLETE page with additions

Generate in the same language as the existing content.
