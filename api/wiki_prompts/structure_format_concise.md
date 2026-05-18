<!-- Prompt: STRUCTURE_FORMAT_CONCISE -->
<!-- Variables:  -->

Return your analysis as a single JSON object. The response MUST be ONLY
the JSON object — no narration, no prose, no Markdown code fences. The
first character of your response MUST be `{` and the last character
MUST be `}`. Quote every string with double quotes. Escape internal
double quotes with `\"`. No comments. No trailing commas.

Shape:

{
  "title": "<overall title for the context>",
  "description": "<brief description of the repository>",
  "pages": [
    {
      "id": "page-1",
      "title": "<page title>",
      "description": "<brief description>",
      "importance": "high",
      "file_paths": ["<path/to/relevant/file>"],
      "related_pages": ["page-2"]
    }
  ]
}

Rules:
- `importance` is one of `"high"`, `"medium"`, `"low"`.
- `file_paths` and `related_pages` are arrays of strings (may be empty).
- Page IDs are kebab-case strings like `"page-1"`, `"page-2"`, ...
