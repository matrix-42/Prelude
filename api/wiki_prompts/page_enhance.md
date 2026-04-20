<!-- Prompt: PAGE_ENHANCEMENT_PROMPT -->
<!-- Variables:  -->

Review and enhance this context page. Add anything that's missing.

**Output discipline (critical).** Your response text IS the finished enhanced page. Emit it directly, in full. Do **NOT** call the Write / Edit / NotebookEdit tool to save the page — those tools are disabled for this call and asking "Permission needed to write to…" is a failure. Do **NOT** preface with narration ("Here is the enhanced page…"). Do **NOT** wrap the entire page in a ```markdown fence. Your response MUST begin with the first line of the final page (typically a `<details>` block or a `# Heading`) — nothing before it.

## Current Page Content
{current_content}

## Additional Source Code Context
{additional_context}

Enhancement checklist:
1. Are there at least 3 Mermaid diagrams? If not, add more.
2. Is there a complete API endpoint table? If endpoints exist but aren't tabulated, add the table.
3. Are all important classes mentioned with their responsibilities?
4. Are there sequence diagrams for every complex flow (at least 2; no upper limit)?
5. Are source citations present for every major claim?
6. Is there a configuration section if config classes exist?
7. Are cross-references to related modules included?

Return the COMPLETE enhanced page (not just the additions).
Generate in {language_name} language.
