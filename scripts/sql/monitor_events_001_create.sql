-- monitor_events_001: the bot's event log, cb_bot_events
-- (app/services/monitor_events.py, MONITOR_EVENTS_ENABLED; read by the
-- monitoring API app/monitor/ and the dashboard monitor-ui/).        2026-12-21
--
-- Additive: one new cb_* table, nothing else touched. One row per event the bot
-- records after a reply: a failed send, a bot_error, every handover and ticket,
-- a complaint by level, a degraded health check, a startup. It holds ids, keys
-- and counts; never a phone number or a message's text (the writer masks).
--
-- No foreign key to wp_chat_conversations or cb_tickets: those are the portal's
-- and a reset there must not be blocked by this log. conversation_id and
-- ticket_ref are plain values.
--
-- The bot writes it with the service role (RLS on, no policies, so the portal's
-- keys see nothing). The monitoring API reads it inside BEGIN READ ONLY.
--
-- NOT APPLIED when written. Apply with:
--   python scripts/apply_sql.py --expect-ref <project ref> scripts/sql/monitor_events_001_create.sql
-- Rollback: scripts/sql/rollback/rollback_monitor_events_001_create.sql

begin;

create table if not exists public.cb_bot_events (
  id               uuid primary key default gen_random_uuid(),
  at               timestamptz not null default now(),
  tenant_id        uuid,
  type             text not null
    check (type in ('send_failed', 'bot_error', 'handover', 'ticket_raised',
                    'complaint_p1', 'complaint_p2', 'complaint_p3', 'complaint_p4',
                    'health_fail', 'startup')),
  conversation_id  bigint,                        -- null for health_fail / startup
  ticket_ref       text,                          -- CB-YYYY-NNNN, never an internal id
  level            text check (level is null or level in ('P1', 'P2', 'P3', 'P4')),
  reason           text,                          -- one masked line
  details          jsonb not null default '{}'::jsonb   -- ids, keys, counts only
);

create index if not exists cb_bot_events_at_idx
  on public.cb_bot_events (at desc);
create index if not exists cb_bot_events_type_at_idx
  on public.cb_bot_events (type, at desc);
create index if not exists cb_bot_events_conversation_idx
  on public.cb_bot_events (conversation_id, at desc)
  where conversation_id is not null;

alter table public.cb_bot_events enable row level security;
revoke all on public.cb_bot_events from anon, authenticated;

do $$
begin
  if to_regclass('public.cb_bot_events') is null then
    raise exception 'monitor_events_001: table was not created';
  end if;
  raise notice 'monitor_events_001: cb_bot_events ready - PASS';
end $$;

commit;
