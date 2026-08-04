<!-- Prompt: ARCH_OVERVIEW_CONDENSED_PROMPT -->
<!-- Variables (names only — braces here would be format-substituted): project_title, page_summaries, callgraph_summary, page_catalog, language_name, module_file_count -->
<!-- Used for: medium-tier modules (30-299 source files). Produces a single -->
<!-- ~1500-word architecture page that covers everything at a high level. -->

Generate a **single-page Architecture Overview** for the medium-sized module
"{project_title}" ({module_file_count} source files). This is the ONLY LLM
page this module will have besides the content pages — it must stand alone
as the module's architectural reference.

## Page Summaries (other pages in this module)
{page_summaries}

## Intra-Module Dependencies
{callgraph_summary}

## Page Catalog (for cross-linking)
{page_catalog}

## Shape requirements

Produce ONE markdown page, ~1500 words, with these sections in order:

1. **`# Architecture Overview`** — one opening sentence stating the
   module's role in plain language.

2. **`## Packages`** — a compact table of the top-level packages:
   | Package | Purpose | Files | Key classes (≤3) |
   Prefer naming *what the package does* over literal file paths.

3. **`## Key types`** — bulleted list of the 5-10 most central
   classes/types in the module. Each bullet: name in backticks, 1
   sentence, optional `Sources: [file.ext:line]()` citation.

4. **`## Data model`** — brief description of how this module stores
   its domain data: entities, repositories, key columns. Skip the
   section entirely if the module has no persistence layer.

5. **`## Business flows`** — 3-5 key call paths or scenarios, each in
   one paragraph. Examples from other Prelude wikis: "package install
   flow", "record-lookup with ACL", "config reload sequence".

6. **`## Inbound & outbound`** — one short paragraph each:
   - *Inbound:* which external services / HTTP endpoints call into this module
   - *Outbound:* which other repo modules or external systems this module calls
   Keep this terse; the cross-module landing page handles the full story.

7. **`## Where to look`** — a closing bulleted list linking to every
   content page in this module by title, one line of description each.
   This is the navigation table for readers who need more depth.

## Hard rules

- Stay under 2000 words total. Prefer compression over completeness; this
  is a medium-tier module by design.
- Every class, method, and line-range citation MUST be verifiable in
  source. If you are not certain, grep before you write.
- Use the provided `{page_catalog}` for cross-links. Every link to
  another page in this module must be `[Title](./page-id.md)`.
- Citations inline in prose: `Sources: [file.ext:line]()` — matches the
  format used everywhere else in Prelude wikis.
- Do NOT invent page-level synth categories (API Reference, Business
  Flows, etc.) that do not exist in this module's catalog — medium
  modules don't have those as separate pages.

Generate in {language_name} language.
