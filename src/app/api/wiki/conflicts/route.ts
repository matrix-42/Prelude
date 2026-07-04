import { NextRequest, NextResponse } from 'next/server';
import { diagProxyGet } from '@/utils/diagProxy';

// GET /api/wiki/conflicts — global conflict list (Activity → Conflicts tab).
// App Router matches only this exact segment; the keyed + summary reads have
// their own route files (see ../conflicts/[key] and ../conflicts/summary).
export async function GET(request: NextRequest) {
  return diagProxyGet('/api/wiki/conflicts', request.nextUrl.search);
}

// POST /api/wiki/conflicts — the skill's conflict-report intake. This route
// file exists for the token-injected GET above; once a route file owns the
// path, rewrites never see it — so POST must be forwarded explicitly or the
// skill gets a 405 and fail-open silently drops the report (found live in
// the single-ingress S1 matrix, 2026-07-03). No token: intake is open+caps.
export async function POST(request: NextRequest) {
  try {
    const body = await request.text();
    const headers: Record<string, string> = {
      'Content-Type': 'application/json',
    };
    for (const h of ['x-prelude-interaction-id', 'x-prelude-installation-id']) {
      const v = request.headers.get(h);
      if (v) headers[h] = v;
    }
    const { backendHttpUrl } = await import('@/utils/backendUrl');
    const resp = await fetch(`${backendHttpUrl()}/api/wiki/conflicts`, {
      method: 'POST', headers, body, cache: 'no-store',
    });
    const data = await resp.json();
    return NextResponse.json(data, { status: resp.status });
  } catch {
    return NextResponse.json({ error: 'Backend unavailable' }, { status: 503 });
  }
}
