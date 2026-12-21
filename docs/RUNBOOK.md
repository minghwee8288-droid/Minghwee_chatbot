# Runbook: switching things off, rolling back, checking health

Short, for whoever is on the server. Everything here is reversible. The bot is one
container (`chatbot`) built from this repo; settings come from `.env` on the server,
which `git pull` never touches.

## 1. Turn one feature off

1. Find the switch below (or in `app/config.py`, where every setting has a comment).
2. On the server, add or edit the line in `.env`, e.g. `CONFIRM_BEFORE_CLOSE_ENABLED=false`.
3. `docker compose up -d` — **not** `docker compose restart`, which does not re-read `.env`.
4. Check the startup log: `docker compose logs --tail 50 chatbot` (it prints the model id,
   the safety gate, and whether the event log and the monitoring API are on).

A switch that is a Python constant (in a module, not in `.env`) needs a one-line code
change and a rebuild (`git pull && docker compose up -d --build`). Those are listed in
CLAUDE.md section 7 under "Step … switches"; the `.env` ones are below.

## 2. Roll back a deploy

```bash
cd /home/deploy/Minghwee_chatbot
git log --oneline -5                       # find the last good hash (CLAUDE.md §11 names them)
git checkout <last-good-hash>
docker compose up -d --build chatbot       # the Help service is untouched
docker compose logs --tail 50 chatbot
curl -s http://127.0.0.1:8000/health/ready # "status":"ok"
git checkout main                          # when the fix is ready, then pull and rebuild
```

A `.env`-only mistake needs no checkout: fix the line and `docker compose up -d`.

## 3. Check health and logs

```bash
curl -s http://127.0.0.1:8000/health/ready        # status ok | degraded; checks: database, whapi_channel, whapi_token, checkpointer_durable
docker compose ps                                 # healthy / unhealthy label
docker compose logs --since 30m chatbot | grep -E "ERROR|CRITICAL|Graph execution failed|Alert"
docker compose logs chatbot | python scripts/latency_report.py   # p50/p90 per step
```

The dashboard (`monitor-ui/`, its own Vercel project) shows the same plus the event log
`cb_bot_events` (`MONITOR_EVENTS_ENABLED`, default on): a reply that did not deliver, a
bot_error, every handover and ticket, complaints by level, a degraded health check, each
startup. The red rows are the failures. It reads `GET /internal/monitor/*` with
`MONITOR_API_KEY`; "Bot unreachable" on the dashboard means the API (so usually the bot)
is not answering. If the event feed is empty, check the log for `cb_bot_events insert
failed` (the migration `scripts/sql/monitor_events_001_create.sql` not applied). Nothing
pushes a notification anywhere: the dashboard is pull-only, refreshed every 60 s.

## 4. Stop the bot entirely (safety gate)

The quickest silence that keeps the portal working: set `BOT_ALLOWED_NUMBERS` in `.env` to
a single test number (never empty — empty means EVERY client) and `docker compose up -d`.
The log line `Safety gate ON — the bot will only reply to …` confirms it. To stop the
process altogether: `docker compose stop chatbot` (the portal keeps receiving messages;
nothing is answered until `docker compose up -d`).

## 5. Who to tell

- Staff on the WhatsApp line: that clients will get no automatic reply, and for how long.
- Thomas (Ming Hwee): before any rollback that changes what clients see, and after it.
- Whoever deploys next: a line in CLAUDE.md section 11 saying what was rolled back and why.

## 6. Before any push to main

`bash scripts/predeploy.sh` (offline suites + the real-model eval set; `--skip-eval` for a
quick pass). A model change (`OPENROUTER_MODEL`) always needs the full eval first.

## 7. The `.env` switches (true/false unless stated)

