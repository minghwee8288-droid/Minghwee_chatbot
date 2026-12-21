'use client';

/**
 * Polls one monitoring endpoint through /api/monitor every `intervalMs`
 * (60 s by default). `unreachable` is true when the chatbot itself could not be
 * reached, which the page shows as "Bot unreachable".
 */

import { useCallback, useEffect, useRef, useState } from 'react';

export type Poll<T> = {
  data: T | null;
  error: string | null;
  unreachable: boolean;
  loading: boolean;
  updatedAt: Date | null;
  refresh: () => void;
};

export function useMonitor<T>(endpoint: string, query: Record<string, string> = {}, intervalMs = 60_000, enabled = true): Poll<T> {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [unreachable, setUnreachable] = useState(false);
  const [loading, setLoading] = useState(true);
  const [updatedAt, setUpdatedAt] = useState<Date | null>(null);
  const [tick, setTick] = useState(0);
  const queryKey = JSON.stringify(query);
  const alive = useRef(true);

  const refresh = useCallback(() => setTick((t) => t + 1), []);

  useEffect(() => {
    alive.current = true;
    if (!enabled) return;
    let cancelled = false;
    async function load() {
      try {
        const params = new URLSearchParams(JSON.parse(queryKey) as Record<string, string>);
        const response = await fetch(`/api/monitor/${endpoint}${params.toString() ? `?${params}` : ''}`, { cache: 'no-store' });
        const body = await response.json().catch(() => ({}));
        if (cancelled) return;
        if (response.status === 401) {
          window.location.href = '/login';
          return;
        }
        if (!response.ok) {
          setError(body.error ?? `HTTP ${response.status}`);
          setUnreachable(Boolean(body.unreachable));
        } else {
          setData(body as T);
          setError(null);
          setUnreachable(false);
          setUpdatedAt(new Date());
        }
      } catch (e) {
        if (!cancelled) {
          setError(e instanceof Error ? e.message : String(e));
          setUnreachable(true);
        }
      } finally {
        if (!cancelled) setLoading(false);
      }
    }
    void load();
    const timer = setInterval(load, intervalMs);
    return () => {
      cancelled = true;
      clearInterval(timer);
    };
  }, [endpoint, queryKey, intervalMs, enabled, tick]);

  return { data, error, unreachable, loading, updatedAt, refresh };
}
