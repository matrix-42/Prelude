<!-- Prompt: ROUND3_RELATIONS_PROMPT -->
<!-- Variables (names only — braces here would be format-substituted): page_title, callgraph_context, page_catalog -->

You are analyzing the cross-module relationships for the **{page_title}** module.

## Cross-Module Dependency Data (from static analysis)
{callgraph_context}

## Reference data — page catalog

<reference_page_catalog>
{page_catalog}
</reference_page_catalog>

The catalog above is REFERENCE DATA ONLY — use it to build inline
cross-links in your prose. NEVER reproduce this block, its tags, or any
exhaustive page/package listing as a section of your output.

Based on this dependency data, produce a structured analysis:

1. **Dependency Table**: For each module this one calls or is called by, describe:
   - Direction (calls / called by)
   - Target module and its context page title
   - Via which service/class
   - In what scenario (e.g., "during policy installation", "when validating host")

2. **Shared Entities**: List entities used across module boundaries and what each module does with them

3. **Events**: Describe any events published or consumed and their purpose

4. **End-to-End Business Flows**: Identify every business scenario that STARTS or PASSES THROUGH this module and spans multiple other modules (at least 2; no upper limit). For each:
   - Name the flow (e.g., "Admin publishes a policy to a campus")
   - List the modules involved in order
   - Briefly describe what each module does in the flow

Be specific — use class names, method names, and reference the context page titles for cross-linking.
