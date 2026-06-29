import { NextRequest } from 'next/server';
import { diagProxyGet } from '@/utils/diagProxy';

// GET /api/audit — token-injecting proxy to the FastAPI audit ledger.
// Single exact path → one route file suffices (query params carry the filters).
export async function GET(request: NextRequest) {
  return diagProxyGet('/api/audit', request.nextUrl.search);
}
