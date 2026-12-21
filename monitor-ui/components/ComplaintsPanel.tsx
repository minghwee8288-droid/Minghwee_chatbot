'use client';

import { sgt, label } from '@/lib/format';
import type { Complaint, Status } from '@/lib/types';
import { Badge, Card, Empty } from './ui';

export function ComplaintsPanel({ complaints, status }: { complaints: Complaint[] | null; status: Status | null }) {
  const open = status?.open_complaints;
  return (
    <Card
      title="Complaints (30 days)"
      right={
        open && (
          <div className="flex gap-1 text-xs">
            {(['P1', 'P2', 'P3', 'P4'] as const).map((lvl) => (
              <Badge key={lvl} tone={lvl === 'P1' && open[lvl] > 0 ? 'danger' : open[lvl] > 0 ? 'warn' : 'muted'}>
                open {lvl}: {open[lvl]}
              </Badge>
            ))}
          </div>
        )
      }
    >
      {!complaints ? (
        <Empty>Loading…</Empty>
      ) : complaints.length === 0 ? (
        <Empty>No complaint tickets in the last 30 days.</Empty>
      ) : (
        <div className="max-h-80 overflow-auto">
          <table className="w-full text-sm">
            <thead className="text-left text-xs uppercase tracking-wide text-slate-500">
              <tr>
                <th className="py-1 pr-3">Ticket</th>
                <th className="py-1 pr-3">Level</th>
                <th className="py-1 pr-3">Type</th>
                <th className="py-1 pr-3">Safe</th>
                <th className="py-1 pr-3">Status</th>
                <th className="py-1">Raised (SGT)</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100">
              {complaints.map((c) => (
                <tr key={c.ticket_ref} className={c.level === 'P1' ? 'bg-red-50/60' : ''}>
                  <td className="py-1.5 pr-3"><code className="rounded bg-slate-100 px-1.5 text-xs">{c.ticket_ref}</code></td>
                  <td className="py-1.5 pr-3"><Badge tone={c.level === 'P1' ? 'danger' : c.level === 'P2' ? 'warn' : 'muted'}>{c.level}</Badge></td>
                  <td className="py-1.5 pr-3">{c.complaint_type ? label(c.complaint_type) : '-'}</td>
                  <td className="py-1.5 pr-3">{c.safe_status ? label(c.safe_status) : '-'}</td>
                  <td className="py-1.5 pr-3">{c.status}{c.workflow_status ? ` · ${c.workflow_status}` : ''}</td>
                  <td className="py-1.5 text-slate-500">{sgt(c.created_at)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </Card>
  );
}
