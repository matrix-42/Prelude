import { NextRequest } from 'next/server';
import { diagProxyGet } from '@/utils/diagProxy';

// GET /api/wiki/conflicts/summary — per-status counts (global or ?key=...).
// Static segment; takes precedence over the dynamic [key] route.
export async function GET(request: NextRequest) {
  return diagProxyGet('/api/wiki/conflicts/summary', request.nextUrl.search);
}
