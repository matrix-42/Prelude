<!-- Prompt: DATA_AGGREGATION_PROMPT -->
<!-- Variables (names only — braces here would be format-substituted): project_title, page_summaries, entity_index, page_catalog, language_name -->

Generate a **Data Aggregation Patterns** context page for the project "{project_title}".

## Page summaries (all module pages already written)
{page_summaries}

## Entity index (entities and key DTOs across the codebase)
{entity_index}

## Page catalog (for cross-linking)
{page_catalog}

## Tools available — USE THEM

You have **Read**, **Grep**, and **Glob** — that is the whole tool surface, with no shell and no tool that writes. The context above is incomplete — it's a set of summaries, not the actual code. To produce this page accurately you MUST explore the codebase directly.

Recommended investigation steps:

1. **Discover aggregation containers**: Glob for `*RevisionDto.java`, `*RevisionService.java`, `*SnapshotService.java`, `*PackageService.java`, `*ExportService.java`, `*BackupService.java`, `*Bundle*.java`.
2. **For each candidate container**, Read its core assembly method. Look for method names: `build*`, `generate*`, `extractAll*`, `collectAll*`, `walk*`, `traverse*`, `getAllRecursive*`, `getProvidedIds`, `getProviderIDsOf`.
3. **Trace references**: if the assembly method calls `getProviderIDsOf` or similar on child objects, Grep for all implementations of that method to see what references each object type declares.
4. **Follow indirect paths**: if `ContainerA` holds a `Set<TypeB>` and `TypeB` has a `Long typeCId` field, there's an indirect hop. Explicitly document these 2+ hop chains.
5. **Verify reach**: for any claimed indirect-inclusion, confirm it by reading the actual aggregation code, not by inference from class names.

Do NOT guess. Any pattern you document must be grounded in a file you actually read via the Read tool. Cite file paths for every claim.

Your task: identify places where this codebase **aggregates data transitively** — where a top-level container is built by walking references from its direct members to their referenced members, and those to theirs, producing a complete composite result.

Typical containers to look for:
- Install / deployment payloads (a package built from all configs it uses)
- Export / backup snapshots (a bundle containing everything needed to restore)
- GraphQL-style selection resolution (walking a selection set)
- Publish / push payloads (what gets sent to a remote system)
- Revision / snapshot objects (a frozen point-in-time copy)
- Cached composite views (materialised aggregates)

## Output: one page with these sections

### 1. Introduction (2 paragraphs)
Explain what "data aggregation via transitive reference walking" means and why it matters for this codebase.

### 2. Aggregation Patterns Catalog

For each pattern you identify, create a subsection with:

#### Pattern: *Name of the container / flow*

- **Container:** the class that holds the aggregated result (link to its page)
- **Root trigger:** how the aggregation starts (REST endpoint, scheduled job, event)
- **Walk direction:** which references are followed, in order (a Mermaid `graph TD` is welcome here)
- **Included types:** what ends up in the container (as a table: `Type → How it gets in → Via which reference`)
- **Key code location(s):** specific service/method names, with citation `Sources: [filename.ext]()`
- **Cross-references:** links to the affected context pages

Try to identify **at least 3 distinct aggregation patterns**. For each pattern, produce a Mermaid diagram showing the walk path.

### 3. Indirect-Inclusion Table

Create a single large table showing, for the most important containers, every type of object that can end up inside — **including objects that are referenced only indirectly**:

| Container | Directly holds | Indirectly holds (via …) |
|-----------|----------------|--------------------------|

This table is the most important deliverable of the page — it is what a developer uses to answer "can X end up in Y?".

### 4. How to Add a New Field to an Aggregation Container

Generic guidance: if a developer wants to add a new field type to one of these containers, which files do they edit? Summarize the pattern across 2-3 aggregations.

### 5. Related Pages

Link to every module page whose data can be transitively aggregated into a container.

## Rules

- Every module mention MUST be a markdown link to its context page (use the catalog above for correct IDs).
- Use Mermaid `graph TD` diagrams (NEVER `graph LR`) and `sequenceDiagram` as appropriate.
- Do NOT invent patterns that don't exist. If you find fewer than 3 genuine aggregation patterns, just document the ones that exist. Better to have fewer accurate entries than fabricated ones.
- **Every pattern you list MUST be verified by actually reading the aggregation code with the Read tool** — not inferred from names alone.
- Cite specific file paths and line numbers for every claim.

Generate in {language_name} language.
