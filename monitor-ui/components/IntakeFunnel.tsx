'use client';

import { label } from '@/lib/format';
import type { Summary } from '@/lib/types';
import { Card, Empty } from './ui';

/** Started vs completed per service, as horizontal bars. */
export function IntakeFunnel({ summary }: { summary: Summary | null }) {
  if (!summary) return <Card title="Intake funnel"><Empty>Loading…</Empty></Card>;
  const services = Array.from(new Set([...Object.keys(summary.intakes_started), ...Object.keys(summary.intakes_completed)])).sort();
  const max = Math.max(1, ...services.map((s) => Math.max(summary.intakes_started[s] ?? 0, summary.intakes_completed[s] ?? 0)));
  return (
    <Card title="Intake funnel (started → completed)">
      {services.length === 0 ? (
        <Empty>No intakes in this window.</Empty>
      ) : (
        <ul className="space-y-2 text-sm">
          {services.map((s) => {
            const started = summary.intakes_started[s] ?? 0;
            const done = summary.intakes_completed[s] ?? 0;
            return (
              <li key={s}>
                <div className="flex justify-between text-xs text-slate-600">
                  <span>{label(s)}</span>
                  <span>
                    {started} started · {done} completed
                  </span>
                </div>
                <div className="mt-1 h-2 w-full rounded bg-slate-100">
                  <div className="h-2 rounded bg-sky-300" style={{ width: `${(started / max) * 100}%` }} />
                </div>
                <div className="mt-0.5 h-2 w-full rounded bg-slate-100">
                  <div className="h-2 rounded bg-emerald-500" style={{ width: `${(done / max) * 100}%` }} />
                </div>
              </li>
            );
          })}
        </ul>
      )}
      <p className="mt-3 text-xs text-slate-500">
        Details lists shown {summary.confirm_lists}, not confirmed {summary.confirm_dropoffs}. Handovers:{' '}
        {Object.entries(summary.handovers).map(([k, v]) => `${label(k)} ${v}`).join(', ') || 'none'}.
      </p>
    </Card>
  );
}
