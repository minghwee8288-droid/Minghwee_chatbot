'use client';

import { ago, sgt } from '@/lib/format';
import type { Status } from '@/lib/types';
import { Badge, Dot } from './ui';

export function StatusBar({ status, unreachable, updatedAt }: { status: Status | null; unreachable: boolean; updatedAt: Date | null }) {
  const botOk = !unreachable && Boolean(status?.checks?.database && status?.checks?.checkpointer_durable);
  const whapiOk = !unreachable && Boolean(status?.checks?.whapi_channel);
  const lastIn = status?.last_inbound_at ?? null;
  const stale = lastIn ? Date.now() - new Date(lastIn).getTime() > 12 * 3600 * 1000 : false;
  return (
    <div className="flex flex-wrap items-center gap-x-6 gap-y-2 rounded-2xl bg-white px-5 py-3 text-sm shadow-sm ring-1 ring-slate-200">
      <span className="flex items-center gap-2">
        <Dot ok={unreachable ? false : status ? botOk : null} />
        <strong>Bot</strong> {unreachable ? 'unreachable' : status ? (botOk ? 'running' : 'degraded') : '…'}
      </span>
      <span className="flex items-center gap-2">
        <Dot ok={unreachable ? false : status ? whapiOk : null} />
        <strong>WhatsApp</strong> {status ? (whapiOk ? 'connected' : 'not connected') : '…'}
      </span>
      <span className="flex items-center gap-2">
        <Dot ok={status ? !stale : null} />
        <strong>Last client message</strong> {lastIn ? `${ago(lastIn)} (${sgt(lastIn)} SGT)` : '-'}
      </span>
      <span>
        <strong>Last reply</strong> {status?.last_bot_reply_at ? ago(status.last_bot_reply_at) : '-'}
      </span>
      <span className="flex items-center gap-2">
        <strong>Model</strong> <code className="rounded bg-slate-100 px-1.5 py-0.5 text-xs">{status?.model ?? '-'}</code>
        {status && <Badge tone={status.model_pinned ? 'ok' : 'warn'}>{status.model_pinned ? 'pinned' : 'alias'}</Badge>}
      </span>
      <span>
        <strong>Version</strong> {status?.version ?? '-'} <span className="text-slate-500">({status?.environment ?? '-'})</span>
      </span>
      {status?.last_startup_at && <span className="text-slate-500">started {ago(status.last_startup_at)}</span>}
      {status && !status.gate_enabled && <Badge tone="warn">safety gate OFF: every client</Badge>}
      <span className="ml-auto text-xs text-slate-400">refreshed {updatedAt ? updatedAt.toLocaleTimeString('en-SG', { hour12: false }) : '…'} · every 60 s</span>
    </div>
  );
}
