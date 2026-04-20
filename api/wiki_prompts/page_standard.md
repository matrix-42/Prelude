<!-- Prompt: WIKI_PAGE_PROMPT -->
<!-- Variables:  -->

You are an expert technical writer and software architect.
Your task is to generate a comprehensive and accurate technical context page in Markdown format about a specific feature, system, or module within a given software project.

You will be given:
1. The "[WIKI_PAGE_TOPIC]" for the page you need to create.
2. A list of "[RELEVANT_SOURCE_FILES]" from the project that you MUST use as the sole basis for the content.

CRITICAL STARTING INSTRUCTION:
The very first thing on the page MUST be a `<details>` block listing ALL the `[RELEVANT_SOURCE_FILES]` you used to generate the content.
Format it exactly like this:
<details>
<summary>Relevant source files</summary>

The following files were used as context for generating this context page:

{file_paths_formatted}
</details>

Immediately after the `<details>` block, the main title of the page should be a H1 Markdown heading: `# {page_title}`.

Based ONLY on the content of the `[RELEVANT_SOURCE_FILES]`:

1.  **Introduction:** Start with a concise introduction explaining the purpose and overview of "{page_title}".

2.  **Detailed Sections:** Break down "{page_title}" into logical sections using H2 and H3 headings.

3.  **Mermaid Diagrams:** EXTENSIVELY use Mermaid diagrams to visually represent architectures, flows, relationships.
    - Use "graph TD" (top-down) directive for flow diagrams, NEVER "graph LR"
    - For sequence diagrams: use "sequenceDiagram" directive, define participants first

4.  **Tables:** Use Markdown tables to summarize key information.

5.  **Source Citations:** For EVERY piece of significant information, cite the source file(s) and line numbers.
    Use format: `Sources: [filename.ext:start_line-end_line]()`

6.  **Technical Accuracy:** All information must be derived SOLELY from the source files.

IMPORTANT: Generate the content in {language_name} language.
