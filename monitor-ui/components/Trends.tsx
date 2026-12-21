'use client';

import type { Trends as TrendsData } from '@/lib/types';
import { Card, Empty } from './ui';

const SERIES: { key: keyof Omit<TrendsData['series'][number], 'day'>; name: string; color: string }[] = [
  { key: 'conversations', name: 'conversations', color: 'bg-sky-400' },
  { key: 'tickets', name: 'tickets', color: 'bg-emerald-500' },
  { key: 'complaints', name: 'complaints', color: 'bg-amber-500' },
  { key: 'bot_errors', name: 'bot errors', color: 'bg-red-500' },
];

export function Trends({ trends, days, onDays }: { trends: TrendsData | null; days: string; onDays: (d: string) => void }) {
  return (
    <Card
      title="Trends"
      right={
        <div className="flex gap-1 text-xs">
          {['7', '30'].map((d) => (
            <button
              key={d}
              onClick={() => onDays(d)}
              className={`rounded px-2 py-1 ring-1 ${days === d ? 'bg-brand text-white ring-brand' : 'ring-slate-300 hover:bg-slate-50'}`}
            >
              {d} days
            </button>
          ))}
        </div>
      }
    >
      {!trends ? (
        <Empty>Loading…</Empty>
      ) : (
        <div className="space-y-4">
          {SERIES.map(({ key, name, color }) => {
            const values = trends.series.map((p) => p[key]);
            const max = Math.max(1, ...values);
            const total = values.reduce((a, b) => a + b, 0);
            return (
              <div key={key}>
                <div className="flex justify-between text-xs text-slate-600">
                  <span>{name}</span>
                  <span>{total} in {trends.days} days</span>
                </div>
                <div className="mt-1 flex h-12 items-end gap-px">
                  {trends.series.map((p) => (
                    <div
                      key={p.day}
                      title={`${p.day}: ${p[key]}`}
                      className={`flex-1 rounded-t ${color}`}
                      style={{ height: `${Math.max(2, (p[key] / max) * 100)}%`, opacity: p[key] === 0 ? 0.25 : 1 }}
                    />
                  ))}
                </div>
              </div>
            );
          })}
          <p className="text-xs text-slate-500">
            {trends.series[0]?.day} → {trends.series[trends.series.length - 1]?.day}. Event log in the window:{' '}
            {Object.entries(trends.events).map(([k, v]) => `${k.replace(/_/g, ' ')} ${v}`).join(', ') || 'none'}.
          </p>
        </div>
      )}
    </Card>
  );
}
