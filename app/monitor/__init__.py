"""The monitoring API: GET /internal/monitor/*, read-only, for the dashboard (monitor-ui/).

Registered by app/main.py only when MONITOR_API_KEY is set. Every query runs in
a BEGIN READ ONLY transaction on SUPABASE_DB_URL (app/monitor/reader.py). Numbers
and masked transcripts only; no phone number or email ever leaves (utils.mask_text,
reader.mask_names). docs/MONITOR_API.md documents the endpoints.
"""
