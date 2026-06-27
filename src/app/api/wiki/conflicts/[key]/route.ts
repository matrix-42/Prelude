import { NextRequest } from 'next/server';
import { diagProxyGet } from '@/utils/diagProxy';

// GET /api/wiki/conflicts/{key} — conflicts for one 5-part wiki key
// (per-repo Activity panel). Next 15 passes `params` as a Promise.
export async function GET(
  request: NextRequest,
  context: { params: Promise<{ key: string }> },
) {
  const { key } = await context.params;
  return diagProxyGet(
    `/api/wiki/conflicts/${encodeURIComponent(key)}`,
    request.nextUrl.search,
  );
}
