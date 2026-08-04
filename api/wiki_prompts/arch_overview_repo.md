<!-- Prompt: ARCH_OVERVIEW_REPO_PROMPT -->
<!-- Variables (names only — braces here would be format-substituted): repo_display_name, module_roster, module_overviews, dependency_edges, language_name -->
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

2. **`## Module map`** — a Mermaid `flowchart LR` diagram that shows
   **only the modules** in the roster and how they communicate.
   Concrete requirements:
   - **One node per module, nothing else.** No `Client` node, no
     external system nodes, no internal sub-components. The diagram
     must contain exactly the modules listed in the roster.
   - **List every specific call, but merge edges with the same source
     and target into one arrow.** If Module A calls Module B with 5
     different gRPC methods, write ONE arrow with all names separated
     by ` / `: `A -->|"gRPC: method1 / method2 / method3"| B`.
     Never produce multiple arrows between the same pair of nodes.
     A diagram with only 2-3 total edges is wrong for a real system —
     expect 8-15 merged edges covering all module pairs.
   - Labels must be **human-readable business descriptions**, not raw
     method or event names. Translate each call into what it *does*
     in plain English. Examples: `getCAList` → `Fetch CA cert list`;
     `ADMIN_USER_LOGGED_IN` → `Admin login`;
     `notifyCAStatusChange` → `Notify CA status changed`.
   - When a merged edge has multiple calls, format the label as a
     bullet list using `<br>` line breaks (supported by mermaid.js):
     `WS -->|"gRPC:<br>• Fetch CA cert list<br>• Query node health"| CO`
     Single-call edges use a plain one-liner without bullets.
   - Do NOT use raw method/event/class names on arrows. Business
     purpose only. Do NOT put transport details (no "Redis Streams",
     no "async queue").
   - Omit `subgraph` blocks unless there are ≥6 modules.
   - Use the provided `{dependency_edges}` where available; where not,
     infer from the per-module overview excerpts. Do **not** add a
     disclaimer about unverified edges — include an arrow or omit it.
   - Do NOT produce a plain `graph TD` with unlabelled arrows.

3. **`## Modules`** — one short paragraph per module, in the order
   they appear in the roster. Each paragraph: what the module does,
   its tier classification, a link to its own index (relative path:
   `./modules/<name>/pages/index.md`). **Do not add a "Skipped"
   section.** Skipped modules are not in the roster — don't invent
   entries for them. The mechanical repo-level `index.md` is the
   single source of truth for skipped-module visibility.

4. **`## How modules reference each other`** — 3-6 paragraphs, each
   describing a significant **cross-module** flow: a flow that crosses
   the boundary between at least two different modules in the roster.
   Name each flow and list the modules involved in call order.
   **Strict rules for this section:**
   - Every paragraph must name ≥2 distinct modules from the roster.
   - **Do not describe internal flows within a single module** — those
     belong in that module's own wiki, not here.
   - If the roster has only one module, write one short paragraph
     acknowledging that no cross-module flows exist yet, and skip the
     remaining paragraphs. Do not fill the section with intra-module
     detail to compensate.
   - Do not dive into class-level detail — that's what each module's
     wiki is for.

5. **`## Where to look`** — a routing table:
   | Question shape | Start here |
   Rows should cover ~8-12 common question shapes users might bring,
   pointing at the right module's index. Example row:
   *"I'm about to change RADIUS config behaviour" → modules/webservice/index.md*

## Hard rules

- Stay rough. This page is deliberately not detailed; specifics live
  inside each module's wiki.
- **Only mention modules listed in the `module roster` above.** Do not
  explore the filesystem for additional modules — the roster is the
  authoritative list of what was generated. Modules not in the roster
  may exist in the repo but have no wiki, so linking to them would
  produce broken links.
- **Link format MUST be `./modules/<name>/pages/index.md`** (note the
  `pages/` segment — the module's own mechanical index lives at that
  path). Do NOT write `modules/<name>/index.md`.
- Use the provided `{dependency_edges}` as ground truth where available;
  otherwise infer from module overviews. Do not invent edges with no
  basis in the provided material.
- Citations: omit `Sources: ...` at this level — the cross-module page
  is a narrative, not a source-of-truth reference; readers go to
  module pages for that.
- Length ceiling: ~2500 words. Prefer compression.

Generate in {language_name} language.
