/**
 * GET /api/monitor/<endpoint>?... -> GET <MONITOR_API_URL>/internal/monitor/<endpoint>
 *
 * The only place the API key is used. Requires the session cookie (401 without
 * it). Only the known endpoints are forwarded; the query string is passed through
 * as given. A failure to reach the API comes back as 502 with `unreachable: true`.
 */

import { NextResponse } from 'next/server';
import { isAllowedPath, monitorGet } from '@/lib/api';
import { currentUser } from '@/lib/auth';

export const runtime = 'nodejs';
export const dynamic = 'force-dynamic';

export async function GET(request: Request, { params }: { params: { path: string[] } }) {
  if (!(await currentUser())) {
    return NextResponse.json({ error: 'Not signed in.' }, { status: 401 });
  }
  const endpoint = (params.path ?? []).join('/');
  if (!isAllowedPath(endpoint)) {
    return NextResponse.json({ error: 'Unknown endpoint.' }, { status: 404 });
  }
  const query = new URL(request.url).searchParams;
  const result = await monitorGet(endpoint, query);
  if (!result.ok) {
    return NextResponse.json({ error: result.error, unreachable: result.unreachable }, { status: result.status });
  }
  return NextResponse.json(result.data);
}
