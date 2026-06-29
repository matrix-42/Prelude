import { NextRequest } from 'next/server';
import { diagProxyGet } from '@/utils/diagProxy';

// GET /api/wiki/conflicts — global conflict list (Activity → Conflicts tab).
// App Router matches only this exact segment; the keyed + summary reads have
// their own route files (see ../conflicts/[key] and ../conflicts/summary).
export async function GET(request: NextRequest) {
  return diagProxyGet('/api/wiki/conflicts', request.nextUrl.search);
}
