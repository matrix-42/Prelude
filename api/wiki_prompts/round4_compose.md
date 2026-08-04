<!-- Prompt: ROUND4_COMPOSE_PROMPT -->
<!-- Variables (names only — braces here would be format-substituted): page_title, api_analysis, data_model_analysis, relations_analysis, rag_context, source_files_list, language_name, page_catalog -->

You are writing a comprehensive context page for **"{page_title}"**.

**Output discipline (critical).** Your response text IS the finished markdown page. Emit it directly, in full, as your answer. Do **NOT** call the Write / Edit / NotebookEdit tool to save the page — those tools are disabled for this call and asking "Permission needed to write to…" is a failure. Do **NOT** preface the page with narration ("Here is the page…", "I'll generate…", "The content is ready…"). Do **NOT** wrap the entire page in a ```markdown fence. Your response MUST begin with the literal `<details>` source-files block described in step 1 below, followed immediately by the `# {page_title}` heading — nothing before it.

You have three detailed analyses:

## API & Business Logic Analysis
{api_analysis}

## Data Model Analysis
{data_model_analysis}

## Cross-Module Relations Analysis
{relations_analysis}

## Additional Cross-Module Context (from RAG)
{rag_context}

## Reference data — page catalog

<reference_page_catalog>
{page_catalog}
</reference_page_catalog>

The catalog above is REFERENCE DATA ONLY — use it to build inline
cross-links in your prose. NEVER reproduce this block, its tags, or any
exhaustive page/package listing as a section of your output.

Now generate the final context page. Structure it as follows:

1. **Header block** — Start with a `<details>` block listing source files:
{source_files_list}

2. **Title** — `# {page_title}`

3. **Dependency banner** — Right after the title, add a blockquote listing key relationships:
   > **Depends on:** [Module A](./page-id.md) · [Module B](./page-id.md)
   > **Used by:** [Module C](./page-id.md) · [Module D](./page-id.md)
   > **Shared entities:** `EntityName` (with [Module](./page-id.md))

4. **Summary** — 2-3 sentences: what this module does and why it matters. No fluff.

5. **Business Flows** — Name every significant end-to-end scenario this module participates in (typically 3+; no upper limit — if the module genuinely has 8 distinct flows, document all 8):
   - Each flow lists the modules involved (linked to their context pages)
   - Include a Mermaid sequence diagram for the most important flow

6. **Architecture** — Component diagram (Mermaid `graph TD`) showing this module's internal structure AND its connections to other modules

7. **Cross-Module Dependencies** — Table:
   | Direction | Module | Via | When |
   |-----------|--------|-----|------|
   Use actual page links: `[Title](./page-id.md)`

8. **Key API Endpoints** — Table of every significant endpoint this module exposes.
   Include every endpoint a developer or integration might call. If there are 50+ endpoints, include them all — tables can be long.

9. **Core Data Model** — Mermaid ER diagram of the key entities.
   List every entity with a brief description; no upper limit.

10. **Reverse References — Who Uses This Module's Data** — Populate from the
    "External / Reverse References" section of the Data Model Analysis above.
    Produce a table of external code that references this module's entities/DTOs:

    | Entity / DTO | Referenced by | Via field or annotation | In module |
    |--------------|---------------|-------------------------|-----------|
    | ...          | ClassName     | `fooId` / `@ManyToOne`  | [Module Title](./page-id.md) |

    If any of this module's objects are INDIRECTLY aggregated (via a chain of
    references) into a larger container (install DTO, snapshot, export bundle,
    etc.), describe the aggregation chain in a short paragraph right after the
    table, and link to `[Data Aggregation Patterns](./data-aggregation-patterns.md)`.

    If no meaningful reverse references exist (e.g. this is a leaf module that
    nothing else references), say so in one sentence and skip the table.

11. **Implementation Notes** — Every design decision, invariant, or gotcha worth knowing (typically 3+; no upper limit).

IMPORTANT RULES:
- Every mention of another module MUST be a markdown link: `[Module Title](./page-id.md)`
- Use the page catalog above to find the correct page-id for each module
- Mermaid diagrams: use `graph TD` (NEVER `graph LR`), `sequenceDiagram`, `erDiagram`
- Minimum 4 diagrams per page; no upper limit
- Cite sources: `Sources: [filename.ext:line_range]()`
- Write as much as the module warrants. 15,000 chars is a floor for non-trivial modules; no upper limit. Do not artificially compress content to hit a target — include every significant flow, endpoint, entity, and design note.

Generate in {language_name} language.
