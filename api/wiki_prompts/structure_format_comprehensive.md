<!-- Prompt: STRUCTURE_FORMAT_COMPREHENSIVE -->
<!-- Variables:  -->

Create a structured context with the following main sections:
- Overview (general information about the project)
- System Architecture (how the system is designed)
- Core Features (key functionality)
- Data Management/Flow
- Frontend Components (UI elements, if applicable)
- Backend Systems (server-side components)
- Deployment/Infrastructure

Return your analysis as a single JSON object. The response MUST be ONLY
the JSON object — no narration, no prose, no Markdown code fences. The
first character of your response MUST be `{` and the last character
MUST be `}`. Quote every string with double quotes. Escape internal
double quotes with `\"`. No comments. No trailing commas.

Shape:

{
  "title": "<overall title for the context>",
  "description": "<brief description of the repository>",
  "sections": [
    {
      "id": "section-1",
      "title": "<section title>",
      "pages": ["page-1"],
      "subsections": ["section-2"]
    }
  ],
  "pages": [
    {
      "id": "page-1",
      "title": "<page title>",
      "description": "<brief description>",
      "importance": "high",
      "file_paths": ["<path/to/relevant/file>"],
      "related_pages": ["page-2"],
      "parent_section": "section-1",
      "packages": ["<package-name>"]
    }
  ]
}

Rules:
- `importance` is one of `"high"`, `"medium"`, `"low"`.
- `file_paths`, `related_pages`, `packages`, `subsections` are arrays of strings (may be empty).
- Each `page.parent_section` MUST reference a `section.id` listed above.
- Section IDs are kebab-case strings like `"section-1"`, page IDs like `"page-1"`.
- Output ONLY the JSON object — no surrounding text or fences.
