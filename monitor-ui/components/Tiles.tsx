'use client';

import { sum } from '@/lib/format';
import type { Summary } from '@/lib/types';
import { Tile } from './ui';

export function Tiles({ summary }: { summary: Summary | null }) {
  const s = summary;
  const complaints = s ? sum(s.complaints) : 0;
  const p1 = s?.complaints?.P1 ?? 0;
  return (
    <div className="grid grid-cols-2 gap-3 md:grid-cols-4 xl:grid-cols-8">
      <Tile label="Conversations" value={s?.conversations ?? '…'} tone="brand" hint="chats with a client message" />
      <Tile label="Bot replies" value={s?.bot_replies ?? '…'} tone="brand" />
      <Tile label="Intakes started" value={s ? sum(s.intakes_started) : '…'} tone="muted" />
      <Tile label="Tickets" value={s ? sum(s.intakes_completed) : '…'} tone="ok" hint="intakes completed" />
      <Tile label="Drop-offs" value={s?.confirm_dropoffs ?? '…'} tone={s && s.confirm_dropoffs > 0 ? 'warn' : 'muted'} hint={s ? `${s.confirm_lists} details lists shown` : ''} />
      <Tile label="Complaints" value={s ? complaints : '…'} tone={p1 > 0 ? 'danger' : complaints > 0 ? 'warn' : 'muted'} hint={s ? `P1 ${p1} · P2 ${s.complaints.P2} · P3 ${s.complaints.P3} · P4 ${s.complaints.P4}` : ''} />
      <Tile label="Failures" value={s ? s.bot_errors + s.failed_sends : '…'} tone={s && s.bot_errors + s.failed_sends > 0 ? 'danger' : 'ok'} hint={s ? `${s.bot_errors} bot errors · ${s.failed_sends} failed sends` : ''} />
      <Tile label="Reply time" value={s?.reply_seconds_avg != null ? `${s.reply_seconds_avg}s` : '-'} tone="muted" hint={s?.reply_seconds_median != null ? `median ${s.reply_seconds_median}s over ${s.replies_measured}` : ''} />
    </div>
  );
}