| Setting | Default | One line |
|---|---|---|
| `MONITOR_EVENTS_ENABLED` | true | The event log `cb_bot_events` (failed sends, bot errors, handovers, tickets, complaints, health, startup). |
| `MONITOR_API_KEY` | empty | The dashboard's read-only API `GET /internal/monitor/*`; empty = the routes do not exist. |
| `BOT_ALLOWED_NUMBERS` | empty | The safety gate: only these numbers are answered; EMPTY = everyone. |
| `COMPLAINT_TRIAGE_ENABLED` | true | A helper's complaint graded P1-P4 and triaged; off = the single crisis reply. |
| `COMPLAINT_ASK_NAME_ENABLED` | true | Her name asked once in the complaint flow, after safety. |
| `NOT_SAFE_CLOSING_V2_ENABLED` | true | The P1 message ends "reply safe…"; a later "not safe" gets the short line. |
| `CONFIRM_BEFORE_CLOSE_ENABLED` | true | The details list and "Is everything correct?" before the closing and the ticket. |
| `CANDIDATE_CLOSE_V2_ENABLED` | true | A job seeker's registration closes on the two fixed messages. |
| `ANSWER_READS_WHOLE_MESSAGE_ENABLED` | true | An answer to our question is read against the question anywhere in our last message. |
| `ACK_REASK_ENABLED` | true | A bare "ok" with our question pending gets the question again. |
| `SEND_BACK_INTENT_ENABLED` | true | "Send my helper home" is its own request, never the replacement intake. |
| `CORRECTION_GUARD_ENABLED` | true | "I don't need X" drops X; a question is never asked a third time. |
| `SPEAK_TO_STAFF_ENABLED` | true | "Talk to Shirley" is one ticket, never an intake. |
| `INTRO_ONCE_ENABLED` | true | Claire introduces herself once a day. |
| `NAME_GUARD_ENABLED` | true | The client's name only from this chat; "I'm not X" apologises and asks. |
| `INTAKE_MSG_V2_ENABLED` | true | New hire asks the help type, then Thomas's intake message. |
| `HOUSEHOLD_Q_V2_ENABLED` | true | The household question in Thomas's words. |
| `ALL_AT_ONCE_FIX_ENABLED` | true | "All at once" sends every missing question, the pending one included. |
| `INTRO_V2_ENABLED` | true | Claire's intro line in place of the one-at-a-time / all-at-once offer. |
| `EMPATHY_ACK_ENABLED` | true | One acknowledgement sentence after the help-type answer. |
| `SPECIAL_REQUIREMENTS_Q_ENABLED` | true | Special requirements asked in place of extra duties. |
| `ASK_CONTACT_PREFERENCE` | false | The update-channel and email questions (off = never asked). |
| `JOBSEEKER_DOCS_REQUEST_ENABLED` | true | A job seeker is asked for her documents before her closing. |
| `HOUSEHOLD_NEGATION_FIX_ENABLED` | true | A spouse the client denied is never named. |
| `HANDOVER_REFERENCE` | true | The ticket reference in the handover sentence and chase replies. |
| `SMART_DEBOUNCE` / `DEBOUNCE_AFTER_OUR_QUESTION` | true | Shorter wait for a complete message / an answer to our question. |
| `TYPING_INDICATOR` | true | "typing…" from acceptance until the reply. |
| `LLM_CALL_TIMEOUTS` | true | Per-purpose model timeouts with one retry. |
| `TURN_TIMING_LOG` | true | One timing JSON line per turn. |
| `TRANSCRIPTION_ENABLED` | true | Voice notes transcribed before the graph. |
| `RULES_FROM_DB` | false | Pricing rules from `cb_kb_rules` instead of code defaults. |
| `CALL_CONTEXT_ENABLED` | false | Phone calls carried into WhatsApp. |
| `STARTUP_RECOVERY_SCAN` | false | Answer messages a crash left unanswered, at startup. |
| `RECORD_REPLACED_THREADS` | false | Note replaced checkpoint threads for pruning. |
| `COMPLAINT_CASE_TABLE` | false | Mirror complaints into `cb_complaint_cases`. |
| `ENABLE_API_DOCS` | false | `/docs`, `/redoc`, `/openapi.json`. |
| `OPENROUTER_MODEL` | `openai/gpt-5.6-luna` | The pinned model id; production refuses an alias (`~…-latest`). Change = full eval first. |

Complaint-flow constants that live in `app/graph/complaint_triage.py` (code change +
rebuild): `COMPLAINT_SAFETY_FIRST_ALWAYS`, `COMPLAINT_P2_SAFETY_CHECKS`, `COMPLAINT_ASK_WHO`,
`NAME_AFTER_P1`, `P1_PENDING_REPLIES_V2`, `P1_REFERENCE_ONCE`, `SAFETY_TEMPLATE_ONCE`,
`REFERENCE_LAST`, `ASK_WHAT_HAPPENED`, `ANSWER_WHILE_SAFETY_PENDING`, `ONE_CASE_WHILE_OPEN`;
in `app/services/assignment.py`: `COMPLAINT_ASSIGN_CSO`. Each one `False` = the behaviour
before it, named in CLAUDE.md section 7.
