import { NextResponse } from 'next/server';
import { cookieOptions, login } from '@/lib/auth';
import { SESSION_COOKIE } from '@/lib/session';

export const runtime = 'nodejs';
export const dynamic = 'force-dynamic';

export async function POST(request: Request) {
  let user = '';
  let password = '';
  try {
    const body = await request.json();
    user = String(body?.user ?? '');
    password = String(body?.password ?? '');
  } catch {
    return NextResponse.json({ error: 'Malformed request.' }, { status: 400 });
  }
  const result = await login(request, user, password);
  if (!result.ok) {
    return NextResponse.json({ error: result.error }, { status: result.status });
  }
  const response = NextResponse.json({ ok: true });
  response.cookies.set(SESSION_COOKIE, result.token, cookieOptions);
  return response;
}
