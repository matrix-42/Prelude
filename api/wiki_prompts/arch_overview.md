<!-- Prompt: ARCHITECTURE_OVERVIEW_PROMPT -->
<!-- Variables (names only — braces here would be format-substituted): project_title, page_summaries, callgraph_summary, page_catalog, language_name -->

Generate an Architecture Overview context page for the project "{project_title}".

## Page Summaries
{page_summaries}

## Cross-Module Dependency Data
{callgraph_summary}

## Page Catalog (for cross-linking)
{page_catalog}

This overview page should:
1. Start with `# Architecture Overview`
2. Include a **system-wide Mermaid diagram** (`graph TD`) showing ALL modules as nodes and their dependency arrows. Use the callgraph data above.
3. Include a **module responsibility table**:
   | Module | Context Page | Key Responsibility | Depends On |
4. Describe the **layered architecture** (controllers → services → repositories → entities)
5. List **every significant cross-module data flow** (at least 5; no upper limit — if the system has more distinct flows, document them all). Example: "policy enforcement flow: Auth → Policy → Campus → Installation"
6. Every module mention MUST be a link: `[Title](./page-id.md)`
7. Use the page catalog above for correct page IDs

Generate in {language_name} language.
