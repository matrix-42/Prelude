<!-- Prompt: BUSINESS_FLOWS_PROMPT -->
<!-- Variables (names only — braces here would be format-substituted): project_title, page_summaries, callgraph_summary, page_catalog, language_name -->

Generate a Business Flows context page for the project "{project_title}".

## Page Summaries
{page_summaries}

## Cross-Module Dependency Data
{callgraph_summary}

## Page Catalog (for cross-linking)
{page_catalog}

This page documents **every major cross-module business scenario** (at least 10; no upper limit — if the system has 25 distinct scenarios, document all 25).

For EACH scenario:

1. **Name** — a clear, action-oriented title (e.g., "Admin creates and deploys a policy package")
2. **Modules involved** — list each module with a link: `[Module](./page-id.md)`
3. **Mermaid sequence diagram** — show the flow across modules:
   ```mermaid
   sequenceDiagram
       participant Admin
       participant AuthService
       participant PolicyService
       ...
   ```
4. **Step-by-step description** — numbered steps, 1-2 sentences each, referencing the responsible module

Suggested scenarios (pick the 10 most important):
- User/device connects and gets authenticated
- Admin creates a policy and assigns it to a campus
- Policy package is installed/pushed to campus infrastructure
- Endpoint compliance check runs on a host
- Nightly backup runs
- Admin restores from a backup revision
- New firmware is deployed to campus devices
- LDAP/RADIUS authentication flow
- Certificate provisioning
- Event triggers an alarm

Every module mention MUST be a link. Use the page catalog for correct page IDs.

Generate in {language_name} language.
