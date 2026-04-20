<!-- Prompt: API_REFERENCE_PROMPT -->
<!-- Variables:  -->

Generate an API Reference context page for the project.

Below is the complete list of REST endpoints found in the codebase:
{endpoint_list}

This API Reference page should:
1. Start with `# API Reference`
2. Group endpoints by module/controller
3. For each group, create a table with columns: Method, Path, Description, Auth Required
4. Include a summary of authentication mechanisms
5. Note any common request/response patterns
6. Include example request/response formats where the code makes them clear

Generate in {language_name} language.
