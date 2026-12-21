'use client';

import { useState } from 'react';
import { sgt, label } from '@/lib/format';
import { FAILURE_TYPES, type BotEvent } from '@/lib/types';
import { Badge, Card, Empty } from './ui';

const TYPES = ['', 'send_failed', 'bot_error', 'handover', 'ticket_raised', 'complaint_p1', 'complaint_p2', 'complaint_p3', 'complaint_p4', 'health_fail', 'startup'];

export function EventFeed({
  events,
  type,
  hours,
  onFilter,
}: {
  events: BotEvent[] | null;
  type: string;
  hours: string;
  onFilter: (type: string, hours: string) => void;
}) {
  const [failuresOnly, setFailuresOnly] = useState(false);
  const rows = (events ?? []).filter((e) => !failuresOnly || FAILURE_TYPES.has(e.type));
  return (
    <Card
      title="Event feed"
      right={
        <div className="flex flex-wrap items-center gap-2 text-xs">
          <select className="rounded border border-slate-300 px-2 py-1" value={type} onChange={(e) => onFilter(e.target.value, hours)}>
            {TYPES.map((t) => (
              <option key={t} value={t}>
                {t ? label(t) : 'all types'}
              </option>
            ))}
          </select>
          <select className="rounded border border-slate-300 px-2 py-1" value={hours} onChange={(e) => onFilter(type, e.target.value)}>
            <option value="6">6 h</option>
            <option value="24">24 h</option>
            <option value="72">3 days</option>
            <option value="168">7 days</option>
          </select>
          <label className="flex items-center gap-1">
            <input type="checkbox" checked={failuresOnly} onChange={(e) => setFailuresOnly(e.target.checked)} /> failures only
          </label>
        </div>
      }
    >
      {!events ? (
        <Empty>Loading…</Empty>
      ) : rows.length === 0 ? (
        <Empty>No events in this window. (If the table is new, apply scripts/sql/monitor_events_001_create.sql.)</Empty>
      ) : (
        <ul className="max-h-[32rem] divide-y divide-slate-100 overflow-auto text-sm">
          {rows.map((e) => {
            const failure = FAILURE_TYPES.has(e.type);
            return (
              <li key={e.id} className={`flex flex-wrap items-start gap-x-3 gap-y-1 py-2 ${failure ? 'bg-red-50/60' : ''}`}>
                <span className="w-24 shrink-0 text-xs text-slate-500">{sgt(e.at)}</span>
                <Badge tone={failure ? 'danger' : e.type === 'startup' ? 'brand' : e.type.startsWith('complaint') ? 'warn' : 'muted'}>{label(e.type)}</Badge>
                {e.level && <Badge tone={e.level === 'P1' ? 'danger' : 'warn'}>{e.level}</Badge>}
                <span className="flex-1 text-slate-700">{e.reason}</span>
                {e.conversation_id != null && <span className="text-xs text-slate-500">chat {e.conversation_id}</span>}
                {e.ticket_ref && <code className="rounded bg-slate-100 px-1.5 text-xs">{e.ticket_ref}</code>}
              </li>
            );
          })}
        </ul>
      )}
    </Card>
  );
}
