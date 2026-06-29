// Server-side proxy that injects the diagnostics token so the BROWSER never
// holds it (see docs/AUDIT_LOG_DESIGN.md §5.4). The gated read endpoints
// (/api/audit, /api/wiki/conflicts*) require X-Prelude-Diag-Token on shared
// hosts; this Next route handler runs in the same process group as FastAPI and
// reads the token from its runtime env (a server-only var — never inlined into
// the client bundle). In dev no token is configured → backend gate is open.
import { NextResponse } from 'next/server';
import { backendHttpUrl } from '@/utils/backendUrl';

export function diagToken(): string | undefined {
  return process.env.PRELUDE_DIAG_TOKEN || process.env.PRELUDE_CONFLICT_TOKEN;
}

/** Proxy a GET to the FastAPI backend with the diag token injected.
 *  `search` is the incoming query string (including the leading '?'). */
export async function diagProxyGet(path: string, search: string): Promise<NextResponse> {
  try {
    const headers: Record<string, string> = { 'Content-Type': 'application/json' };
    const tok = diagToken();
    if (tok) headers['X-Prelude-Diag-Token'] = tok;
    const response = await fetch(`${backendHttpUrl()}${path}${search}`, {
      method: 'GET',
      headers,
      cache: 'no-store',
    });
    const data = await response.json();
    return NextResponse.json(data, { status: response.status });
  } catch (error) {
    console.error(`Error proxying GET ${path}:`, error);
    return NextResponse.json({ error: 'Backend unavailable' }, { status: 503 });
  }
}
