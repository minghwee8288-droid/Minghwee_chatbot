'use client';

/**
 * The one dashboard. Every panel polls /api/monitor/* (our own route handlers,
 * which hold the API key) every 60 seconds. When the chatbot cannot be reached
 * the status bar turns red and a "Bot unreachable" notice replaces the tiles.
 */

import Image from 'next/image';
import { useState } from 'react';
import { Approvals } from '@/components/Approvals';
import { ComplaintsPanel } from '@/components/ComplaintsPanel';
import { EventFeed } from '@/components/EventFeed';
import { IntakeFunnel } from '@/components/IntakeFunnel';
import { StatusBar } from '@/components/StatusBar';
import { Tiles } from '@/components/Tiles';
import { Trends } from '@/components/Trends';
import { Unreachable } from '@/components/Unreachable';
import { WeeklyReview } from '@/components/WeeklyReview';
import { useMonitor } from '@/components/useMonitor';
import type { Approvals as ApprovalsData, ComplaintsResponse, EventsResponse, ReviewSample, Status, Summary, Trends as TrendsData } from '@/lib/types';

type Tab = 'dashboard' | 'review' | 'approvals';

export default function Page() {
  const [tab, setTab] = useState<Tab>('dashboard');
  const [eventType, setEventType] = useState('');
  const [eventHours, setEventHours] = useState('24');
  const [trendDays, setTrendDays] = useState('7');
  const [sampleSeed, setSampleSeed] = useState<string>('');

  const status = useMonitor<Status>('status');
  const summary = useMonitor<Summary>('summary');
  const events = useMonitor<EventsResponse>('events', { ...(eventType ? { type: eventType } : {}), hours: eventHours, limit: '300' });
  const trends = useMonitor<TrendsData>('trends', { days: trendDays }, 300_000);
  const complaints = useMonitor<ComplaintsResponse>('complaints', { days: '30' }, 120_000);
  const review = useMonitor<ReviewSample>('review-sample', sampleSeed ? { seed: sampleSeed } : {}, 0, tab === 'review');
  const approvals = useMonitor<ApprovalsData>('approvals', {}, 600_000, tab === 'approvals');

  const unreachable = status.unreachable || (status.error != null && status.data == null);

  async function signOut() {
    await fetch('/api/logout', { method: 'POST' });
    window.location.href = '/login';
  }

  return (
    <main className="mx-auto max-w-7xl space-y-4 p-4 md:p-6">
      <header className="flex items-center gap-3">
        <Image src="/brand/icon-192.png" alt="Ming Hwee" width={36} height={36} />
        <h1 className="text-xl font-semibold text-brand">Claire monitor</h1>
        <nav className="ml-6 flex gap-1 text-sm">
          {(['dashboard', 'review', 'approvals'] as Tab[]).map((t) => (
            <button
              key={t}
              onClick={() => setTab(t)}
              className={`rounded-lg px-3 py-1.5 ${tab === t ? 'bg-brand text-white' : 'text-slate-600 hover:bg-white'}`}
            >
              {t === 'dashboard' ? 'Dashboard' : t === 'review' ? 'Weekly review' : 'Approvals'}
            </button>
          ))}
        </nav>
        <button onClick={signOut} className="ml-auto text-sm text-slate-500 hover:text-slate-800">
          Sign out
        </button>
      </header>

      <StatusBar status={status.data} unreachable={unreachable} updatedAt={status.updatedAt} />
      {unreachable && <Unreachable error={status.error} />}
      {!unreachable && status.error && <div className="rounded-xl bg-amber-50 px-4 py-2 text-sm text-amber-800 ring-1 ring-amber-200">{status.error}</div>}

      {tab === 'dashboard' && (
        <>
          <Tiles summary={summary.data} />
          <div className="grid gap-4 lg:grid-cols-3">
            <div className="lg:col-span-2">
              <EventFeed
                events={events.data?.events ?? null}
                type={eventType}
                hours={eventHours}
                onFilter={(t, h) => {
                  setEventType(t);
                  setEventHours(h);
                }}
              />
            </div>
            <ComplaintsPanel complaints={complaints.data?.complaints ?? null} status={status.data} />
          </div>
          <div className="grid gap-4 lg:grid-cols-2">
            <IntakeFunnel summary={summary.data} />
            <Trends trends={trends.data} days={trendDays} onDays={setTrendDays} />
          </div>
        </>
      )}

      {tab === 'review' && <WeeklyReview sample={review.data} loading={review.loading} onRefresh={() => setSampleSeed(String(Date.now() % 100000))} />}

      {tab === 'approvals' && <Approvals approvals={approvals.data} />}

      <footer className="pb-4 text-center text-xs text-slate-400">
        Read-only. Every number comes from the chatbot&apos;s monitoring API; no phone number or message text is shown unmasked.
      </footer>
    </main>
  );
}
