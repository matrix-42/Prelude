import { NextResponse } from 'next/server';
import { backendHttpUrl } from '@/utils/backendUrl';

interface AutoUpdateStatus {
  enabled: boolean;
  cron?: string;
  next_run_at?: string;
  last_run_at?: string;
  last_run_status?: string;
}

// This should match the expected structure from your Python backend
interface ApiProcessedProject {
  id: string;
  owner: string;
  repo: string;
  name: string;
  repo_type: string;
  submittedAt: number;
  language: string;
  branch?: string | null;  // Phase 4 E: branch identity round-trips here
  subfolder?: string | null;  // P5: subfolder scope ('' / null ⇒ whole repo)
  auto_update?: AutoUpdateStatus | null;
  // Kept in sync with the backend ProcessedProjectEntry model and the card's
  // ProcessedProject interface (test_processed_projects_qa.py pins the field
  // set). This route passes the payload through verbatim, so these are here to
  // DOCUMENT the contract, not to reshape it.
  title?: string | null;
  description?: string | null;
  git?: Record<string, unknown> | null;
  repo_url?: string | null;
  local_path?: string | null;
  token_state?: string | null;
  token_days_left?: number | null;
  page_count?: number | null;
  module_count?: number | null;
  faq_count?: number | null;
}
// Payload for deleting a project cache. Phase 4 E (no backward compat):
// `branch` is REQUIRED — the backend rejects DELETE /api/wiki_cache
// without it (400). Callers must obtain the branch from the listing.
// P5: `subfolder` is OPTIONAL — present ⇒ delete the scoped wiki; absent
// ⇒ whole-repo delete (byte-identical to the pre-feature request).
interface DeleteProjectCachePayload {
  owner: string;
  repo: string;
  repo_type: string;
  language: string;
  branch: string;
  subfolder?: string;
}

/** Type guard to validate DeleteProjectCachePayload at runtime */
function isDeleteProjectCachePayload(obj: unknown): obj is DeleteProjectCachePayload {
  return (
    obj != null &&
    typeof obj === 'object' &&
    'owner' in obj && typeof (obj as Record<string, unknown>).owner === 'string' && ((obj as Record<string, unknown>).owner as string).trim() !== '' &&
    'repo' in obj && typeof (obj as Record<string, unknown>).repo === 'string' && ((obj as Record<string, unknown>).repo as string).trim() !== '' &&
    'repo_type' in obj && typeof (obj as Record<string, unknown>).repo_type === 'string' && ((obj as Record<string, unknown>).repo_type as string).trim() !== '' &&
    'language' in obj && typeof (obj as Record<string, unknown>).language === 'string' && ((obj as Record<string, unknown>).language as string).trim() !== '' &&
    'branch' in obj && typeof (obj as Record<string, unknown>).branch === 'string' && ((obj as Record<string, unknown>).branch as string).trim() !== ''
  );
}

const PROJECTS_API_ENDPOINT = `${backendHttpUrl()}/api/processed_projects`;
const CACHE_API_ENDPOINT = `${backendHttpUrl()}/api/wiki_cache`;

export async function GET() {
  try {
    const response = await fetch(PROJECTS_API_ENDPOINT, {
      method: 'GET',
      headers: {
        'Content-Type': 'application/json',
        // Add any other headers your Python backend might require, e.g., API keys
      },
      cache: 'no-store', // Ensure fresh data is fetched every time
    });

    if (!response.ok) {
      // Try to parse error from backend, otherwise use status text
      let errorBody = { error: `Failed to fetch from Python backend: ${response.statusText}` };
      try {
        errorBody = await response.json();
      } catch {
        // If parsing JSON fails, errorBody will retain its default value
        // The error from backend is logged in the next line anyway
      }
      console.error(`Error from Python backend (${PROJECTS_API_ENDPOINT}): ${response.status} - ${JSON.stringify(errorBody)}`);
      return NextResponse.json(errorBody, { status: response.status });
    }

    const projects: ApiProcessedProject[] = await response.json();
    return NextResponse.json(projects);

  } catch (error: unknown) {
    console.error(`Network or other error when fetching from ${PROJECTS_API_ENDPOINT}:`, error);
    const message = error instanceof Error ? error.message : 'An unknown error occurred';
    return NextResponse.json(
      { error: `Failed to connect to the Python backend. ${message}` },
      { status: 503 } // Service Unavailable
    );
  }
}

export async function DELETE(request: Request) {
  try {
    const body: unknown = await request.json();
    if (!isDeleteProjectCachePayload(body)) {
      return NextResponse.json(
        { error: 'Invalid request body: owner, repo, repo_type, and language are required and must be non-empty strings.' },
        { status: 400 }
      );
    }
    const { owner, repo, repo_type, language, branch, subfolder } = body;
    // Phase 4 E: branch is required by the backend; forward it.
    const params = new URLSearchParams({ owner, repo, repo_type, language, branch });
    // P5: forward the subfolder scope when present so the backend deletes
    // the scoped wiki (and ITS schedule), not a sibling. Absent ⇒ not
    // appended → whole-repo delete (byte-identical to the prior request).
    if (typeof subfolder === 'string' && subfolder.trim() !== '') {
      params.set('subfolder', subfolder.trim());
    }
    const response = await fetch(`${CACHE_API_ENDPOINT}?${params}`, {
      method: 'DELETE',
      headers: { 'Content-Type': 'application/json' },
    });
    if (!response.ok) {
      let errorBody = { error: response.statusText };
      try {
        errorBody = await response.json();
      } catch {}
      console.error(`Error deleting project cache (${CACHE_API_ENDPOINT}): ${response.status} - ${JSON.stringify(errorBody)}`);
      return NextResponse.json(errorBody, { status: response.status });
    }
    return NextResponse.json({ message: 'Project deleted successfully' });
  } catch (error: unknown) {
    console.error('Error in DELETE /api/wiki/projects:', error);
    const message = error instanceof Error ? error.message : 'An unknown error occurred';
    return NextResponse.json({ error: `Failed to delete project: ${message}` }, { status: 500 });
  }
}