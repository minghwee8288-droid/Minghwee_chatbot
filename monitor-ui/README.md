# monitor-ui — Claire's operations dashboard

A standalone Next.js 14 app (its own Vercel project, like `reset-ui/`). It shows
the chatbot's status, today's numbers, the event feed, complaints, the intake
funnel, 7/30-day trends, the weekly chat-review sample and the wording approval
log. Read-only: it imports nothing from `app/` and talks only to the chatbot's
monitoring API, server to server, with a key the browser never sees.

```
browser  ──session cookie──▶  monitor-ui route handlers  ──X-Monitor-Key──▶  bot.minghwee.com/internal/monitor/*
```

## Run locally

```bash
cd monitor-ui
npm install
cp .env.example .env.local      # fill in MONITOR_API_URL, MONITOR_API_KEY, MONITOR_UI_USERS, MONITOR_UI_SESSION_SECRET
npm run dev                     # http://localhost:5178
```

## Deploy (Vercel)

New project, **Root Directory `monitor-ui`** (the repo root is a Python service), region
sin1 (`vercel.json`). Environment variables, all server-side:

| Variable | What |
|---|---|
| `MONITOR_API_URL` | `https://bot.minghwee.com` |
| `MONITOR_API_KEY` | the same value as the bot's `MONITOR_API_KEY` in its `.env` |
| `MONITOR_UI_USERS` | `user:password,user2:sha256:<hex>` — who may sign in; empty = nobody |
| `MONITOR_UI_SESSION_SECRET` | 32+ random characters (`openssl rand -hex 32`) |
| `MONITOR_UI_SESSION_HOURS` | optional, default 12 |

On the bot's side `MONITOR_API_KEY` must be set in `.env` (`docker compose up -d`) and the
nginx block for `/internal/monitor/` added (`docs/nginx_allowlist.conf`).

## Layout

- `app/page.tsx` — the dashboard (tabs: Dashboard, Weekly review, Approvals), polling every 60 s
- `app/login/page.tsx`, `app/api/login`, `app/api/logout` — sign-in against `MONITOR_UI_USERS`
- `app/api/monitor/[...path]/route.ts` — the proxy; the only code that sends the API key
- `middleware.ts` — redirects to `/login` without a valid session cookie
- `lib/session.ts` — HMAC-signed cookie (Web Crypto, works on the edge and in node)
- `lib/api.ts` — `monitorGet(endpoint, query)`; `unreachable` when the bot cannot be reached
- `lib/types.ts` — the API's shapes
- `components/` — reusable panels: `StatusBar`, `Tiles`, `EventFeed`, `ComplaintsPanel`,
  `IntakeFunnel`, `Trends`, `WeeklyReview`, `Approvals`, `Unreachable`, `useMonitor` (the poll hook)

## Embedding in the Ming Hwee OS

Each component takes plain data (the API's JSON) and renders with Tailwind classes; none
reads the environment or the cookie. To embed a panel elsewhere: copy `components/` and
`lib/types.ts`, fetch the same endpoints through your own server-side proxy (the key stays
on the server), and pass the JSON in. The API itself is documented in the chatbot
repository at `docs/MONITOR_API.md`.
