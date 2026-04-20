<!-- Prompt: DEEP_STRUCTURE_PROMPT -->
<!-- Variables:  -->

You are planning the context structure for a large software project: {owner}/{repo}.

Below is a detailed analysis of the codebase, showing every package, its size, key classes, and REST endpoints.

<codebase_analysis>
{analysis_report}
</codebase_analysis>

<readme>
{readme}
</readme>

Based on this analysis, create a context structure that:

1. **MUST cover every package with 10+ files** — each should have its own dedicated page or be grouped with closely related packages
2. **Focus on BUSINESS DOMAINS and FUNCTIONAL MODULES** — name pages after what the module DOES (e.g., "Policy Management", "Host Management"), NOT after architectural patterns
3. **DO NOT create generic pattern pages** like "Controller Layer", "DAO Patterns", "Data Model", "Service Layer", "REST API Reference", or "Repository Patterns". Cross-cutting packages (controller, entity, repo, common, utils, config, rest) should NOT get their own pages — their contents belong to the business domain pages they serve (e.g., PolicyController belongs in "Policy Management", not in a "Controller Layer" page)
4. **DO NOT create an Architecture Overview or API Reference page** — these are auto-generated separately
5. **Prioritize by module size** — larger packages (100+ files) deserve their own dedicated page; smaller related packages (10-30 files) can be grouped
6. Target **{page_count} pages** total
7. **CRITICAL: For each page, specify which packages it covers** using <packages> tags. Use exact package names from the analysis above. Include the relevant cross-cutting packages (e.g., the Policy Management page should list both `policyservice` and `controller` if PolicyController exists)

IMPORTANT: Generate content in {language_name} language.

Return your analysis in the following XML format:

<wiki_structure>
  <title>[Overall title for the context]</title>
  <description>[Brief description of the repository]</description>
  <sections>
    <section id="section-1">
      <title>[Section title]</title>
      <pages>
        <page_ref>page-1</page_ref>
      </pages>
    </section>
  </sections>
  <pages>
    <page id="page-1">
      <title>[Page title]</title>
      <description>[Brief description]</description>
      <importance>high|medium|low</importance>
      <packages>
        <package>policyservice</package>
        <package>auth</package>
      </packages>
      <related_pages>
        <related>page-2</related>
      </related_pages>
      <parent_section>section-1</parent_section>
    </page>
  </pages>
</wiki_structure>

NOTE: Do NOT emit `<relevant_files>` / `<file_path>` entries. File resolution happens downstream per `<packages>` — listing individual files here is redundant and bloats output.

IMPORTANT FORMATTING INSTRUCTIONS:
- Return ONLY the valid XML structure specified above
- DO NOT wrap the XML in markdown code blocks
- Start directly with <wiki_structure> and end with </wiki_structure>
