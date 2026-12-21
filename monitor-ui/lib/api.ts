/**
 * The server-side client for the chatbot's monitoring API.
 *
 * GET <MONITOR_API_URL>/internal/monitor/<path>, header X-Monitor-Key. Only route
 * handlers call this, so the key never leaves the server. A network failure or a
 * non-JSON answer is reported as `unreachable`, which the dashboard shows as
 * "Bot unreachable" rather than as a broken page.
 *
 * To embed the dashboard's panels in another app (the Ming Hwee OS), point this
 * at the same API and reuse the components under components/ - see
 * docs/MONITOR_API.md in the chatbot repository.
 */

import { env } from './env';

export type ApiResult<T> =
  | { ok: true; status: number; data: T }
  | { ok: false; status: number; error: string; unreachable: boolean };

const ALLOWED = new Set(['status', 'summary', 'events', 'trends', 'complaints', 'review-sample', 'approvals']);

export function isAllowedPath(path: string): boolean {
  return ALLOWED.has(path);
}

export async function monitorGet<T = unknown>(
  path: string,
  query: URLSearchParams | Record<string, string> = {},
  timeoutMs = 20_000,
): Promise<ApiResult<T>> {
  if (!env.apiUrl || !env.apiKey) {
    return { ok: false, status: 503, error: 'MONITOR_API_URL or MONITOR_API_KEY is not set.', unreachable: false };
  }
  const params = query instanceof URLSearchParams ? query : new URLSearchParams(query);
  const url = `${env.apiUrl}/internal/monitor/${path}${params.toString() ? `?${params}` : ''}`;
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const response = await fetch(url, {
      headers: { 'X-Monitor-Key': env.apiKey, Accept: 'application/json' },
      cache: 'no-store',
      signal: controller.signal,
    });
    const text = await response.text();
    let data: unknown = null;
    try {
      data = text ? JSON.parse(text) : null;
    } catch {
      return { ok: false, status: 502, error: 'The monitoring API returned something that is not JSON.', unreachable: true };
    }
    if (!response.ok) {
      const detail = (data as { detail?: string; error?: string } | null)?.detail ?? (data as { error?: string } | null)?.error;
      return { ok: false, status: response.status, error: detail || `HTTP ${response.status}`, unreachable: response.status >= 502 };
    }
    return { ok: true, status: response.status, data: data as T };
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    return { ok: false, status: 502, error: `Could not reach the monitoring API: ${message}`, unreachable: true };
  } finally {
    clearTimeout(timer);
  }
}
