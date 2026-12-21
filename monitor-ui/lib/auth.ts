/**
 * Sign-in against the MONITOR_UI_USERS list, and the session it produces.
 *
 * Passwords are compared in constant time (timingSafeEqual on padded copies),
 * and may be stored hashed ("sha256:<hex>"). Wrong attempts are throttled per
 * address, in memory: a speed bump on a serverless instance, not a lockout.
 */

import { timingSafeEqual } from 'node:crypto';
import { cookies } from 'next/headers';
import { env, users } from './env';
import { SESSION_COOKIE, sha256Hex, sign, verify } from './session';

function safeEqual(a: string, b: string): boolean {
  const left = Buffer.from(a, 'utf8');
  const right = Buffer.from(b, 'utf8');
  const length = Math.max(left.length, right.length, 1);
  const padLeft = Buffer.alloc(length);
  const padRight = Buffer.alloc(length);
  left.copy(padLeft);
  right.copy(padRight);
  return timingSafeEqual(padLeft, padRight) && left.length === right.length;
}

const FAILURES = new Map<string, { count: number; until: number }>();
const MAX_FAILURES = 8;
const LOCKOUT_MS = 5 * 60 * 1000;

export type LoginResult = { ok: true; token: string } | { ok: false; status: number; error: string };

export async function login(request: Request, user: string, password: string): Promise<LoginResult> {
  if (!env.sessionSecret || users().size === 0) {
    return {
      ok: false,
      status: 503,
      error: 'MONITOR_UI_USERS or MONITOR_UI_SESSION_SECRET is not set on the server.',
    };
  }
  const client = request.headers.get('x-forwarded-for')?.split(',')[0]?.trim() || 'unknown';
  const now = Date.now();
  const record = FAILURES.get(client);
  if (record && record.count >= MAX_FAILURES && now < record.until) {
    return { ok: false, status: 429, error: 'Too many attempts. Try again in a few minutes.' };
  }
  const stored = users().get(user.trim().toLowerCase());
  let ok = false;
  if (stored) {
    ok = stored.startsWith('sha256:')
      ? safeEqual(await sha256Hex(password), stored.slice('sha256:'.length).toLowerCase())
      : safeEqual(password, stored);
  }
  if (!ok) {
    FAILURES.set(client, { count: record && now < record.until ? record.count + 1 : 1, until: now + LOCKOUT_MS });
    return { ok: false, status: 401, error: 'Wrong user or password.' };
  }
  FAILURES.delete(client);
  const token = await sign(
    { user: user.trim().toLowerCase(), exp: now + env.sessionHours * 3600 * 1000 },
    env.sessionSecret,
  );
  return { ok: true, token };
}

/** The signed-in user on a route handler, or null. */
export async function currentUser(): Promise<string | null> {
  const token = cookies().get(SESSION_COOKIE)?.value;
  const payload = await verify(token, env.sessionSecret);
  return payload?.user ?? null;
}

export const cookieOptions = {
  httpOnly: true,
  sameSite: 'lax' as const,
  secure: process.env.NODE_ENV === 'production',
  path: '/',
};
