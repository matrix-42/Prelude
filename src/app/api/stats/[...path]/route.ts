import { NextRequest } from 'next/server';
import { diagProxyGet } from '@/utils/diagProxy';

// GET /api/stats/** — token-injecting proxy to the FastAPI stats read layer
// (all /api/stats/* backend endpoints are diag-gated; the browser never holds
// the token — same pattern as /api/audit).
export async function GET(
  request: NextRequest,
  { params }: { params: Promise<{ path: string[] }> },
) {
  const { path } = await params;
  return diagProxyGet(`/api/stats/${path.join('/')}`, request.nextUrl.search);
}
