-- Rollback of monitor_events_001_create.sql. NEVER run without an explicit go-word
-- from the user. Set MONITOR_EVENTS_ENABLED=false first (and docker compose up -d):
-- with the table gone the bot still answers, but logs one ERROR per 10 minutes.
-- The log's rows are gone with it; export them first if they matter.
begin;
drop table if exists public.cb_bot_events;
commit;
