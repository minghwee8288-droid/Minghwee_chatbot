/**
 * Environment, read once. Every value is server-side only: nothing here begins
 * with NEXT_PUBLIC_, so the monitoring API key never reaches the browser.
 */

export const env = {
  apiUrl: (process.env.MONITOR_API_URL ?? '').replace(/\/+$/, ''),
  apiKey: process.env.MONITOR_API_KEY ?? '',
  usersRaw: process.env.MONITOR_UI_USERS ?? '',
  sessionSecret: process.env.MONITOR_UI_SESSION_SECRET ?? '',
  sessionHours: Number(process.env.MONITOR_UI_SESSION_HOURS ?? '12') || 12,
};

export function missingRequired(): string[] {
  const required: [string, string][] = [
    ['MONITOR_API_URL', env.apiUrl],
    ['MONITOR_API_KEY', env.apiKey],
    ['MONITOR_UI_USERS', env.usersRaw],
    ['MONITOR_UI_SESSION_SECRET', env.sessionSecret],
  ];
  return required.filter(([, value]) => !value).map(([name]) => name);
}

/** user -> password (plain, or "sha256:<hex>"). */
export function users(): Map<string, string> {
  const out = new Map<string, string>();
  for (const part of env.usersRaw.split(',')) {
    const trimmed = part.trim();
    if (!trimmed) continue;
    const idx = trimmed.indexOf(':');
    if (idx <= 0) continue;
    out.set(trimmed.slice(0, idx).trim().toLowerCase(), trimmed.slice(idx + 1).trim());
  }
  return out;
}
