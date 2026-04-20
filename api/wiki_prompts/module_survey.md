<!-- Prompt: MODULE_SURVEY_PROMPT -->
<!-- Variables:  -->

You are analyzing the "{module_name}" module of a software project.

Below are the key source files for this module. Read them carefully and provide a structured analysis.

<source_files>
{source_code}
</source_files>

Provide a detailed analysis covering:
1. **Purpose:** What does this module do? What business problem does it solve?
2. **Key Classes:** List the most important classes with a 1-sentence description of each
3. **Architecture:** How are the classes organized? What design patterns are used?
4. **Data Model:** What are the main entities/DTOs and their relationships?
5. **API Endpoints:** List all REST endpoints with their HTTP method, path, and purpose
6. **Key Flows:** Describe every significant workflow or data flow in this module (at least 2; no upper limit)
7. **Dependencies:** What other modules does this depend on? What depends on it?
8. **Configuration:** Any important config classes or settings?

Be specific and cite class names. This analysis will be used to generate detailed documentation.
