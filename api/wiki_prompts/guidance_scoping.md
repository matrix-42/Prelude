<!-- Prompt: GUIDANCE_SCOPING_PROMPT -->
<!-- Variables: {guidance_text}, {module_names_json}, {repo_display_name} -->
<!-- Used for: one-off preprocessing of guidance.md before generation. -->
<!-- Output: JSON mapping module name → relevant guidance slice. -->

You are preparing repo-wide guidance for per-module wiki generation.
The user has written a single `guidance.md` for the repo
"{repo_display_name}". You must attribute each passage to the
module(s) it applies to, so each module's generation prompt receives
only the slice of guidance relevant to it.

## Modules in this repo

```json
{module_names_json}
```

## The guidance document

```markdown
{guidance_text}
```

## Your output

Return a SINGLE JSON object with exactly these keys:

- One key per module name listed above, whose value is the subset of
  the guidance that specifically applies to that module (as a string,
  verbatim from the input where possible; may be empty string if
  nothing applies).
- `"global"` — passages that apply to every module (product-wide
  context, naming conventions, tone, style, domain framing).
- `"unattributed"` — passages that are clearly guidance but don't
  clearly belong to any module (this is your escape hatch; use it
  rather than misattributing).

## Attribution rules

- Prefer explicit signals: `## <Module Name>`-style headings,
  sentences that name a module, passages sitting inside a clearly-
  labelled module section.
- A passage can go to multiple modules only if it names them
  explicitly. Otherwise pick the best single home or `global`.
- Preserve the user's text verbatim where you can; do not paraphrase,
  reorder, or re-heading the content. Omit repository-wide
  formatting boilerplate (like a top-level `# Guidance` title).
- Empty-string value is fine. Do not invent content to fill a key.

## Output format (STRICT)

Return ONLY the JSON object. No prose, no markdown fences, no preamble.
The JSON must parse as-is. Example shape:

```
{{
  "global": "This is a Spring Boot backend. Prefer naming feature areas...",
  "webservice": "Policy packages and campus config packages are the central aggregates...",
  "uiservice": "",
  "commons": "",
  "unattributed": ""
}}
```
