'use client';

import { useState } from 'react';
import { sgt, label } from '@/lib/format';
import type { ReviewSample } from '@/lib/types';
import { Badge, Card, Empty } from './ui';

/** The weekly sample: ~15 masked chats with a checklist each. Nothing is saved here;
 *  the reviewer keeps notes wherever the team keeps them. */
export function WeeklyReview({ sample, loading, onRefresh }: { sample: ReviewSample | null; loading: boolean; onRefresh: () => void }) {
  const [open, setOpen] = useState<number | null>(null);
  return (
    <Card
      title="Weekly chat review sample"
      right={
        <button onClick={onRefresh} className="rounded px-2 py-1 text-xs ring-1 ring-slate-300 hover:bg-slate-50">
          new sample
        </button>
      }
    >
      {loading && !sample ? (
        <Empty>Loading…</Empty>
      ) : !sample ? (
        <Empty>Not available.</Empty>
      ) : (
        <>
          <p className="mb-3 text-sm text-slate-600">
            {sample.chats.length} of {sample.total_chats} chats the bot took part in between {sample.start.slice(0, 10)} and {sample.end.slice(0, 10)} (
            {Object.entries(sample.buckets).map(([k, v]) => `${k} ${v}`).join(', ')}). Numbers, emails and names are masked.
          </p>
          <ol className="space-y-2">
            {sample.chats.map((chat, i) => (
              <li key={chat.conversation_id} className="rounded-xl ring-1 ring-slate-200">
                <button className="flex w-full items-center gap-3 px-4 py-2 text-left text-sm hover:bg-slate-50" onClick={() => setOpen(open === i ? null : i)}>
                  <span className="w-6 text-slate-400">{i + 1}.</span>
                  <Badge tone={chat.kind === 'complaint' ? 'danger' : chat.kind === 'handover' ? 'warn' : chat.kind === 'completed' ? 'ok' : 'muted'}>{chat.kind}</Badge>
                  <span className="text-slate-600">chat {chat.conversation_id}</span>
                  <span className="text-slate-500">{chat.service_type ? label(chat.service_type) : '-'}</span>
                  <span className="ml-auto text-xs text-slate-500">
                    {chat.tickets.map((t) => t.ticket_ref).join(', ') || 'no ticket'} · {chat.messages.length} msgs
                  </span>
                </button>
                {open === i && (
                  <div className="border-t border-slate-100 px-4 py-3">
                    <ul className="max-h-96 space-y-1 overflow-auto text-sm">
                      {chat.messages.map((m, j) => (
                        <li key={j} className={m.who === 'CLIENT' ? 'text-slate-800' : m.who === 'CLAIRE' ? 'text-brand' : 'text-slate-500'}>
                          <span className="mr-2 text-xs text-slate-400">{sgt(m.at)}</span>
                          <strong className="mr-1">{m.who}:</strong>
                          {m.text}
                        </li>
                      ))}
                    </ul>
                    <ul className="mt-3 space-y-1 text-sm">
                      {sample.checklist.map((item) => (
                        <li key={item} className="flex items-center gap-2">
                          <input type="checkbox" /> {item}
                        </li>
                      ))}
                    </ul>
                  </div>
                )}
              </li>
            ))}
          </ol>
        </>
      )}
    </Card>
  );
}
