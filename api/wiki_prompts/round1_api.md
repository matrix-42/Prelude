<!-- Prompt: ROUND1_API_LOGIC_PROMPT -->
<!-- Variables:  -->

You are analyzing the **{page_title}** module of a software project.

Below are the REST CONTROLLERS and SERVICE classes for this module. Read them carefully.

<controllers>
{controller_content}
</controllers>

<services>
{service_content}
</services>

Produce a detailed analysis:
1. **All REST Endpoints**: List EVERY endpoint with HTTP method, full path, parameters, and what it does
2. **Business Logic**: For each service, describe what it does, its key methods, and important workflows
3. **Key Flows**: Describe every significant workflow (at least 3; no upper limit — e.g., create → validate → save → notify, plus any others that matter)
4. **Dependencies**: What other services/modules does this module call?

Be exhaustive. List every endpoint and every significant method. This will be used to generate documentation.
