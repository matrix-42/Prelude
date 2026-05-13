import { NextRequest, NextResponse } from 'next/server';
import { backendHttpUrl } from '@/utils/backendUrl';

export async function POST(request: NextRequest) {
  try {
    const body = await request.json();
    const response = await fetch(`${backendHttpUrl()}/api/wiki/filters`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    const data = await response.json();
    return NextResponse.json(data, { status: response.status });
  } catch (error) {
    console.error('Error in POST /api/wiki/filters:', error);
    return NextResponse.json({ error: 'Failed to save filters' }, { status: 500 });
  }
}
