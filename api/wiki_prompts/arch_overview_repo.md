<!-- Prompt: ARCH_OVERVIEW_REPO_PROMPT -->
<!-- Variables: {repo_display_name}, {module_roster}, {module_overviews}, {dependency_edges}, {language_name} -->
<!-- Used for: repo top-level architecture-overview.md. ONE page that -->
<!-- describes how modules relate to each other, not too detailed. -->

Generate a **cross-module architecture overview** for the repository
"{repo_display_name}". This is the single top-of-repo narrative page —
the atlas that introduces every module and how they reference each
other. It sits alongside a mechanical `index.md` which provides pure
navigation; this page provides the *story*.

## Module roster (from discovery)
{module_roster}

## Per-module overview excerpts (first ~1 KB of each module's arch page)
{module_overviews}

## Inter-module dependency edges (from build descriptors)
{dependency_edges}

## Shape requirements

Produce ONE markdown page, ~1500-2500 words, with these sections:

1. **`# {repo_display_name} — Architecture Overview`** — a one-paragraph
   opening that states the repo's purpose and the division of
   responsibility between modules.

2. **`## Module map`** — a Mermaid `graph TD` diagram showing every
   non-skip module as a node, with arrows for the dependency edges
   provided. Skipped modules should not appear.

3. **`## Modules`** — one short paragraph per module, in the order
   they appear in the roster. Each paragraph: what the module does,
   its tier classification, a link to its own index (relative path:
   `modules/<name>/index.md`). Modules in the `skip` tier get a
   one-liner at the end of the section: *"Skipped (too small for
   generation): ..."* — don't spend a paragraph each.

4. **`## How modules reference each other`** — 3-6 paragraphs, each
   describing a significant cross-module flow or coupling at a high
   level. Examples: "control plane to data plane", "request flow
   from UI to storage", "async notification pipeline". Name each flow
   and list the modules involved in call order. **Do not dive into
   class-level detail** — that's what each module's wiki is for.

5. **`## Where to look`** — a routing table:
   | Question shape | Start here |
   Rows should cover ~8-12 common question shapes users might bring,
   pointing at the right module's index. Example row:
   *"I'm about to change RADIUS config behaviour" → modules/webservice/index.md*

## Hard rules

- Stay rough. This page is deliberately not detailed; specifics live
  inside each module's wiki.
- Every module mention MUST link to `modules/<module>/index.md`.
- Use the provided `{dependency_edges}` as ground truth — do not
  invent edges. If a dependency isn't listed, don't assert it.
- Skipped modules appear once (the one-liner in the Modules section)
  and never again.
- Citations: omit `Sources: ...` at this level — the cross-module page
  is a narrative, not a source-of-truth reference; readers go to
  module pages for that.
- Length ceiling: ~2500 words. Prefer compression.

Generate in {language_name} language.
