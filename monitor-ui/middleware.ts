/**
 * Every page but /login needs a valid session cookie. The API routes check it
 * themselves (they answer 401 rather than redirecting). Edge runtime: Web Crypto.
 */

import { NextResponse, type NextRequest } from 'next/server';
import { SESSION_COOKIE, verify } from '@/lib/session';

export async function middleware(request: NextRequest) {
  const { pathname } = request.nextUrl;
  if (pathname.startsWith('/login') || pathname.startsWith('/api/') || pathname.startsWith('/brand/')) {
    return NextResponse.next();
  }
  const token = request.cookies.get(SESSION_COOKIE)?.value;
  const payload = await verify(token, process.env.MONITOR_UI_SESSION_SECRET ?? '');
  if (!payload) {
    const url = request.nextUrl.clone();
    url.pathname = '/login';
    url.search = '';
    return NextResponse.redirect(url);
  }
  return NextResponse.next();
}

export const config = {
  matcher: ['/((?!_next/static|_next/image|favicon.ico).*)'],
};
