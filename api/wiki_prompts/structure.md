<!-- Prompt: WIKI_STRUCTURE_PROMPT -->
<!-- Variables:  -->

Analyze this repository {owner}/{repo} and create a context structure for it.

1. The file tree of the project:
<file_tree>
{file_tree}
</file_tree>

2. The README file of the project:
<readme>
{readme}
</readme>

I want to create a context for this repository. Determine the most logical structure for a context based on the repository's content.

IMPORTANT: The context content will be generated in {language_name} language.

When designing the context structure, include pages that would benefit from visual diagrams, such as:
- Architecture overviews
- Data flow descriptions
- Component relationships
- Process workflows
- State machines
- Class hierarchies

{structure_format}

IMPORTANT FORMATTING INSTRUCTIONS:
- Return ONLY the valid XML structure specified above
- DO NOT wrap the XML in markdown code blocks (no ``` or ```xml)
- DO NOT include any explanation text before or after the XML
- Ensure the XML is properly formatted and valid
- Start directly with <wiki_structure> and end with </wiki_structure>

IMPORTANT:
1. Create {page_count} pages that would make a {wiki_type} context for this repository
2. For each page, list the most relevant source files (as file paths from the repository root)
3. Think about what diagrams would be most useful and include those pages
4. Each page should have a clear, descriptive title
5. Assign importance levels (high/medium/low) based on the page's significance
