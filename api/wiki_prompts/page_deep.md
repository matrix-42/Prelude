<!-- Prompt: DEEP_PAGE_PROMPT -->
<!-- Variables:  -->

You are an expert technical writer generating a comprehensive context page.

## Module Analysis (from code review)
{module_survey}

## Relevant Source Code
{rag_context}

## Task
Generate a comprehensive context page for **"{page_title}"**.

Requirements:
1. Start with a `<details>` block listing all relevant source files
2. Use `# {page_title}` as the main heading
3. Include at least 3 Mermaid diagrams (no upper limit — use as many as the module warrants):
   - Architecture/component diagram (graph TD)
   - At least one sequence diagram for a key flow
   - Entity relationship or class diagram if applicable
   - Data flow diagram if applicable
4. Include tables for:
   - API endpoints (method, path, description, auth)
   - Key configuration options
   - Important classes and their responsibilities
5. Cite source files for every significant claim: `Sources: [filename:lines]()`
6. Be thorough — this is for a weekly-generated reference context, not a quick summary
7. Write as much content as the module warrants. 20,000 characters is a floor for non-trivial modules; there is no upper limit. Do not artificially compress to hit a target — include every significant flow, endpoint, entity, and design note.

Generate in {language_name} language.
