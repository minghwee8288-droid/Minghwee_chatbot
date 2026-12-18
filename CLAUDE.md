# CLAUDE.md — Ming Hwee Chatbot

**This file is the entry point. Read it before touching code, and update it after.**

---

## 0. Protocol (read first, every session)

1. **Start here, not in the code.** This file describes what the system does, why it is
   built the way it is, and which rules are enforced mechanically rather than by prompt.
   Grep the code to confirm details, but form your mental model here first.
2. **After any change that alters behaviour, update this file in the same commit.**
   Specifically: §4 (graph), §5 (invariants), §6 (data), §7 (config), §8 (persona),
   §9 (known issues), and always append to §11 (change log). A change that leaves this
   file wrong is an incomplete change. **§9 is the queue** — open work lives there, not
   in a second file (see the 2026-09-10 entry for why there is no longer one).
3. **Do not delete the incident notes.** Long comments in this codebase cite real
   conversation IDs and real failures. They are the reason the code is shaped the way it
   is. If you change that code, update the note — never strip it.
4. **Never guess a schema.** The database is shared with two other products. Confirm
   column names and CHECK constraints against the live DB before writing to it.

---

## 1. What this is

A WhatsApp assistant for **Ming Hwee Employment Agency** (Singapore maid agency, MOM
Licence 12C6072). It answers client enquiries, qualifies leads, and hands work to human
agents. FastAPI + LangGraph behind the Whapi WhatsApp gateway, on Supabase Postgres.

It is **project 2 of 3 sharing one Supabase database**:

- `wp_*` — the WhatsApp portal (another product, pre-existing, CHECK-constrained)
- `cb_*` — this chatbot
- unprefixed (`employers`, `candidates`, `profiles`, `leads`, `branches`) — the platform

There is also `portal-ui/` — a React ticket dashboard that reads the same DB directly.

### The two ideas that shape everything

**Topic-scoped escalation.** When something needs a human, the bot raises a ticket for
*that one topic* and keeps answering everything else in the same thread. Only a human
actually replying, or the bot crashing, silences the whole conversation.

**Guards, not just prompts.** Prompt rules are not guarantees. Anything that must not
happen is enforced in `app/graph/guards.py` as well as in the prompt, because the same
prompt produced clean output on one run and rule-breaking output on the next.

---

## 2. Repo map

```
prompt.md            client-facing guide to EVERY prompt the bot uses, quoted from
                     the code. Changing a prompt in app/ means updating it too.
                     The one to trust. allprompts.md (last changed 2026-09-04) and
                     PROMPTS.md (2026-08-07; names a FINALISED_LLM_PROMPTS.md spec
                     that is not in this repo) are old snapshots: do not rely on them.
app/
  main.py            FastAPI app, lifespan, startup validation, CORS
  config.py          ALL settings (pydantic-settings, lru_cached — restart to reload)
  forwarded.py       who may set X-Forwarded-For: the container's gateway, so nginx
  utils.py           phone normalisation, NRIC redaction
  api/
    webhook.py       Whapi webhook, allowlist gate, debounce, agent detection
    health.py        /health (static) and /health/ready (always 200 — parse the body)
  whapi/
    client.py        Whapi HTTP client, retries; recipients must be bare digits
    parser.py        payload -> IncomingMessage; signature verification
    debouncer.py     per-phone buffer, timer restarts on each message
    typing.py        "typing..." from acceptance until the reply (presence API)
  graph/
    graph.py         node wiring, routing, checkpointer, _TURN_RESET, run_turn (which
                     also runs the post-guards every node's reply passes through)
    state.py         ConversationState TypedDict + reducers + effective_contact_type
    guards.py        mechanical output safety — see §5
    language.py      "is this mainly not English?" - script + function words,
                     no model call; gates the non-English harm check
    closure.py       "say nothing" path (acknowledgements, closings)
    complaint.py     a complaint's fixed opening and closing (the wait, the number
                     to call, the ticket reference) - written here, not by the model
    reference.py     the ticket's CB-YYYY-NNNN, put into the handover sentence the
                     reply already has (handover_executor; parked-topic chases)
    complaint_triage.py  a helper's complaint graded P1-P4 and triaged, one question at
                     a time (Thomas's guidelines, 2 Nov 2026); no writes.
                     complaint_templates.py is the approved wording; the ticket and
                     the message are nodes/complaint_triage.py
    clarify.py       a vague action request ("send the video", "any update") is asked
                     about first, then ticketed with the answer (2026-10-28); a call
                     request gets one fixed reply and is never asked about
                     (CALL_REQUEST_DIRECT, 2026-10-29); read by intent_classifier +
                     action_clarifier
    names.py         what may be used as the client's name, "I'm not X", "who am I?"
                     (NAME_GUARD_ENABLED, 2026-12-15)
    send_back.py     sending a helper home without a replacement: detection and the
                     fixed wording, the KB's own process row (SEND_BACK_INTENT_ENABLED)
    staff.py         "talk to Shirley": the reply, the reason, no intake
                     (SPEAK_TO_STAFF_ENABLED)
    corrections.py   "I don't need X" drops X; the third ask goes to the team
                     (CORRECTION_GUARD_ENABLED)
    confirm.py       the details summary before the closing: labels, the list, what
                     a reply means (CONFIRM_BEFORE_CLOSE_ENABLED)
    candidate_close.py  a helper's registration closes on two fixed messages
                     (CANDIDATE_CLOSE_V2_ENABLED)
    llm.py           OpenRouter via langchain_openai; complete() / complete_json()
    checkpointer.py  rewrites LangGraph SQL to cb_-prefixed tables
    nodes/           intent_classifier, rag_retriever, response_generator,
                     info_collector, ticket_creator, handover_executor,
                     blocked_topic_responder, action_clarifier. info_collector is the
                     largest file in app/, then services/ticket.py and guards.py.
    prompts/
      system.py      IDENTITY + RULES + clock + assembly (build_system_prompt)
      style.py       voice guide harvested from real agent transcripts
      templates.py   per-node task instructions, extraction, assault verify
  readonly.py        read-only mode for one request (POST /admin/preview, POST
                     /internal/suggest): every DB write and every RPC but the KB
                     search refused, Whapi refused
  timing.py          one TURN_TIMING JSON log line per turn: phases, LLM calls by
                     node/purpose, DB calls by table, RAG, send. Ids and ms only
                     (scripts/latency_report.py prints p50/p90; TURN_TIMING_LOG=false)
  api/admin.py       POST /admin/preview — the real graph on a test question, writes
                     nothing; 404 unless ADMIN_PREVIEW_SECRET is set. NOT registered in
                     production (POST answers 404, measured 2026-11-04)
  suggest/           POST /internal/suggest (2026-10-28) — reply drafts for a human
                     consultant in the Smart Inbox, up to 4 (validate.MAX_DRAFTS),
                     from Claire's prompt, the rag_retriever node and the guards.
                     Sends nothing and writes nothing; 404 unless SUGGEST_SECRET is
                     set (§7). See docs/SUGGESTED_REPLIES.md and
                     docs/DEPLOY_SUGGESTED_REPLIES.md.
  help/              Help (2026-11-13): the staff "Help" answer service for the OS Portal,
                     its OWN FastAPI app (`uvicorn app.help.main:app`, container
                     chatbot-help, 127.0.0.1:8001). POST /internal/help/answer, called
                     server to server by the portal: searches the KB with the existing
                     rag code and returns a grounded answer with numbered sources.
                     Stateless and read-only: every request runs inside
                     readonly.read_only() and may call only the RPC
                     cb_match_knowledge_base_updated. Imports neither app.main nor
                     app.suggest and starts none of Claire's background work. Own
                     settings (settings.py, from os.environ), own model client (llm.py),
                     own concurrency cap and timeouts. planner.py (standalone query,
                     service, nationality), retrieve.py (embed first; a price question
                     with a service never widens), context.py (numbered records),
                     prompt.py, answer.py (guards from app.graph.guards, a phone guard,
                     staff fee/timeline lines, the [[NOT_COVERED]] marker), router.py.
                     404 unless HELP_SECRET is set. See docs/DEPLOY_HELP.md.
  services/
    kb_rules.py      pricing/contact rules: code DEFAULTS, or cb_kb_rules when
                     RULES_FROM_DB=true (validated whole, last-good fallback)
    ticket.py        field schema DSL, merge policy, ticket CRUD
    lead.py          lead creation/update, numbering, phone matching
    rag.py           embeddings + pgvector search + filtering
    message.py       store/send, auto-reply detection, history
    conversation.py  wp_chat_conversations access, bot_status
    handover.py      cb_handovers; escalation vs stand-down
    complaint_case.py  a helper complaint's ticket, kept up to date
    call_context.py  what was said on a phone call, carried into WhatsApp. OFF
                     (CALL_CONTEXT_ENABLED); cb_call_context_001 APPLIED (2026-11-04)
    contact.py       identify a number against master records
    assignment.py    which agent gets it
    internal_contacts.py  owner/staff numbers the bot never answers
    recovery.py      startup scan for messages a crash left unanswered. OFF
                     (STARTUP_RECOVERY_SCAN); needs recovery_001_claims applied
    transcription.py voice notes -> text
  db/supabase.py     service-role client (bypasses RLS), read retries, insert_numbered
scripts/             preflight, retrieval check, reset, simulate, SQL migrations
  sql/               kb_rules_001_create, kb_rules_002_seed, kb_owner_001_tag_loader,
                     kb_admin_001..007 (kb-admin Phase 1 recorded + the Q&A editor;
                     007 is checks only, of the Phase 2 functions only -
                     012 is the full check), kb_admin_008 (add a new Q&A entry;
                     on TEST and production), kb_admin_009..013 (document
                     upload: tables, kb_admin_doc_owner, nine functions,
                     checks, probe seed) and kb_admin_014 (exact live search,
                     baseline batch on first replacement); 009..014 on TEST
                     and production (2026-10-05; run 012 AFTER 014); kb_admin_015_watcher
                     (the KB watcher; on PRODUCTION since 2026-10-15, not on TEST;
                     012's editor check now expects 16, or 24 once 015 is there, 27 with 016),
                     kb_admin_016_watcher_overlap (overlap on proposals, suggested
                     sub-pages, approver re-draft, KB009; on PRODUCTION since 2026-10-16),
                     kb_admin_017_watcher_sources (per-source render, approver-only
                     unverified connection, failed drafts retried; on PRODUCTION since
                     2026-10-16; 012 expects 31), kb_admin_019_watcher_tags
                     (watcher drafts carry editable service/audience/nationality;
                     NOT APPLIED; 012 expects 32 with it), kb_watch_tags_001_audit
                     (13 watcher entries re-tagged; NOT APPLIED),
                     internal_contacts_001_create (cb_internal_contacts; not applied
                     when written, 2026-10-23), recovery_001_claims
                     (cb_recovery_claims, the startup scan's claims; NOT APPLIED),
                     replaced_threads_001_create (cb_replaced_threads; NOT APPLIED),
                     cb_call_context_001 (cb_call_context; APPLIED on production 2026-11-04)
                     — applied ONLY via apply_sql.py --expect-ref <project ref>
  selfcheck_help.py  Help end to end over httpx ASGITransport with the DB, the model and
                     the search faked; no network (imports no_network first). Asserts
                     Help starts no thread, task or network call and never loads
                     app.main, app.api.webhook or app.suggest.
  help_golden.json   45 golden questions for Help (fees, documents, timelines, policy,
                     5 follow-up pairs, 6 not_found).
  help_replay.py     replays help_golden.json against a running Help service and grades
                     it; prints only, reads source rows back read-only to check figures.
  gen_fee_locked.py  the watcher's fee lock: the 23 questions + 7 corrections the
                     fees document set, read from the loader, written into
                     kb-admin/lib/watcher/fee-locked.ts AND the 015 SQL arrays
                     (--check fails on drift; run by selfcheck_kb_prep --offline)
  seed_kb_canary.py  writes (never applies) the SQL seeding cb_kb_canary with the bot's
                     own embed_query; kb-admin must reproduce that vector to publish
  target_guard.py    every writing script calls require_ref(): prints the ref and
                     exits unless SUPABASE_URL (and the DB URL) name that project
portal-ui/           React + Vite ticket dashboard (separate deliverable)
render-service/      headless-Chromium page renderer for kb-admin's KB watcher
                     (2026-10-15): its OWN container and compose file on the bot's
                     server, port 127.0.0.1:8100, one nginx path. Imports nothing
                     from app/, the bot never calls it. Used only for a watched page
                     marked "Render with browser" (017; KB_RENDER_URL/KB_RENDER_SECRET
                     on Vercel). System Chrome (RENDER_CHROME_CHANNEL=chrome), site
                     allowlist RENDER_ALLOWED_HOSTS (default kemlu.go.id).
                     Live at `https://bot.minghwee.com/kb-render/` (`GET /kb-render/health`
                     answers, measured 2026-11-04). See render-service/README.md.
reset-ui/            Next.js "clear a conversation" page (separate deliverable, own
                     Vercel project). Standalone: imports nothing from app/, calls no
                     chatbot endpoint, talks to Supabase directly with the service-role
                     key from its own serverless functions. See reset-ui/README.md.
                     Full clear (RESET_FULL_CLEAR_ENABLED, 2026-12-15): lib/fullClear.ts runs
                     lib/full-clear-plan.json (= scripts/full_clear_plan.json) in one
                     transaction; needs SUPABASE_DB_URL, else the older reset runs.
kb-admin/            Next.js knowledge-base tool (Documents, Rows, Rules, Test a
                     question; Phase 2: edit Q&A entries; Phase 3 scope A: add a new
                     Q&A entry; scope B: upload, review, impact-check, publish,
                     restore and retire documents). Standalone: imports nothing
                     from app/. Signs in via Supabase Auth + an active cb_kb_admin_users
                     row (viewer | editor | approver), checked on every request.
                     READS as kb_admin_reader inside BEGIN READ ONLY. WRITES only as
                     kb_admin_editor, which holds no table privilege and can only
                     EXECUTE 24 SECURITY DEFINER functions (lib/access.ts) -
                     the six Q&A ones (kb_admin_004, 008), the nine document ones
                     (011), kb_admin_match_live (014) and the eight watcher ones
                     (015, production 2026-10-15) - which enforce roles,
                     the 1200-char limit, no NRIC, approval, stale drafts and the
                     embedding canary, and audit every write (cb_kb_audit, append-only;
                     cb_kb_entry_versions holds drafts and history; the bot reads
                     neither). A trigger audits any OTHER write to the live table as
                     external_*. Editor env vars (kb-admin/.env.example):
                     KB_ADMIN_DB_PASSWORD_EDITOR (or _FILE), KB_ADMIN_EMBEDDING_API_KEY,
                     KB_ADMIN_EMBEDDING_BASE_URL - ALL absent = read-only.
                     **Editing is ON in production**: all three are set on Vercel
                     (since 2026-09-30), and approvers publish and retire live from
                     the site. Access (cb_kb_admin_users, 2026-10-08): Mahin and Thomas
                     (Ming Hwee) approver, Ratna editor, Vaidik viewer; rows are
                     added only by a reviewed SQL file (kb_admin_users_*.sql).
                     No service-role key; an LLM key only with the watcher on. Test a question calls the bot's
                     POST /admin/preview, which is not registered in production, so it
                     does not work there today. See kb-admin/README.md; `npm run selfcheck`
                     before any change; `npm run dev:test` runs it against TEST.
                     RULES: the loader skips (and reports) every row tagged
                     metadata.managed_by='ui', which a published edit sets - never
                     "fix" that. The kb_admin rollback files are NEVER run without an
                     explicit go-word from the user.
                     KB WATCHER (2026-10-15, stages 1-3, OFF): Watched pages
                     (/sources), Page changes to review (/watch), scheduled route
                     /api/watcher/run (vercel.json, daily; 404 unless WATCHER_ENABLED).
                     lib/watcher/* is pure and offline-tested; migration 015 is on
                     production (2026-10-15). KB_SOURCES_ENABLED unset (as now) =
                     no page, no fetch, nothing. See kb-admin/README.md.
```

---

## 3. Request lifecycle

```
Whapi POST -> _accept (verify, 200 immediately, work in BackgroundTasks)
  -> parse_webhook -> IncomingMessage[]
  -> from_me?  yes -> handle_outbound  (agent detection -> silence the bot)
               no  -> handle_inbound
       replay guard (in-memory, 900s TTL)
       contentless protocol event (delete, reaction)? ignored, not a client message
       may_engage()  -> allowlist -> bot_status -> agent grace window
       transcription (voice -> text) BEFORE the gate's answer is acted on, so the
                     safety override sees the words; skipped for a blocked number
       _human_conversation (quoted staff message, picked-up ticket) -> quiet
       maybe_return_to_bot -> still paused for a human? quiet, safety override only
       store, read receipt, identify contact
       typing indicator started (background; skipped if silent or parked)
       debouncer.add()  (timer restarts per message; the newest message picks
                        the wait: DEBOUNCE_SHORT_SECONDS if it looks complete,
                        else DEBOUNCE_SECONDS)
  -> process_batch -> per-phone asyncio lock -> _process_locked
       redact NRIC, build ~20-key payload, run_turn(thread_id, payload)
       repeat guard (90s window) -> send_bot_reply
```

**Everything is per-process and in-memory**: replay guard, per-phone locks, debouncer
buffers, sent-by-bot cache. **Run exactly one worker and one replica.** More than one
breaks duplicate suppression, the debouncer and agent detection.

---

## 4. The graph

```
START -> intent_classifier
  suppress_reply ................................. END
  end_turn (a fixed reply the classifier wrote:
    name denial, "who am I?", send-back question,
    correction) .................................. END
  a helper's complaint (complaint_step) .......... complaint_triage -> END
  clarify_action / action_answer ................. action_clarifier
                                                   (question -> END; answer or call request ->
                                                   ticket_creator, or END when it lands on an
                                                   open ticket as a follow-up)
  blocked topic + KB-answerable intent ........... rag_retriever
  blocked topic (anything else) .................. blocked_topic_responder
  dispute_assault ................................ handover_executor
  default ........................................ rag_retriever

rag_retriever
  still parked ................................... blocked_topic_responder
  answer_only (a question about hiring a helper) . response_generator
  completed_request (status of finished work) .... response_generator
  finished_collection, not a new request for it .. response_generator
  enquiry_overview_due (asked about a service) ... info_collector
  money question on top of another service,
    and not an answer to our own question ........ response_generator
  service/enquiry/dispute/candidate intent ....... info_collector
  fields_for(service_type) non-empty .............. info_collector
  default ........................................ response_generator

info_collector
  no service_type ................................ response_generator
  info_complete .................................. ticket_creator
  default ........................................ END  (question asked, wait)

response_generator
  needs_handover, no ticket ...................... ticket_creator
  needs_handover, has ticket ..................... handover_executor
  default ........................................ END

ticket_creator -> handover_executor -> END
blocked_topic_responder -> END
```

State lives in a LangGraph Postgres checkpointer on `cb_checkpoint*` tables, keyed by
`wp_chat_conversations.langgraph_thread_id`.

The complaint assessment runs beside the classifier inside the `intent_classifier` node
(`_classify_with_prefetch`); when it takes the turn, the classifier's call is cancelled.

`_TURN_RESET` (graph.py) blanks 24 per-turn fields each invocation (`end_turn` and
`apology_prefix` added 2026-12-15; `lead_replies`, the
messages sent BEFORE the reply, added 2026-11-19). `ticket_id` is in
that list; `created_lead_id` deliberately is **not** — it must survive across turns
because the lead is opened early and the ticket is created much later.

---

## 5. Invariants enforced in code (not just prompts)

| Rule | Where | Notes |
|---|---|---|
| No invented figures | `guards.ungrounded_figures` | Only catches numbers >= 100. Digits must be Western — prompt rule 12b enforces that in every language. |
| No named colleague / no promised time | `guards.strip_handover_talk` | Handover *announcements* are now required (§8). This catches only "Grace will call at 3pm". The name half is case-SENSITIVE via `(?-i:...)`. |
| Canned strings are pre-vetted | import-time assert in `blocked_topic_responder.py` | Strings sent verbatim bypass the guards, so they are checked at import. |
| No prompt echo / degenerate output | `guards.is_degenerate` | Weak on unspaced scripts (Chinese, Burmese). |
| Max 2 sentences (3 on a greeting, a handover close, or an answered question) | `guards.clamp_reply` | Logs the discarded tail deliberately. Two is one short of what those three turns structurally need — see §11. |
| Claire never speaks of Ming Hwee as a third party | `guards.speaks_of_us_as_a_third_party` | "we sent it to the agency, they have passed it up" and prompt-leaked "as instructed". Falls back to the vetted holding line. |
| No internal monologue reaches the client | `guards.leaks_internal_reasoning` | Unbracketed process-narration `strip_meta_commentary` misses: "no relevant records found", "the client asked...", "should I ask them or handle this", "never quote". Discards the whole reply for the holding line. The empty-records `rag.format_context` block was reworded so it is no longer a line to echo. |
| A vague or mistyped answer does not close a field | `info_collector._unfinished` | Value is kept; the field returns to the front of the queue for one more ask. |
| Never repeat an opener | `guards.strip_repeated_opener` | Checks several previous bot lines. |
| One phone, one lead, ever | `lead.create_if_absent` (§1B) | **Currently scoped per-table — see §9.** |
| Ticket survives a dead lead link | `ticket.create` retry | Drops `created_lead_id`, records `notes.lead_link_broken`. |
| NRIC never reaches the LLM | `utils.redact_nric` | Applied to the batch text; the raw body is still stored in the DB. |
| Assault: keyword override, no LLM confidence | `intent_classifier.ASSAULT_PATTERNS` | **English-only — see §9.** |
| A message not mainly in English always gets the harm check | `language.mainly_non_english` + `intent_classifier.non_english_harm_check_due` (`NON_ENGLISH_HARM_CHECK`), in the classifier and `webhook.emergency_override` | Script first (Burmese, CJK, Indic...), then Bahasa/Tagalog/romanised-Hindi function words against English ones. Run beside the classifier, so it adds no wait; harm: true returns exactly what a keyword hit returns. Out of hours it is what lets a non-English report through the English keyword gate. |
| A transfer is never asked the first-time-hire question | `intent_classifier._TRANSFER_PATTERN` | "transfer" beside maid/helper/employer/permit/service, or "change employer", forces `transfer`. Does not fire while another service is mid-collection. English-only (§9.2). |
| A client is TOLD what we recognised, not just silently spared the question | `info_collector` (`recognised_note`) | Fires once, off `placed_helper`. Suppresses `returning_note`, which says the opposite. |
| The channel is chosen before the address is asked for | `_WANTS_EMAIL` gate | `update_channel` first; `email` only if they picked email. |
| The AI introduction survives a first-turn answer | `info_collector.COLLECTOR_INTRO_NOTE` | Repeated in the instruction that wins over the system prompt on a collector turn. |
| No flow anywhere asks for a case ID | `SERVICE_FIELDS` | All four removed. The case is found from the phone by `contact.find_active_case()`. Asserted by `scripts/selfcheck_flows.py`. |
| A run of questions always says why it is asking | `info_collector._COLLECTION_PURPOSE` | Once, on the opening turn. Every flow with more than 4 fields has an entry, and that is asserted. |
| Claire uses the client's name when she knows it | prompt rule 1c | The positive half of 1b, which only ever said which name NOT to use. |
| An employer looking FOR a transfer helper is never asked her name | `_TAKING_ON_TRANSFER` / `_RELEASING_HELPER` gates | Everything after the direction question is gated on it. |
| A helper asking to be transferred keeps the helper flow | `intent_classifier._HELPER_SPEAKING` | Beats the employer fallback for `transfer`. "transfer my helper" excluded by lookahead. |
| The employer flow asks what the candidate form profiles | `SERVICE_FIELDS["new_hiring"]` | `helper_room`, `helper_profile`, `special_duties` come straight from `candidates.biodata.commitments`. |
| A new hire's cost is never quoted before a salesperson speaks to them | `guards.quotes_hiring_package_cost` + `COST_WITHHELD_SERVICES` | Salary, levy and the $5,000 bond deliberately still go out. |
| A small-ticket service explains itself before it collects | `info_collector.briefs_on_this_turn` | `renewal` and `insurance`, on the turn after the first question. NOT `passport_renewal` — it briefs at the END instead, and an opening overview there reintroduced the embassy. Asserted across a turn SEQUENCE, because the condition this replaced could never be true. |
| The overview turn searches for the SERVICE, not the client's answer | `rag_retriever.OVERVIEW_QUERY` | That turn's message is usually a name, so the query built from it retrieved nothing — `renewal` measured 0.000. Same trick `BRIEFING_QUERY` already used. |
| A renewal never asks for a case ID | `SERVICE_FIELDS["passport_renewal"]`, `["renewal"]` | `_case_id()` deliberately absent. Client instruction, 2026-09-04. |
| Nobody is asked whether they have hired with us before | `info_collector._known_fields` | Filled from `prior_hires` either way now — zero reads as "first time with us". |
| An existing client is not asked for a helper we placed | `contact.get_placed_helper` | Only when there is exactly ONE live placement naming a candidate. |
| A volunteered requirement is acknowledged, not silently filed | `info_collector._VOLUNTEERED_REQUIREMENT` | Adds a note to the collector instruction. Narrow on purpose — "can't"/"don't" excluded. |
| A service filter never starves an answerable question | `rag_retriever` (widening retry) | Below the soft floor, retries with no service filter. Nationality is kept. |
| A returning client is never asked if they have hired before | `info_collector._known_fields` | Filled from non-archived `placements`. Only a POSITIVE count is evidence — 0 also means "unknown number". |
| An answer to our own question cannot be dragged onto a parked topic | `intent_classifier` (live-collection rule) | Unless the client names that service or chases its status. |
| A job-seeker is never met with a holding line | `intent_classifier._JOBSEEKER_PATTERN` | "need a job", "provide work to us", "someone's home … work", "I am a maid" force `candidate_registration`. Skipped for a known employer, so "someone to work at **my** home" stays `new_hiring`. |
| A generic question mid-collection is searched with the service as its subject | `rag_retriever._search_query` | `intent=other` used to send the message bare. "what is the process" then scored **0.000 filtered and unfiltered**. |
| A direct hire collects something | `SERVICE_FIELDS["direct_hiring"]` | Was an empty list, so the ticket said only "wants us to process a helper they have already chosen". Ten fields now; asserted. |
| The notice-period question is only put about a helper who is still employed | `_STILL_EMPLOYED` gate | `excludes` first, so "free to take a new job" and "between jobs" do not match on the word they contain. |
| A passport-renewal answer never names a route we have not established | `info_collector._NATIONALITY_DEPENDENT` + `_known_nationality` | The paperwork differs by nationality and the retrieval filter is DROPPED when the nationality is unknown, so all three routes compete. |
| A cost question never starts a second intake | `graph.route_after_rag` + `_other_service_established` | `fee_enquiry`/`salary_enquiry` collect ONLY when nothing else is in hand. |
| ...and a cost question that NAMES a service is answered, not qualified | `intent_classifier` (the money rule) + `_named_service` | The door the row above leaves open: it keys on another service being ESTABLISHED, and here the service is named in the very message asking the price. The SERVICE moves and the INTENT deliberately does not — that is what routes it to `response_generator` instead of opening the named flow's intake. |
| A passport phrasing is not the work permit's price | `_NAMED_SERVICE` order (`passport` before `renew`) | $450 against $695, both in `FEE_STATED_SERVICES`, so the wrong one goes out STATED rather than deferred. `ungrounded_figures` cannot catch it — $695 is genuinely in the records. The table got this right for insurance and wrong for passports for a fortnight. |
| A price question that names nothing still has a subject if the conversation had one | `rag_retriever._subject_service` | "The whole conversation" holds for an opening *"how much do you charge?"* and is false for a repeat after the handover, where the query went out bare and returned three chunk rows with no fee at **0.436 — above** the floor. Retrieval only, like `_RETRIEVAL_ALIASES`: nothing re-parks the topic. `salary_enquiry` stays out, as it does from `_SUBJECTLESS_INTENTS`. |
| The subject is tagged in the words the records use | `rag_retriever._RETRIEVAL_LABELS` | `renewal` is the one key that does not read as itself — of WHAT? — while every row says "work permit renewal". Better on 5 of 5 renewal probes, worse on none (+0.197 on the process, +0.243 on the timing), and on the money path it is 0.399 (**under** the floor, so `weak_retrieval` discards the reply) against 0.558. |
| A client restating a question is asking it, not chasing | `guards.asks_again` + `ASKED_AGAIN_NOTE` + `asks_general_info` | Their phrasing is usually not interrogative at all, so every existing detector missed all six live phrasings. One definition, read by both answering paths. Gated on having records, so it can never turn an honest "I don't know" into a figure. Sits BELOW the chase test: *"still waiting"* overlaps genuinely and stays held. |
| A question's SHAPE is not its subject | `rag_retriever._SUBJECTLESS_INTENTS` | `process_question`, `document_question`, `general_question` search under the in-flight service, as `other` already did. |
| A care type is never inferred from a bare enquiry | `info_collector` (`_states_a_care_type` on the MESSAGE, not just the value) | "I want to hire a helper" fills nothing. A volunteered one still lands. |
| A live collection survives a turn that resolves to no service | `intent_classifier` (no-service rule) | A turn with no topic in it cannot be a new topic. Guarded on the topic not being parked. |
| The (MDW) tag is used once, not every time | `style.py` | First mention only. |
| An option list the question spells out is read in full | `info_collector._field_guidance` | Applies when the written question already names 3+ of its own options. |
| A process or documents question may answer in steps | `guards.asks_for_process` + `PROCESS_INSTRUCTION` | Both halves required: the detector AND retrieved records. Without records it stays on the two-sentence path. |
| A numbered list is not counted as double the sentences | `guards.clamp_reply` (`_LIST_MARKER`) | `1.` used to end a sentence, so a six-step answer scored twelve and half was cut. Slicing now, so line breaks survive a clamp. |
| A numbered list is a document everywhere except where it was asked for | `guards.looks_like_document(allow_steps=)` | Headings, bold and bullets stay banned on every path. |
| A direct-hire answer never commits to a route we have not established | `info_collector._LOCATION_DEPENDENT` + `_known_helper_location` | A helper already in Singapore skips the embassy and the flight (2-3 weeks); one overseas does not (4-6). Both routes are filed under `direct_hiring`, so the filter does not separate them. |
| A step both hiring flows share is filed once, not copied | `service_type = 'general'` + `load_service_notes._SHARED_WITH_DIRECT_HIRE` | The match function passes `service_type in (filter, 'general')`. Sourcing, matching and interviews stay on `new_hiring` — they are the only difference. |
| An answer that opens no gate has not answered the question | `info_collector._undecidable_gate_keys` | `Gate.state()` closes on an unrecognised value, so two opposing gates on one field both close and every gated field goes with them. Blanked and re-asked, bounded by `max_asks`. |
| A transfer client is never asked when they want it sorted | `SERVICE_FIELDS["transfer_employer"]` | `timeline` deliberately absent. Asking someone in a hurry produces "ASAP" every time. Agency instruction, 2026-09-07. |
| The take-on transfer questions ARE new_hiring's questions | `ticket._hiring_field` | Reused via `dataclasses.replace`, not copied, so a reworded question lands in both flows (§9.8). |
| An answer to our own question never switches the SERVICE | `intent_classifier` (answer rule) | The stickiness rules only rescue `other`/no-service/money. A different hard service simply wins, and a transfer drifted into `new_hiring` on "3 year experienced maid". |
| Whether they are a returning client is never asked, nor offered as an answer | `referral_source` options + `_known_fields` | "returning client" as an option was read into the question, asking a man whose placements we count every turn. |
| A returning client is welcomed back on every flow | `info_collector.returning_note` | Fired off `first_time_hire`, which only `new_hiring` defines, so transfer/renewal/passport got nothing. Now also fires on the opening turn. |
| An answer to our own question is never routed away from the collection that asked it | `guards.answering_our_question` + `route_after_rag` | The classifier's stickiness fixes `service_type` but not `intent`, and the money branch reads `intent`. |
| Every employer flow asks the client's name | `SERVICE_FIELDS[...]["full_name"]` | `transfer_employer` had none, so rule 1c had nothing to use and the lead carried only a phone number. |
| ...and that is now checked as a SET, not one flow at a time | `selfcheck_flows.py` | The row above was written for `transfer_employer` in 2026-09-08 and was simply false everywhere else: renewal, home leave, replacement and insurance never asked at all. Money enquiries are excluded — they are a question, not an intake. |
| No flow asks for a HELPER's name while reading the client's own off WhatsApp | `ticket.NAME_FROM_RECORD_ONLY` + `selfcheck_flows.py` | Adding the field alone changes nothing: `_with_push_name` fills it from the profile and the question is skipped before it is asked. |
| A home leave never quotes a route we have not established | `info_collector._ROUTE_BY_NATIONALITY` | The nationality changes the documents, the lead time **and** the price (PH original passport + itinerary, 4 weeks, $400; ID copies, 2 weeks, $250). |
| The home-leave caveat catches money and timing; the passport one deliberately does not | `_HOME_LEAVE_ROUTE_DEPENDENT` vs `_NATIONALITY_DEPENDENT` | A passport renewal is $450 either way, so suppressing that answer would help nobody. |
| Home leave asks which country she is from | `SERVICE_FIELDS["home_leave"]` | It asked her name and the travel dates only, so there was nothing to route on. The agency's own step 1 is "confirm nationality and intended travel dates". |
| A replacement question is answered from the flow, not from the contract | `load_service_notes` replacement rows | Clause 3.1 of the Client Service Agreement was the top match for seven different questions, five of them **above** the floor, so the widening retry never fired. |
| A `general` row is vetted against the cost guard too | `selfcheck_flows.py` | `general` is retrieved from inside `new_hiring` and `direct_hiring`, where `quotes_hiring_package_cost` runs on the reply. |
| A fee is quoted only where the agency gave us one | `guards.FEE_STATED_SERVICES` vs `COST_WITHHELD_SERVICES` | Exact opposites, asserted disjoint. Renewal/passport/home leave state it; hiring, direct hire, replacement and both transfers defer to a consultant. |
| A price question is a question about the SERVICE | `rag_retriever._SUBJECTLESS_INTENTS` (+`fee_enquiry`) | "How much does it cost" inside a renewal returned Form A's **hiring** schedule. `salary_enquiry` stays out — what a helper earns is about the helper. |
| A service that states its own fee is not widened | `_service_filter` (`FEE_STATED_SERVICES` first) | Widening returned the **work permit** fee ($695) inside a **passport** renewal ($450). A wrong price is worse than a vague one. |
| An undecidable gate only re-asks where the gates cover the whole answer | `info_collector._gates_are_exhaustive` | `requirement`'s gates are childcare/eldercare; "general housework" is a real option opening neither, and was blanked and re-asked three times. |
| A trailing "are there" is a statement | `info_collector._ASKS_SOMETHING` (anchored) | "6 bedroom and 6 bathrooms are there" read as a question and drew a promise to come back with an answer. |
| A bare yes/no does not close a question that is not yes/no | `_BARE_YES_NO` + `_YES_NO_QUESTION` | "Yes" closed "Any preference on her age or experience?". `<=` on the ask count, since both affected fields are `max_asks=1`. ...but a bare NO to an "any...?" / "anything else?" question is a whole answer (`_BARE_NO` + `_ASKS_FOR_ANY`, 2026-10-09). |
| An adjective or an imperative does not hide the question on a parked topic | `blocked_topic_responder._GENERAL_INFO` | "what is the **further** process" and "tell me the process" both fell through, so a home leave with the process in the KB was handed to a human. The same shape as the missing "the" below. |
| A parked topic still answers a bare price question | `blocked_topic_responder._GENERAL_INFO` | "Ok what is cost" needed "what is **the** cost" to match, so a $450 answer was handed to a human. |
| The widening retry cannot undo the fee filter | `rag_retriever._PRICE_QUESTION` + `FEE_STATED_SERVICES` | Below the floor it dropped the filter and reached $695 inside a $450 service. Timing questions still widen. |
| An elongated acknowledgement is an acknowledgement | `closure._unstretched` | "okayyyyyy" drew the handover line a third time. Both collapsed readings are tried — one for "okayyyy", two for "goooood". |
| A service explains itself once, after the field it depends on | `ticket.BRIEFING_AFTER` + `briefing_due()` | `passport_renewal` → `nationality`. Never on the opening turn: before the nationality the only honest answer is "it depends", which is the 2026-09-04 defect. |
| The briefing is remembered across turns | `state.briefed_services` (`_merge_unique`) | Deliberately absent from `_TURN_RESET`, like `created_lead_id`. |
| A briefing never happens on a parked topic, nor over a client's question | `rag_retriever._briefing_turn` | Only the collector briefs; `blocked_topic_responder` never sets `briefed_services`, so without this every later turn would retrieve the briefing set instead of its own answer. |
| A cross-question may not be answered against the records | prompt `ANSWER_THEN_ASK_INSTRUCTION` | "Can she go to the embassy by herself" was answered "Yes" for an **Indonesian** helper, whom our runner collects from the home. |
| The WhatsApp push name is not the client's name | `ticket.NAME_FROM_RECORD_ONLY` + `contact.get_record_name` | `passport_renewal` asks unless our own records hold it. `customer_name` is a profile label; `record_name` is the file. |
| The briefing leads with the cost and the timing | `SERVICE_BRIEFING_NOTE` | "This is straightforward and we'll handle it for you" opens with nothing the client can act on. |
| The briefing is the CLOSING message, after every question | `info_collector` (completion branch) | Agency, 2026-09-08: "After all the questions it should reply with that process message." Heading, then cost, then timing, then the process, then the handover. |
| A discarded briefing is never recorded as given | `briefing_lost` | It was marked given even when a guard threw it away, so it was never retried — live, the client got `passport_expiry`'s question verbatim and no briefing, ever. |
| A price we hold for two nationalities is not the third's price | `ticket.FEE_BY_NATIONALITY` + `fee_is_known_for()` | **$450** was quoted for a **Myanmar** helper. It is in the records (as PH/ID's price), so `ungrounded_figures` passed it. |
| The passport briefing is timeline, then cost, then documents | `SERVICE_BRIEFING_NOTE` | Shirley, 2026-09-09: "nationality → timeline → requirements/documents". It never explains the embassy, the appointment or the runner — that is our processing. |
| Passport renewal does not ask where she is, nor about the work permit | `SERVICE_FIELDS["passport_renewal"]` | Both called out at the 2026-09-09 meeting: location is irrelevant, and WP renewal is "a completely separate process". |
| A fee is quoted for THIS service and THIS nationality, or not at all | `FEE_STATED_SERVICES` + `FEE_BY_NATIONALITY` + `_service_filter` | The agency's first rule of 2026-09-22: *"never answer a fee question using information from another service simply because the nationality or fee category is similar."* Six agency fees now sit in the KB - $1,688/$1,588/$1,288 for a transfer and $1,428/$1,188/$1,168 for a new hire - and membership of `FEE_STATED_SERVICES` is what KEEPS the service filter on a price question and REFUSES the widening retry, so a transfer question cannot reach a hire's fee. Both transfer keys are in it: the employer's is what `_subject_service` returns, the candidate's is what `_aliased()` rewrites it to. |
| ...and the three we hold are not guessed between before we know which | `ticket.fee_varies_by_nationality` + `FEE_NEEDS_NATIONALITY_NOTE` | Measured: *"how much is the agency fee for a new hire?"* with no nationality settled returns ID at **0.688** and PH and MM at **0.679** - nine thousandths apart, all three correct for somebody. Whichever the model reaches for it is right one time in three and the client cannot tell which. The note offers a choice rather than forcing a question, because three labelled figures are a real answer and a client who has not chosen a nationality is often asking in order to choose. |
| ...and a nationality we hold NO figure for is a different refusal | `fee_is_known_for` + `FEE_NOT_HELD_FOR_NATIONALITY_NOTE` | A Myanmar passport renewal is a service we price per nationality and hold no price for. Asking which nationality would be asking a question we already have the answer to, so that one defers to an agent instead. Two predicates because they answer two questions: *may we quote* and *is the nationality what stands in the way*. |
| ...and both are enforced on the REPLY, not only asked for in the prompt | `guards.guard_nationality_fee` (`NATIONALITY_FEE_GUARD`), on all three reply paths | A Myanmar passport renewal was still quoted $450 about one run in ten (§9.28): the figure is in the records, so `ungrounded_figures` passed it. With the service and nationality known: no fee held for her (kb_rules) means no fee figure at all; a fee held means no figure the records or our own earlier messages give only to another nationality ($450 shared by PH and ID passes both). Only the cost sentence is replaced, with "Our agent will confirm the exact fee based on your requirements." Which nationalities have a fee is read through kb_rules; the figures are never in code - who owns one is read off the text (the nationality named nearest it, or the row's KB label). Salary, levy and bond sentences are left alone. English only. The nationality is `lead.nationality_for_fee`: the message, then the live collection, then the parked ticket's `captured_info.details` for the SAME service (Step 4b). Where none is held the replacement names her and the service ("Our agent will confirm the cost for a Myanmar helper's passport renewal."), a figure-free "approximate" cost sentence is replaced too (Step 5 item 17), and nothing is inserted where the reply already says our agent will confirm the fee, cost or amount. |
| The fees are separate amounts and are never added into a total | `templates.FEE_ANSWER_NOTE` | Their rule 10. Found by running their own example 6: asked *"What are the fees for Indonesian new hire?"* with the $1,188 agency fee and all seven third-party figures correctly retrieved, the model ADDED THEM UP and wrote **$1,647** - a number in no record and not the sum of anything. `ungrounded_figures` binned the whole reply, so the guard worked and the client still lost the answer to a handover. |
| A superseded fee table is retired from retrieval, never rewritten | `load_service_notes.RETIRED` (`is_active`) | Form A of the signed Client Service Agreement carries a blank form's illustrative amounts, and they WIN on the form's own words: *"what is the total service fee?"* returned **$1,568 at 0.648** against the correct Filipino row at 0.536, and *"what is the placement fee?"* returned **$4,225 at 0.687**. PART C is also a superseded copy of the Filipino third-party table - $340 against their $350, $200 against $250, $50 against $60. Retired via `is_active`, which `kb_hygiene.sql` already documents as the reversible way to do this: their signed agreement is not ours to rewrite (§9.25), and a superseded price is not ours to serve. |
| One reader decides which nationality a conversation is about | `lead.nationality_in_play` | Three copies, and two had already diverged: the collector read `nationality` alone while retrieval read `preferred_nationality` too - so on a HIRING turn the filter narrowed on a preference the fee guard could not see. Invisible until the hiring fee became nationality-priced, at which point every hiring briefing would have deferred a fee we hold. §9.8, found by using the second caller. |
| A protocol event is not a client message, INBOUND as well as outbound | `message.has_message_content` (was `has_reply_content`) + `webhook.handle_inbound` | `text_for_llm` falls back to `[<type> message]` when there is no body, so a delete notice reached the graph as though the client had typed it - and the collector, finding nothing answered, asked its next question again in different words. Live: *"do you have any pets at home?"* then *"Is there anything else living in the home, such as pets?"*, a minute apart. The predicate already existed and was wired to the outbound path alone. |
| ...and the test is the CONTENT, never a list of type names | the same predicate | A protocol event nobody has seen yet still carries nothing a person wrote, and a voice note or an uncaptioned image carries no body either - a rule reading the TYPE would drop both. |
| A greeting is greeted back, and an announced question is told to go ahead | `guards.greeting_only` + `response_generator.greeting_back` | `has_no_request` covers two shapes and both got the string written for the second: *"Hi"* was answered *"Sure, go ahead. What would you like to know?"* Go-ahead answers a request to ask; to a greeting it presupposes the intent. The name comes from our RECORDS, and nothing of their file is read back - a greeting is not the place to prove we remember them. |
| ...and the PROMPT is what had to change, not just the canned string | `system.build_system_prompt` (the stage line) | Most greeting turns are answered by the model, and rule 7 plus the stage line both said *"do NOT greet again"* on every turn with history - right when they asked something, wrong when their whole message IS the greeting. One definition in `guards`, read by the node that picks the reply and by the prompt that tells the model whether it may greet at all (§9.8). |
| ...and a client who greets twice is still only greeting | `guards.without_greeting` | *"hello, good morning"* left *"good morning"* after one strip, which matches no announcement, so it read as a real request. Stripped in a loop now. |
| Nobody is asked WHICH RELATIVE referred them | `_REFERRED_BY_STAFF` (was `_WAS_REFERRED`) | Live: *"no , family member"* -> *"Who in your family referred you to Ming Hwee?"*. The gate opened on any referral at all, and the name was useless to us either way - a friend's or a relative's is somebody we hold no record of. OUR OWN STAFF is the case that survives, because that name is on our own payroll and the referral is credited to them. |
| ...and the excludes are what the mixed phrasing needs | the same gate | *"my friend who works near your office"* matches `your office` and is still a FRIEND's name. `excludes` is checked first, which is the shape the class docstring is written about. |
| A reason is written in the register of the office | `_WHY_WE_ASK` + the register rule in `_field_guidance` | *"so there are no surprises later"* went out live and the agency objected: *"sounds too casual"*. `additional_notes`' reason ended *"rather than discovered later"*, and that trailing clause is what the model compressed. A reason names what we DO with the answer; `helper_religion` had the same *"rather than X later"* tail and nobody had reported it - the sweep found it, which is why the rule is derived over the table. |
| ...and the rule may not hand the model a clause to reuse | the same rule, examples REMOVED | Its first draft quoted two good reasons as examples, and both leaked: the PETS question came back *"...and agree the house rules before they start"* and religion came back asking about house rules too. §8's rule about naming a thing in the prompt, one register along - the fix states the shape and names only the phrasing to avoid. |
| The intrusive questions say why they are asked | `info_collector._WHY_WE_ASK` | Pets, rest days, house rules. The plain ones (home type, household) stay plain — Thomas asked for exactly that split. |
| A field's own options are grounded figures | `_write(grounded_options=)` | `budget`'s options ARE salary bands, `_field_guidance` tells the model to offer two or three, and `ungrounded_figures` then binned every budget reply. |
| An auxiliary after a comma still makes a yes/no question | `info_collector._yes_no_question` | "Beyond the usual cleaning and cooking, **would** she need to…" — a bare "no" was being re-asked. |
| A returning client is told what we last spoke about | `info_collector.RETURNING_NOTE` | One enquiry, what it was about, and "follow-up or something new?" — never dates, counts, or their history read back. |
| A numbered list is never handed over without a sentence saying what it is | `SERVICE_BRIEFING_NOTE` | "The cost is approximately $450." straight into "1. Copy of your NRIC" — the agency asked how the client is meant to know that is the document list. |
| The briefing ends with the client's own steps, not ours | `SERVICE_BRIEFING_NOTE` (`THE STEPS ARE THEIRS`) + the `what happens next` KB row | Confirm, pay, send documents, sign forms, hear back. The embassy/runner rows stay out of it — that is the same processing the 2026-09-09 meeting excluded. |
| The briefing has ONE ending | `SERVICE_BRIEFING_NOTE` (`CLOSE IT ONCE`) | It asked "Would you like to go ahead?" **and** said it had already passed everything on. The ticket is raised on that same turn, so the question is the half that goes. |
| The bot reads a case and never writes one | `contact.get_cases` + `selfcheck_flows.py` | All eleven `case_*` tables. Asserted mechanically: no insert/update/delete anywhere in `app/`, and no case table so much as NAMED outside `contact.py`. |
| A case is reachable three ways, not one | `contact.get_cases` | `leads.converted_case_id`, `employer_service_requests.converted_case_id`, then `cases.placement_id`. `cases` has no `employer_id` column at all, and `placement_id` is NOT NULL. |
| A case is never excluded by its status | `contact.get_cases` | The old `status = 'active'` filter hid `completed`, `cancelled` and `on_hold` — and the client whose case is on hold is the likeliest of all of them to be chasing us. Statuses only ORDER the list now. |
| A case number is context, never a line to read out | `system._known_cases_block` | The same rule as `RETURNING_NOTE`: referring to what is under way is warmth, reading their file back at them is not. |
| A name we already hold is USED, not just filed | `info_collector.RECORD_NAME_NOTE` | Skipping the question is right; skipping the greeting too makes it look like the name was never handled. Fires on the FIRST turn the name is known, whichever way we learned it — off our records, or because they just typed it. NOT gated behind `returning_note`/`recognised_note`: those decide what the message opens WITH, this decides that it carries the name. |
| A numbered list is never sent without a sentence saying what it is | `templates.PROCESS_INSTRUCTION` + `PROCESS_ADDENDUM` | The same rule the passport briefing got on 2026-09-09, now on both answering paths, so it holds for every service and for a parked topic. Both also close on a sentence rather than on step 8. |
| A question never reads its own bracket options out | `household`, `helper_profile` (no `options`) | "1-2, 3-4, 5-6, or 7 or more" and "30-40, at least 2 years" were `_field_guidance` dropping the field's options in as examples. Removed, not reworded — a question with no options takes any answer. `languages` keeps its options, which ARE the answer. **Now checked as a SET across all seven services**, not on the two fields the agency happened to name — the same correction §9 forced on the client's-name row. |
| A broadcast is never a human agent | `message.is_auto_reply` (+ in-process count) + `webhook._undo_broadcast_standdowns` | The detector is retrospective, so the first copies of a NEW broadcast are indistinguishable from an agent. Two conversations in one run is now enough, and earlier stand-downs are reversed. |
| A negative auto-reply verdict is never cached | `_AUTO_REPLY_VERDICTS` | Caching the first "no" on a fresh broadcast pinned it, so every later copy short-circuited to "no" and silenced the bot estate-wide. |
| A mass announcement is caught on its FIRST copy | `message._BROADCAST_MARKERS` | "Dear Valued Customer" and its kin. `operating hours` is deliberately absent — an agent answering "what time do you open" says it. |
| A transfer's document checklist is filed where the EMPLOYER can see it | `service_type = 'general'` + `selfcheck_flows.py` | `transfer_employer` is not a `service_type` any row uses, so retrieval narrows to `general` (§9.15) — a checklist written for the employer and filed under `transfer` is in the one bucket the person it is for cannot read. |
| A `general` row does not displace the service-specific row beside it | `selfcheck_flows.py` (the forms-row wording) | The cost of the catch-all bucket. "What **documents** does Ming Hwee prepare for a transfer?" was top for `new_hiring`'s own question at 0.754 against 0.726. "forms" separates them; the controls are measured, not assumed. |
| A document list says WHOSE documents they are | `SERVICE_FIELDS["transfer_employer"]`'s two directions + the row text | Retrieval cannot know whether the client is taking a helper on or releasing one, so the row answers both. A releasing employer asked for the new employer's income proof has been asked for a document that is not theirs. |
| A row written for one side of the desk is labelled for that side | `contact_type` on `cb_knowledge_base_updated` + `selfcheck_flows.py` | `service_type='transfer'` survives `resolve_service` only for a CANDIDATE, so an employer-facing checklist filed `contact_type='all'` is served to the HELPER. `contact_type` narrows to this audience plus `all`; the default stays `all`. |
| A LID is never mistaken for a phone number | `parser._is_phone_jid` / `_counterparty` | `normalize_phone` splits on `@` and keeps the front, so `116909177569373@lid` became the "number" `+116909177569373` and an allowlisted client was stood down. The counterparty is resolved from the first identifier whose JID is actually a phone. |
| Every numbered item goes on its own line, on BOTH answering paths | `PROCESS_INSTRUCTION` / `PROCESS_ADDENDUM` (+ `SERVICE_BRIEFING_NOTE`) | The rule was written for the passport briefing on 2026-09-08 and never reached the two general paths, so a documents answer arrived as one paragraph with `1. ... 2. ...` buried in it — one message after a correctly formatted process answer on the same conversation. |
| A value that restates the REQUEST does not answer a preference field | `info_collector._PREFERENCE_FIELDS` / `_states_a_preference` | `replacement_preferences` was filled with "replace her", so it was never asked and the ticket read "Wants in the replacement: replace her". Same shape as the 2026-09-07 care-type defect, one field along. |
| Handing the choice back to us is not a preference | `info_collector._NO_PREFERENCE` | Anchored hard at `^`, so "whatever you want" matched and "you do whatever you want" did not. A short filler lead-in is now allowed; "want" is deliberately not in it. |
| A LID is resolved to its phone number before ANY lookup keyed on the number | `webhook._resolve_lid` + `whapi.resolve_lid` | `GET /chats/<lid>` carries `phone`; `/contacts/<lid>` does not. Done in the webhook because parsing is sync and this is an HTTP call. Unresolvable ⇒ stand down, never a guess at whose number it is. |
| A row nobody has claimed is the bot's to take; only a PAUSE silences it | `webhook._is_paused_for_agent` | The test was `not bot_should_reply(existing)`, which is also true for `bot_status='none'` — and `none` is what the PORTAL writes when it creates the row for a brand-new client, which it usually does first. So the branch returned before `get_or_create` could promote it, and the bot was silent on that number **forever**. The two gates disagreed: `may_engage` had already said engage. |
| `GET /chats/<lid>` is not the last word on a LID | `whapi._sweep_chats` | The same chat, the same minute: `/chats/95786411008174@lid` → `{"type":"unknown"}` with no phone, `/chats/917354708111@s.whatsapp.net` → that chat **with** its number. We cannot use the second form — the phone is what we are looking for — so a miss sweeps the chat LIST, which carries the resolvable record. One sweep learned **2,544** mappings, so it is rate-limited and serves every LID on the channel at once. |
| An unresolvable LID is not handled at all, not merely not answered | `webhook._resolve_lid` returns False + `handle_payload` skips | It used to log "standing down" and then carry on holding the pseudo-number. Inbound the allowlist hid that; **outbound has no allowlist**, so `handle_outbound` called `get_or_create` and minted a conversation keyed on a LID — 145 rows on the live database by 2026-09-14, one of them a second thread for a client who already had one. |
| Cooking is a duty she is asked whether she will take on, not a thing assumed of her | `SERVICE_FIELDS["candidate_new_hiring"]` + the `work_scope` gate | A helper who had just said she does childcare and eldercare was asked what cooking she can do, and objected. The detail question survives for the pairing with the employer's `cooking`, gated the way `pet_detail` is off `pets`. Gated on `work_scope` and NOT on the duties answer: `Gate` matches substrings, so "no i dont want to cook" contains "cook" and opened it. |
| A registration explains what happens next before it hands over | `ticket.BRIEFING_AFTER["candidate_new_hiring"]` + `CANDIDATE_BRIEFING_NOTE` | An employer finishing a passport renewal is told what happens next; a helper who had just answered seventeen questions was thanked and handed over. |
| ...and a job seeker's closing message is not the one written for a buyer | `templates.CANDIDATE_BRIEFING_NOTE` + `rag_retriever.CANDIDATE_BRIEFING_QUERY` | `SERVICE_BRIEFING_NOTE` REQUIRES a cost section, so pointed at a registration it quoted the passport renewal's **$450** as the price of applying for work. `ungrounded_figures` binned it and it was logged as a lost briefing, so she got the bare handover line. The word `cost` is also absent from her query: it matches `_PRICE_QUESTION`, which DROPS the service filter, which is how $450 was in reach at all. |
| A candidate flow searches the candidate's shelf, whatever the master record says | `rag_retriever._retrieval_audience` | `effective_contact_type` puts an employers row above one message, rightly. For RETRIEVAL that hid all 27 helper-facing rows from a job seeker whose number we hold as an employer, and "what is the process" came back at **0.397** — four thousandths under the floor. As a candidate it is 0.437. Retrieval only; the lead, the ticket and the contact type are untouched. |
| A row that narrows its audience says so in its heading | `selfcheck_flows.py` | Was "everything except the transfer checklist". The helper's journey rows are the second set to narrow, and a list of exceptions has to be edited every time — which is how a tripwire stops being read. |
| A candidate's own name is never read off her WhatsApp profile | `ticket.NAME_FROM_RECORD_ONLY` + `selfcheck_flows.py` | The fifth arrival of the same complaint, and the derived rule could not catch it: that one sweeps `EMPLOYER_LEAD_SERVICES`, and a job seeker is not in it. `get_record_name` reads `employers`, so `record_name` is always empty for a helper and the question is always asked — which is right, because this name goes on a Work Permit application. A name she gave on an earlier enquiry still greets her, off `leads_candidate`. **Updated 2026-10-15 (Batch G G5, agency's decision):** a helper whose number is on our candidates file is asked "Am I speaking with <name>?" once (`contact.get_candidate_record`, `info_collector.CONFIRM_CANDIDATE_NAME`); a yes files that name and her country on file (`CANDIDATE_COUNTRY_ON_FILE`), a no asks her name. The push name is still never used. |
| Every question the employer is asked ABOUT a helper has a counterpart she is asked about herself | `selfcheck_flows._MATCHED_PAIRS` + `ticket._matched_options` | Or the consultant matches the two tickets by eye. The employer was asked 25 questions about the helper they want; she was asked 9 about herself, six of them identity and logistics. Nine of the eleven pairings had no candidate half at all. **One pairing was dropped on 2026-09-11** — `additional_notes` → `candidate_notes` — because the agency had her half removed by name; it is written in the table as a decision rather than deleted. |
| ...and both halves of a pairing offer the SAME words | `ticket._matched_options` | Taken from the employer's `Field`, never retyped, for the reason `_hiring_field` exists (§9.8). `preferred_nationality` is the one pair that cannot share a *list* — the employer picks a nationality (`Filipino`) plus "no preference", the helper names a country (`the Philippines`). **Same three countries since 2026-09-11**; until then she was asked an open question, and the note here argued that constraining her would turn a Sri Lankan applicant away. It now does exactly that, by instruction. |
| A candidate key never reuses a portable employer key | `selfcheck_flows.py` | `languages` and `budget` are in `_PORTABLE_ACROSS_SERVICES`, so reusing them would carry an employer's "Mandarin spoken at home" into a helper's file as a language SHE speaks. The direct-hire flow avoided the same trap with its `helper_` prefix, from the other side. |
| No bracket is read out on ANY service, not just the seven | `selfcheck_flows._reads_a_bracket` | The sweep was written over the agency's seven employer services, so a candidate flow was outside it entirely — the same "written for the set that was reported" shape the row itself was created to fix. |
| A documents question is recognised however it is phrased, and by BOTH paths at once | `guards._DOCUMENTS_QUESTION` / `asks_for_documents` | One definition, read by `asks_for_process` (may this reply be a list?) and by `asks_general_info` (does a parked topic answer at all?). They disagreed about the same sentence: "Tell me the documents I needed" matched neither, and "what are the documents I required" matched neither, so the one turn that worked was the classifier happening to return `document_question`. |
| A fee question survives being asked in the plural | `blocked_topic_responder._GENERAL_INFO` | `(?:fee|cost|charge)\b` cannot match "fees" — there is no word boundary inside it — so "is there any fee" was answered and "Is there any fees" was handed to a human. Third time a one-word gap in this pattern has cost a client an answer. |
| A new hire's cost is refused on ALL THREE paths that write a reply, not two | `blocked_topic_responder` (+ `info_collector`, `response_generator`) | The missing one is the path used once a topic is parked — i.e. exactly when a consultant already has it, which is what the rule is about. Live: with a hiring ticket parked, "Is there any fees I need to pay" returned **$4,225 / $4,285**. Every other guard passed it correctly; those figures ARE in Form A. Grounded is not sanctioned. |
| ...and that is derived from which nodes ground a reply, not from a list of three | `selfcheck_flows.py` + `smoke_nodes.py` | A node that runs `ungrounded_figures` over a generated reply is a node that sends one. The import check alone is not enough — it stayed green with the guard disabled outright, so `smoke_nodes` now asserts the REPLY on that state. |
| A job seeker is told plainly that she pays us nothing | `general` + `candidate` KB row, agency 2026-09-10 | And it does not deny the placement loan she can also retrieve: it says she pays **Ming Hwee** nothing and routes any loan question to a consultant, which is what the loan row itself instructs. No figure appears in it. |
| Her closing message says the registration is finished before it lists the steps | `CANDIDATE_BRIEFING_NOTE` | She answered "Here" to the update-channel question and the next thing she read was the hiring process, so she asked "why did you tell the process" — and the bot then apologised and disowned its own correct closing message. |
| The number the agency answers on is CONTENT, not configuration | `load_service_notes.TEXT_REPLACEMENTS` + `selfcheck_flows.py` | Changing the WhatsApp number is one `.env` line; 14 knowledge-base rows named the old one, 13 of them helper-facing, including the emergency and abuse-reporting rows. Swept from the loader's own needles, so a file nobody thought to check cannot keep a replaced string alive. |
| A raw imported chunk can be corrected too, not just a Q&A row | `load_service_notes.TEXT_REPLACEMENTS` | `UPDATES` keys on `question` and a `document_chunk` row has none — §9.15 predicted this gap and said it would need a chunk-level path. Finds rows by SEARCHING for the old text, so a second run is a no-op, and re-embeds, because a row edited without that is still retrieved on its old wording. |
| ...and a specific rewrite is never shadowed by a general one | `selfcheck_flows.py` | The rules run in sequence, so a general needle placed first rewrites the text the specific rule was looking for and that rule silently never fires. Directional, and the check had it backwards on its first run — it flagged the correct arrangement. |
| A job seeker is registered only if she is from one of the three countries we recruit from | `ticket.nationality_state` + `info_collector` (`UNPLACEABLE_NATIONALITY_NOTE`) | The Philippines, Indonesia, Myanmar — named in the question, which constrains the answer space so the extractor has something to map onto. Anyone else is told plainly, and **not** handed to a human: "we do not recruit from your country" is an answer we hold. |
| ...and the question does not then offer a fourth | `Field.options_are_exhaustive` + `info_collector._field_guidance` | The one closed option set in the codebase. Every other one is EXAMPLES — `languages` exists in its current form because the bot hid four of its seven from a Tamil-speaking household — so the guidance ends by saying the client may give something not on the list. On her country that invites the single answer the next turn has to refuse. |
| ...and an answer nobody recognises is asked again, never declined | `ticket._UNPLACEABLE_PATTERN` (a POSITIVE list) | The refusal fires only on a country we can name, never on "did not match the three". `Singapore` and `Hong Kong` are deliberately absent — a helper already here answers "which country are you from" with where she IS. A missed decline is a conversation a consultant closes; a wrong one is a woman told to go away who should not have been. |
| ...and the refusal is a conversation, not a canned line | `info_collector` (the branch runs every turn) | `nationality` lives in the checkpoint, so "why?", "can you still help me" and "I want a job" land in the same branch and are answered against the history instead of drawing the refusal a second time. A correction ("I meant I am IN India, I am FROM Indonesia") needs no special case at all — the field updates and the registration carries on. |
| The salary a HELPER is asked for is in SGD | `expected_salary`'s question | Only on her side: an employer reading "$600-700" is in Singapore and cannot mean anything else, while she is answering from Manila or Jakarta. The bands are still the employer's own, so the pairing still matches. |
| Nothing administrative follows the last question about her | `SERVICE_FIELDS["candidate_new_hiring"]` | `candidate_notes`, `update_channel` and `email` removed 2026-09-11 — she is messaging us ON WhatsApp, so the channel is not a question. The salary answer goes straight into the closing briefing. Asserted as what the flow must NOT contain. |
| The full step-by-step is the CLOSING message, never a preview of it | `templates.CANDIDATE_PROCESS_COMES_LAST_NOTE` | Asked "the further process" at the last question, she got a compressed out-of-order version with the next question tacked on, then the real briefing a turn later — told twice, first telling wrong. A DOCUMENTS question is excluded: that one is answerable at any point (2026-09-10). |
| A service the KB has never been labelled with searches under the label it HAS | `rag_retriever._RETRIEVAL_ALIASES` | `transfer_employer` is not a `service_type` any row uses, so the filter narrowed it to `general` forever. Retrieval only — the ticket, the lead, the field list and the **blocked-topic key** all still see `transfer_employer`, which is what keeps a new transfer off a parked hiring topic. |
| The prompt never names a branch we do not have | `IDENTITY` + `selfcheck_flows.py` | *"Ming Hwee operates three branches — Jurong (HQ), Tampines, and Woodlands"* was hardcoded, and `AGENCY_INFO_INSTRUCTION` licenses the model to state the identity block plainly. The `branches` table holds ONE row, `CHINA TOWN`; the Client Service Agreement names one registered address. So the bot volunteered two branches that do not exist and was then asked for one's address. It now says we have one office and **names no other** — denying them by name puts the name in the context, which is §8's non-Latin-script rule applied to a place. |
| Where we are is answered, never handed over | the six `general` office rows + `_GENERAL_INFO` + `AGENCY_INFO_INSTRUCTION` | A client asking where to come is asking the one thing answerable on the spot, and they act on it by getting on a train. All three paths carry it: an ordinary turn, an `agency_info` turn, and a topic parked with an agent. |
| The address is in the RECORDS, never in the prompt | `selfcheck_flows.py` | `ungrounded_figures` grounds on the retrieved records and on what the client said — **never on the identity block** — so a postal code stated from the prompt is binned and the client gets the holding line. Asserted both ways: no digit of it in either instruction, every part of it in the rows. |
| An agency question is searched for what it asks, not for its own label | `rag_retriever._search_query` | `agency_info` names the SHAPE of a question, so tagging it `(agency info)` is the 2026-09-07 `process_question` defect — it put the office rows outside the top 5 and served clause 6 of the service agreement at 0.425. Searched **bare**, and deliberately not via `_SUBJECTLESS_INTENTS`: that set makes the in-flight service the subject, and "where is your office" during a passport renewal is not about the passport renewal. |
| A care type is never INFERRED from a message that named none | `info_collector._mentions_care` (message, additive) + `_states_a_care_type` (value, subtractive) + `smoke_nodes.py` | The two tests answer different questions and one shape cannot serve both. Subtractive on the message meant "contains a non-filler word", which was true of all eighteen messages in the live transcript — `10`, `HDB`, `600`, `google` — so `requirement` was filled with "general housework" nobody said, never asked, and `children_detail`/`elderly_detail` closed with it. Fails towards asking: a missed volunteered care type costs one question, an invented one costs a wrong match. |
| ...and the RUN of it is checked, not just the predicate | `smoke_nodes.py` (`_stub_extraction` / `_expect_not_collected`) | The predicate was correct the whole time; the call site was not. Asserting the predicate left every check green with the broken call restored — the 2026-09-10 "imported and never called" hole. |
| No flow anywhere takes the client's own name off their WhatsApp profile | `ticket.NAME_FROM_RECORD_ONLY` + `selfcheck_flows.py` | `new_hiring` was the last one out, and joined 2026-09-16: *"why chatbot is not asking the user name like before"*. The set is now every flow that collects a name, so this is a derived rule rather than a list — a new flow with a `full_name` field and no entry fails by name. |
| The salary bands say SGD on both sides of the desk | `budget.options` → `_matched_options("budget")` | The currency is on the BANDS, not just the question, because `_field_guidance` reads the options into what is actually asked — live that produced "such as below $500, $500-600" with no currency named. The digits are untouched: they are the grounding `ungrounded_figures` reads (2026-09-09 D). |

| Claire introduces herself whichever instruction wins the turn | `templates.FIRST_CONTACT_INTRO_NOTE` + `response_generator` + `smoke_nodes.py` | A first message that is a PROCESS question swaps the whole instruction for `PROCESS_INSTRUCTION`, which says nothing about introducing yourself — so the client never learned what they were talking to. Appended AFTER the template is chosen, because the instruction that loses rule 1 is always the specialised one (2026-09-04 was the collector, 2026-09-17 the process path). |
| The reason for a run of questions is never bolted onto the first one | `info_collector.PURPOSE_NOTE_RULES` | "May I know your name so we can recommend a helper suited to your household?" — a name does not help match a helper, and the client came straight back with "why will knowing my name help you". The note said "give the reason before you ask"; "X so that Y" reads as before-you-ask and is still wrong. A reason that does not survive being questioned is worse than no reason. **2026-09-19: "its own clause" was not enough** — a clause joined by a semicolon is still one, and that is exactly what went out. It is its own SENTENCE now, and the semicolon is named. |
| ...and the opening turn NAMES the service it understood, so a wrong reading is correctable | `PURPOSE_NOTE_RULES` ("NAMING WHAT YOU HAVE UNDERSTOOD") | The agency, 2026-09-19: *"hey i need helper"* → *"I'll ask a few details so we can understand your household…"* → *"how you know for what service i need helper"*. An inference the client cannot see is one they cannot correct. Put back as a short clause at the FRONT of the reason sentence, not as a sentence of its own - measured, a third sentence of preamble pushes the question out of the message entirely. |
| ...and states nothing else about them at all | `PURPOSE_NOTE_RULES` ("STATE NOTHING ABOUT THEIR SITUATION") + the `_COLLECTION_PURPOSE` sweep | *"their household"* in the reason is a decision about a client who has written four words. Derived over the whole table rather than fixed on `new_hiring`, so a reason added tomorrow that describes the client fails by name. |
| ...and the message still ends with the question | `PURPOSE_NOTE_RULES` ("ENDS WITH THE QUESTION") | All of that is framing for the question we are there to ask, and the first draft of it produced three sentences of preamble and no question - on the employer side AND the candidate side. Measured 0/4 before the line, 8/8 after. |
| Every employer intake closes by explaining itself | `ticket.BRIEFING_AFTER` | `new_hiring` was the last one without it, and the biggest: 22 questions and then the bare handover line, so the client asked the process, the documents, the timeline and the charges in four consecutive messages. Keyed on `start_timeline`, the last REQUIRED field - everything after it is optional, and an optional field a client declines is never filled. Adding the entry is also what REMOVES the opening overview, so no employer intake briefs at the start any more. |
| ...and the closing briefing is cost-GUARDED, not just cost-instructed | the completion `_write` (`withhold_cost=`) | It was the only `_write` call in the collector with no cost guard on it, and it is the one message that talks about price by construction - `SERVICE_BRIEFING_NOTE` requires a cost section. Four services in `COST_WITHHELD_SERVICES` now brief at the end, so four closing messages were relying on the prompt alone for a rule the agency gave by name on 2026-09-04. The same "wired into two paths and never the third" shape as `blocked_topic_responder` on 2026-09-10. |
| ...and a briefing swapped for the deferral is LOST, not delivered | `briefing_lost` | Marked given it would never be retried, and the client reads a sentence about the price and nothing about the process - the 2026-09-08 defect, in the branch added the same day as the guard above it. |
| ...and it asks for its own clock by name | `rag_retriever.BRIEFING_QUERY_BY_SERVICE` | Measured: under the general briefing query NO timing row came back for `new_hiring` - not in the top 10 and not in the top 18 - so the closing message had no lead time to give. Naming the clock ("from signing to her first day") puts all three timing rows in the set and lifts the whole set from 0.42-0.52 to 0.61-0.70. It deliberately drops "how much does it cost", which matches `_PRICE_QUESTION` and would drop the service filter (2026-09-10). |
| An answer to one question does not rewrite a DIFFERENT field that is already answered | `info_collector._ASKS_FOR_CARE` | *"In my family there are 8 peoples ... and 1 is elderly care"* - an answer to "who lives in your household" - rewrote `requirement` from *"childcare"* to *"childcare, eldercare"*. The two care-type guards beside it only run while a field has NEVER been asked, on the principle that once asked their answer is their answer; this is the case neither covers. A client who actually asks for the care still changes it. |
| ...so the workload warning cannot fire on a care type nobody asked for | the same rule | Measured: `_heavy_workload` fires on the rewritten value and does NOT fire on the one he gave. He was told one helper could not manage his household because of a service he never asked for, corrected it, and the advice stood - it is said once and never revisited. |
| A client who has asked for an experienced helper is not then offered a first-timer | `info_collector._already_wants_experience` | *"she should be 4+ year experienced"* → *"Are you open to a first-timer...?"* → *"yes i am open for first timer"*, and the ticket carried both for a consultant to ring about. The question is not dropped - where the experience was got is a real question nothing else asks - only the half already answered. `\d+ years OLD` is excluded by a lookahead: an age answer is not four decades of experience. |
| The closing briefing gives the SPAN or nothing, and never defers the timing to a person | `SERVICE_BRIEFING_NOTE` ("THE TIMING LINE IS A SPAN OR IT IS NOTHING") | Measured on new hiring's new briefing: 3 runs of 4 gave "approximately 4 to 6 weeks" and the fourth wrote *"The timeline will be confirmed by our agent based on your requirements and selected helper"* - the "it depends" sentence the agency had removed from the OPENING overview on 2026-09-17, arriving at the other end of the flow, because the rule lived only in that note and `new_hiring` no longer gets one. A record saying there is no single answer is our filing explaining why the question is hard, sitting beside a row that answers it. 9 runs of 10 after. |
| ...while the COST may still be deferred where we hold none | the paragraph beside it | Or the rule swallows the fee deferral this same note asks for everywhere else. Verified live on a MYANMAR passport renewal, which has no fee on record: the timing is given and *"Our agent will confirm the exact fee for her embassy"* survives. |
| A hire has ONE lead time | `load_service_notes.TEXT_REPLACEMENTS` | The knowledge base stated **2-3, 3-4, 3-6, 3-8, 4-8 and 6-8 weeks** for a hire, five reachable under `new_hiring` and three in the SAME retrieved set, so the model quoted whichever. The agency gives one: about 4 to 6 weeks from signing overseas, 1 to 2 weeks from the interview for a transfer. The per-nationality spans are REMOVED rather than replaced - we hold no lead time per nationality, which is the call the 2026-09-17 salary sweep made in the same sentence. |
| A question about US is a question | `info_collector._ASKS_SOMETHING` (the how-you-know family) | *"how you know for what service i need helper"*, *"why you are asking about my helper name"*, *"who said i want to hire"* - none carries a question mark, none matched anything else, so `ANSWER_THEN_ASK` never fired and the collector simply asked its next field. `_VALUE_IS_QUESTION` read four of them as questions and threw the VALUE away, so the client's question was discarded AND unanswered in the same turn — the exact mismatch the note above that pattern exists to prevent. |
| ...and it is answered from their own words, never from the service list | `ANSWER_THEN_ASK_INSTRUCTION` | *"We help with new hiring, direct hiring, replacement, transfer, Work Permit renewal, home leave arrangement and passport renewal. Which service do you need?"* — a menu in reply to "how do you know" reads as though we are still guessing. The answer is *"You said you need a helper, so I took that as hiring - tell me if it is something else."* |
| ...and never by taking the reading back | the same note | It was a reasonable reading and they asked how we knew, not for it to be withdrawn. Disowning it leaves them with no service, no question to answer and an apology nobody asked for - §9.19, reported a second time and therefore acted on rather than guessed at. |
| The seven services are the EMPLOYER's side of the desk, and the prompt says so | `system.IDENTITY` | A job seeker reading them finds nothing she is the client for - and registering helpers is a built flow with 15 fields, its own closing briefing and its own lead table. Live before: a helper asking what we do got *"I'll confirm the suitable options with our team and come back to you."* After: *"We register helpers looking for work and match them with employers."* |
| A question that names its own options names ALL of them | `home_type` (and `languages`, `nationality`) | "Option of asking landed property is missing" — it was in the options and never in the question, so `_field_guidance` picked two as examples and a client in a landed house was never shown their own. The room counts went so the list could be read out without brackets (2026-09-10), and `home_type` left `_DIGITS_ON_PURPOSE` with them. |
| The household question asks who lives there, not just how many | `SERVICE_FIELDS[...]["household"]` | Six people is two adults and four children, or four adults and two elderly parents — different jobs. `children_detail` and `elderly_detail` are both GATED on `requirement`, so an elderly parent in a childcare-only household was never asked about at all. |
| More work than one helper can carry is said once, before moving on | `info_collector._heavy_workload` + `state.flagged_once` + `smoke_nodes.py` | BOTH halves required — more than one kind of work AND a large household, by headcount or home size. A big family with one clear job is an ordinary placement, and telling that client their job is too big talks them out of a hire, so it fails towards silence. Advice, never a refusal, and no figure: a number gets the reply binned and they lose the advice with it. Recorded only when the reply was not the bare fallback (2026-09-08 `briefing_lost`). |
| A guard may not flatten the reply it is cleaning | `guards.strip_handover_talk` | It re-joined on `" "`, so a seven-step process answer came back as "1. Consultation … 2. 3. Interview …" — the same defect `clamp_reply` had until 2026-09-08, on the same replies. Line structure survives, and a step stripped to a bare "2." is dropped whole. |
| Home leave closes by telling them to book the ticket | `BRIEFING_AFTER["home_leave"]` + `templates.HOME_LEAVE_TICKET_NOTE` + `smoke_nodes.py` | It had no `BRIEFING_AFTER` entry, so it closed on the bare handover line and the client had to ask *"how long will the documents take before i can buy the air ticket?"* to learn it. The answer was right; the question should not have been theirs. Confirmed dates are what let the assigned agent submit the embassy paperwork immediately. |
| ...and the itinerary is a document for PH and only a date confirmation for ID | `HOME_LEAVE_TICKET_NOTE` | The records list the ticket itinerary among a **Filipino** helper's embassy documents and do not list it for an Indonesian one. Asking an ID employer for it as a required document contradicts the document list three lines above it in the same message. `FEE_BY_NATIONALITY`'s rule applied to a document instead of a price. |
| A briefing is keyed on a field its own flow collects | `selfcheck_flows.py` | Keyed on anything else it can never come due, and the flow closes on the handover line with nothing — silently, because a briefing that never happens looks exactly like one working quietly. Derived over `BRIEFING_AFTER`, not a list of three. |
| Naming the other channel is not a refusal of this one | `ticket._WANTS_EMAIL` | `excludes` is checked FIRST and held the names of the ALTERNATIVE — so every way of saying "both" closed the email gate, including the ones saying "email" outright. "both email and whatsapp" was closed. Those excludes were never needed: an answer naming only WhatsApp matches nothing, and a gate with no match is closed already. `excludes` now holds what it is for — a negation that contains the match word ("no email"), the same shape as "no, I don't have pets" containing "have". |
| ...and the question offers "both", so nobody has to volunteer it | `_UPDATE_CHANNEL` | An either/or question hides the third real answer. Three options named literally, which is what puts `_field_guidance` on its "name them all" branch. |
| A numbered step may state how long OUR OWN service takes | `guards._CONTACT_PROMISE` | "you receive 3 to 5 matched profiles within 48 hours" — the agency's own published turnaround, in the records and passed by `ungrounded_figures` — was deleted as an invented callback time. Inside a step the TIME half fires only when the step also promises somebody will contact them, so "a live agent will call you within 2 hours" still goes. Prose is untouched. |

| Only the one direct-hire answer that changes the route is asked for | `helper_transfer_case` + `selfcheck_flows.py` | `helper_location` asked where she is and `employment_status` whether she is working - four answers between them and only one that changes anything: on a Work Permit here under another employer is a transfer case, everything else is a standard placement. One yes/no, and no `options`, so `_field_guidance` has nothing to invite "or somewhere else" with. |
| Personal contact details are not asked before the client has been told anything | `direct_hiring` field order + `selfcheck_flows.py` | The helper's number was question THREE and was answered *"I'm not comfortable to provide this information now"*. Now after her nationality and the route question, and optional, so a client who still declines is not blocked. Asserted as a POSITION against the other fields, not as an index. |
| A salary band below the floor for that nationality is never offered | `info_collector._SALARY_FLOOR_BY_NATIONALITY` + `_effective_options` | A Filipino helper cannot be placed below S$650, and the question offered *"such as SGD 500-600 or SGD 600-700?"* - a budget no placement could be made at. The Philippines only: `FEE_BY_NATIONALITY`'s rule applied to a salary. A band that straddles the floor is rewritten to start at it rather than dropped, so the cheapest option is not overstated. |
| ...and the band the question offers is the band the guard grounds on | `grounded_options=_effective_options(...)` | One function, two readers. If they disagree the model is told to offer S$650 and then binned by `ungrounded_figures` for offering it, and the client gets the bare fallback question - the 2026-09-09 (D) defect, which is invisible because a guard falling back to a correct question looks like nothing going wrong. The only check that catches it reads the REPLY. |
| Every long intake explains itself at one end or the other | `_OVERVIEW_AT_START` + `selfcheck_flows.py` | `new_hiring` (25 questions) and `direct_hiring` explained themselves at neither end. Derived over the employer services, so a flow added tomorrow makes that choice deliberately; `replacement` and `transfer_employer` are the two that still do not, recorded as a decision. |
| ...and a 25-question hire is not called "a short, well-defined job we handle end to end" | the per-service opening clause | True of a permit renewal, false of a first-time hire. `_SMALL_TICKET_SERVICES` and `_OVERVIEW_AT_START` are kept apart for that one sentence. |
| A record saying the timing DEPENDS on something is not a lead time | the overview note | New hiring's own row says *"There is no single answer, because it turns on your requirements and on which helper you choose"*, and the model paraphrased it back as *"the exact timeline will be confirmed once we know more"* - a sentence that costs the client a line and tells them what they already assumed. It also may not remark on what our records contain. |
| A work permit renewal establishes whose helper she is — and it is READ, never asked | `renewal`/`replacement` + `info_collector._known_fields` | The service is not limited to helpers we placed, so the ticket has to say which it is. This row used to end *"which no record answers"*, and that was only ever true of a POSITIVE count: **a zero is the answer**, because we cannot have placed this helper with an employer we have never placed anyone with. Agency, 2026-09-17, having watched it asked live: *"if the user is new it means the work permit is not from Ming Hwee, then why this question come"*. The same reading `first_time_hire` has taken since 2026-09-04, with the same accepted cost in the same words — *"no placement on record"* is a statement about our RECORDS, not about the client. The `Field` is still the SAME object `replacement` asks (§9.8); its question is now dead text kept as the fallback. |
| ...and the one case we genuinely cannot answer reports what we hold instead of guessing | the third branch of the fill | `get_placed_helper` returns nothing unless there is exactly ONE live placement naming a candidate, and live only 2 of 6 rows did — so an employer with four placements is real. Claiming her puts a guess on a ticket, which is the failure that function was made cautious to avoid; asking is the question the agency has just had removed. The consultant has her name on the same ticket and the placement list one click away. |
| ...and the client's own words beat the fill | `extracted = {**known, **extracted}` | The record fill goes in UNDER the extraction, so *"no she is hired from somewhere else"* corrects us and is what reaches the ticket. Reversed, a client correcting our records is filed with our guess — worse than the question ever was. Asserted by RUNNING the collector, because the merge order is one character wide. |
| ...and no branch of it carries a figure | the three values | They reach the prompt as `collected_info`, which is grounding for `ungrounded_figures` — so a count in here is a number the model may quote back at the client (2026-09-09 D). `first_time_hire` says *"2 placements on record"* and gets away with it; this one does not try. |
| Direct hire does not say "paperwork" | `_COLLECTION_PURPOSE` + the direct-hire documents row | Agency instruction, and scoped to direct hire only - the other services keep the word, because rewriting rows nobody objected to is how a correction turns into a rewrite. |

| Religion is asked IN PLACE OF the pork/beef question, on both sides | `helper_religion` / `religion` + `_MATCHED_PAIRS` | The agency's decision, taken after the trade was put to them: *"in place of this ... ask the religion question because that is priority."* The pork/beef pair was the only place a placement's dietary constraint was captured on both sides of the desk, and it is gone from the QUESTIONS **and** from the `cooking` OPTIONS - `_field_guidance` reads options into the spoken question, so leaving "no pork" in the list would have half-asked the question that was just removed. `halal kitchen` and `vegetarian` stay: those describe the client's own kitchen. |
| ...and the employer's list is the helper's list plus "no preference" | `ticket._RELIGIONS` | One tuple, two lists, derived rather than typed twice (§9.8). The second pairing whose halves cannot literally share one, after `preferred_nationality` - "no preference" is an answer to his question and not a thing she can BE. Asserted as that exact difference rather than skipped as an exception, so a religion added to one side and not the other still fails. |
| A question only one answer can fit is not offered "or more than one" | `Field.multiple_answers` | Live 2026-09-17: *"may I know your religion, such as Muslim, Christian, Catholic, Hindu, Buddhist, another faith, **or more than one**"*. That clause is `_field_guidance` doing as it is told, and it is right for `languages` and `requirement`. Deliberately **not** `options_are_exhaustive`, which is still only ever her country: a helper whose faith is not one of the five still has to be able to give it. The employer's half keeps multiple - "Muslim or Christian is fine" is a real preference. |

| The WhatsApp profile name is never used as the client's name, on ANY turn | `system._contact_block` | It was suppressed inside `info_collector`, gated on `service_type in NAME_FROM_RECORD_ONLY` — and a GREETING turn has no service and never reaches that node. Live 2026-09-17: *"Hi Vaidik, I'm Claire"* to a number we hold no name for, then *"May I know your name?"* two messages later. Moved to the one place the name ENTERS the prompt, so every node gets the same answer instead of each having to remember. The label is not printed as a fallback and not mentioned in order to forbid it — §8's rule for the branches that did not exist. |

| Passport renewal is a HELPER's service, and a client asking about their own is told so | `info_collector._asks_about_own_passport` + `OWN_PASSPORT_NOTE` | All 21 `passport_renewal` rows and all four questions are about her — but none of that was a TEST, so when a client said *"There isn't any helper here"* the model simply reworded the questions and produced a closing briefing quoting **$450**, **3 working days** and asking for *"a copy of your NRIC"* AND *"a copy of your Work Permit"*. Answered, never handed over — the same reasoning as the unplaceable-nationality refusal. |
| ...and the records are STRIPPED from that turn, not just forbidden | the branch passes `rag_context=""` to `_write` | `ungrounded_figures` grounds on the retrieved set, which on that turn really does hold $450 — so the prompt rule alone would have been the only thing standing between a client and a price for a service we do not sell them. With the records blanked, any figure the model produces is ungrounded and takes the whole reply with it. `FEE_BY_NATIONALITY`'s lesson pointed at a person instead of a country. |
| ...and "my passport" is read as the CLIENT's own only once we already hold a helper's name | `_MY_PASSPORT` + the `helper_name` test | *"Also I want to renew my passport also"* cannot mean hers once she is named, and a named helper is positive evidence that the sender is the employer — so that one goes straight to the refusal with no nationality test. With no helper named it is the opposite reading (below), which is the 2026-09-19 correction. |

| A passport renewal is for a HELPER's passport, and she may be the one asking | `info_collector._whose_passport` | The 2026-09-17 branch refused her: *"Ming Hwee handles passport renewal for domestic helpers only, not clients' own passports"*, to a helper renewing her own. Agency, 2026-09-19: the service is open to whoever approaches, "since the passport being renewed will always be the helper's passport". |
| "my passport", with no helper named, IS the sender's | `_whose_passport`, decided on the message that says it | The first answer to this was a disambiguating question and the agency removed it the same day: *"the intent is clear naa, it means the user is helper ... this question does not make any sense."* It was buying a certainty the nationality question already gives for free, at the price of a question put to every helper who asks us plainly. Decided on the OPENING message, so the helper-name question is never queued - a decision that waits for her name arrives one question too late. |
| ...and a denial beats the word "helper" inside it | `_OWN_PASSPORT_EXPLICIT` before `_HELPER_WORD`, in the decision AND in the release | *"i dont have any helper"* names a helper in order to say there is not one; *"i am a helper"* is the sentence only she writes. Read helper-word-first, either one reads as "my helper's" - the opposite of what she said - and once the answer is settled either one would silently undo it. |
| The refusal fires on the nationality, not on a guess about who is asking | `nationality_code` in the refusal condition | We renew through the Philippine, Indonesian and Myanmar embassies and nowhere else, so a passport from anywhere else is not a domestic helper's. That is the one test that separates a Singaporean employer from a Filipino helper, because the two write the same sentence. It costs the 2026-09-17 case one extra turn and buys back a client we were turning away. **It is also what let the disambiguating question go on 2026-09-19** - with the evidence test underneath, the question was asking for a certainty that arrives anyway. |
| Her document list says whose documents they are | `HELPER_PASSPORT_BRIEFING_NOTE` | All 21 rows are written to the employer, so "a copy of your NRIC" in them means HIS. Sent to her unchanged it asks a Work Permit holder for an NRIC - the 2026-09-17 contradiction arriving from the opposite direction. Her list reads "a copy of your employer's NRIC". Same timing, same fee, same steps: the agency asked for "process, documents, timeline, fees accordingly". |
| The person who picks the case up has ONE name, and it is "our agent" | `SERVICE_BRIEFING_NOTE` + `TEXT_REPLACEMENTS` | The closing briefing deferred the cost to "a consultant" four lines above closing with "a live agent will connect with you shortly" - one message, two names, one person. The agency asked for the word by name on 2026-09-19. Swept over the ROWS rather than listed, so a row written tomorrow that reaches for the old word fails by name. |
| ...and the two guards keyed on the old word were changed with it | `guards._CONTACT_PROMISE` + `info_collector._ANNOUNCES_HANDOVER` | Neither is about vocabulary: one decides whether a time inside a numbered step is a callback nobody promised, the other whether a closing briefing announced the handover at all. A rename that left them behind would have switched both off silently. Both accept the old word too, for a row or a reply that has not caught up. |
| A timeline we hold only a floor for is stated as a floor | the three Indonesian passport rows | "Approximately 3 working days" was the only one of the three nationalities claiming a hard number with nothing about the wait in front of it - PH says 6 to 8 weeks, MM says outright that the appointment slot is the unpredictable part. The agency tested it and said it "may take more than 3 working days". They gave no replacement span, so none is invented: it says more than 3 working days and defers the rest. |
| A direct hire explains itself at the END, with the cost and the timeline beside the process | `ticket.BRIEFING_AFTER["direct_hiring"]` | It arrived welded onto question two instead - "Thanks, john. Direct hire involves processing the MOM application, documents, insurance and bond, and getting the helper here and settled; may I know the full name of the helper you would like to hire?" Adding the entry is also what REMOVES the opening overview, so this is one change and not two. Keyed on `helper_availability`, the last REQUIRED field: the three after it are optional, and keying on one of those loses the briefing whenever a client declines it. |
| A question about WHEN is not answered by a sentence about WHERE | `info_collector._ASKS_WHEN` + `_echoes_another_answer` | "No she is on Myanmar right Now" filled `helper_availability` with "Myanmar right now", so the start date was never asked and the ticket carried a country. The test is an ECHO of another answer we hold, not "does this state a time" - the value genuinely contains one, and it is attached to the country. Derived over the QUESTION, so all eight when-fields across the services are covered and not just the one reported. |
| ...and the name of the service they asked for answers none of its own questions | `info_collector._restates_the_service` | "i want to do direct hire" filled `helper_transfer_case` - the ONE question that decides the route - with the value "direct hire", 4 runs of 4. Scoped to the service IN HAND, because `current_helper_exit` offers "going home" (which reads as `home_leave`) and `transfer_direction`'s junk value reads as `transfer`, not `transfer_employer`. |
| A send that may already have been delivered is never sent again | `whapi.client._post` (`_SAFE_TO_RESEND`) | It retried on any httpx error and any 5xx - and a ReadTimeout or a 502 means the request was WRITTEN and the response was lost. Whapi has no idempotency key, so the second POST is a second WhatsApp message, under a new id we then do not recognise as ours. The cost of the retry is not a duplicate, it is the row below. |
| ...and our own words coming back are never a human agent | `message.echoes_our_own_send` + `handle_outbound` | The duplicate arrived as a from_me webhook whose id `was_sent_by_bot` had never heard of, so the bot stood down for an agent who was never there - permanently, on a live thread, with the client's next question unanswered and the row on the database reading `sent_by='agent'`. Marked BEFORE the request goes out, because the echo can beat our own insert by 1.9 seconds. |
| An employer who says which kind of transfer he means is not asked which kind of transfer he means | `info_collector._settled_transfer_direction` + `_TAKES_ON_A_TRANSFER` / `_RELEASES_THEIR_OWN` | The fix §9.12 named and did not take. The extractor keeps returning the bare word "transfer", which opens neither gate, so `_undecidable_gate_keys` re-asks - correctly, and at a client who answered in his first four words. Read off his own words instead, and applied AFTER the extraction because `known` loses to it by design. The two patterns are not mirror images: a release carries a possessive ("transfer MY helper"), taking one on does not ("a transfer helper"). |
| ...and an undecidable value never overwrites a settled one | the `previous` branch of the same function | Found by REPLAYING the transcript, not by reading the code. `collected = {**previous, **extracted}`, so the same junk word handed back on a LATER turn wipes a direction already settled and the question comes back. A real correction decides something, opens the other gate, and still wins. |
| "i want transfer helper" is an employer asking for one, not a helper asking for herself | `intent_classifier._HELPER_SPEAKING` lookahead | It matched "i want transfer" and read the sender as the HELPER, so turn one ran the candidate flow and asked for her name; the switch to `transfer_employer` a turn later then wiped the collection. Swept as a SET in both directions - six employer phrasings and six of hers - because the cost is symmetrical. |
| The household question does not ask again about the children it has just been told about | `info_collector._care_details_already_told` | "i have 4 childrens" -> "how many people live in your household, and who are they, such as adults, elderly parents or children?" -> "AS I TOLD THEN WHY ASKED ME AGAIN". Derived from the fields gated on `requirement`, and it NAMES the rule it overrides - the general "ask for everything the question asks for" beat it otherwise (2026-09-07). |
| The cooking question asks IF she will cook, not only which kind | `cooking`'s question | Reworded and deliberately NOT gated on `requirement`: a gate there makes `_gates_are_exhaustive` true for that field - measured - which switches `_undecidable_gate_keys` on and reinstates the 2026-09-08 blank-and-re-ask defect. |
| A withheld price is said as what WE will do, never as a gap in our files | `SERVICE_BRIEFING_NOTE` item 2 | "The transfer fee is not stated in our records" went out live: it tells the client about our filing and reads as though we do not know our own prices. |
| ...and a deferred fee is "based on your requirements", never "for your situation" | `SERVICE_BRIEFING_NOTE` item 2, `FEE_HANDOVER_INSTRUCTION`, prompt rule 5 | The agency, 2026-09-23: *"sounds ominous/abit attacked"*. It was the briefing's own example sentence, copied verbatim - so the example is what changed, and the self-check asserts no fee instruction carries the old phrase to copy. |
| A question already answered is not asked again, even cut down | `guards.reasks_previous` + `info_collector` (`closed_note`, `previous_answered`) | Live, conversation 1687: the house rule was filed, the collector was asking how they heard about us, and the model sent *"Any other house rules or preferences I should note?"* - 1 run in 26 on the live state. `near_duplicate` compares whole messages and missed it. The retry that fires on it is told the previous question was ANSWERED; it used to say "NOT answered" in every case, which instructs the very re-ask. |
| A helper who has run away is a missing-helper report, never the 999 script | `intent_classifier._MISSING_HELPER` + `ticket.MISSING_HELPER` + `info_collector.MISSING_HELPER_NOTE` | "run away" and "police report" were in `ASSAULT_PATTERNS`, which force-escalates WITHOUT verification, so *"my helper has run away"* got *"call the police on 999 if anyone is in immediate danger"* (conversation 1687). Both now sit in the LLM-verified `HARM_SIGNALS`; a helper describing violence still hits the keyword net. The flow gives the first steps from the records, then asks the four things an agent needs; high priority, filed under `dispute_salary` with the true key in `captured_info`. |
| A reporting deadline is not a promised callback time | `guards._REPORTING_DEADLINE` in `strip_handover_talk` | *"report it to the police and MOM within 24 hours"* was deleted as a promised time, leaving the runaway report with nothing but a name question. A sentence about a report to the police or MOM keeps its time unless it also promises contact or names a colleague. |
| A greeting is greeted back even with a topic parked | `blocked_topic_responder` (`greeting_only` first) | *"Hi 👋"* the morning after a handover got *"This one is with a live agent ... anything else?"* - "which one?", said the agency. `greeting_only` also now ignores an emoji left after the greeting; *"hello??"* still gets the are-you-there reply. |
| Retrieval reads the shelf of the flow the collector will run | `rag_retriever._retrieval_audience` (via `resolve_service`) | The classifier hands retrieval the BARE `transfer`, a candidate key, so every employer transfer question searched the HELPER's rows and the $1,688 row (0.821 on the right shelf) never came back - §9.30's EX1/EX5 and the "packages fee" screenshot. An employer-only flow also reads the employer's rows while the contact is still unknown. |
| A nationality named in the message is the one the turn is about | `lead.nationality_named_in` + `nationality_in_play(collected, message)` | Word-bounded and only when exactly one is named. A Myanmar home leave on file filtered out the Filipino fee row the client was asking about. |
| A price question is searched as a price however it was labelled | `rag_retriever._search_query` (`asks_about_price`) + "package" in `_PRICE_QUESTION` | *"transfer package and policy"* classified `transfer`, was tagged "(transfer)" alone, and came back with the helper's journey rows. |
| The transfer question offers all three ways in | `SERVICE_FIELDS["transfer_employer"]["transfer_direction"]` | Taking one on, releasing theirs, returning her to us - each written into the question word for word so `_field_guidance` names them all. Live, a two-option question was paraphrased into two versions of "release". |
| The client is never told what our records lack, nor how to treat their helper | prompt rules 3a / 3b | *"not listed in our records"* went out on three different paths; *"please speak with her calmly and avoid any threats or punishment"* accused a client of nothing they had said. |
| A passport that runs out before the renewal could finish is said out loud | `info_collector._expires_before_we_finish` + `EXPIRING_SOON_NOTE` | Live: *"in 5 days"* answered with *"It takes approximately 6 to 8 weeks"*, the two figures one line apart and nothing connecting them — 2 runs out of 2. `passport_expiry` had been collected since the flow was written and put on the ticket; **nothing ever read it.** Coarse on purpose and fails towards SILENCE: "next March", "when the contract ends" and a formatted date all return None, because guessing at a date and then calling somebody's passport urgent is worse than the omission. 60 days, which covers the slowest route we hold — a per-nationality table would be a second copy of lead times that live in the knowledge base (§9.8). |
| The pricing rules have ONE reader, and a bad table can never widen or empty them | `app/services/kb_rules.py` + `cb_kb_rules` | `FEE_STATED_SERVICES`, `COST_WITHHELD_SERVICES`, `FEE_BY_NATIONALITY` and the salary floor moved out of four files into one table, so the KB Admin UI can change a price policy without a deploy. Callers read a validated in-memory snapshot and never the database. An empty, half-read or invalid table is REFUSED whole and the last good set stays in force, else the code defaults — "withhold everything" would also switch off the retrieval filter that keeps $695 out of a $450 passport renewal. `fee_enquiry` is withheld and locked in the table itself; `transfer`/`transfer_employer` are one switch, enforced by a commit-time trigger. |
| kb-admin writes a Q&A entry only through five database functions | `scripts/sql/kb_admin_004` + `kb_admin_005` + `kb-admin/scripts/selfcheck.mjs` | `kb_admin_editor` has no table privilege; the functions (owned by NOLOGIN `kb_admin_fn_owner`) check the person's role, 1200 chars, NRIC, approval, stale drafts and the canary, and write `cb_kb_audit`. Their UPDATE policy is limited to `chunk_type = 'qa_pair'`. Proved on TEST in one rolled-back transaction, and `007` re-checks these five functions' grants wherever it runs. **007 covers the Phase 2 functions only** and cannot see column-level grants; `kb_admin_012_grants_checks` is the full check (all 16 editor functions, the column-level surface). |
| A Q&A entry added in kb-admin is invisible to the bot until an approver publishes it | `scripts/sql/kb_admin_008` (`kb_admin_create_entry`) + its INSERT policy | The new row is inserted switched off, with no embedding and NO question/answer/content - the text lives in a version-2 draft over a version-1 baseline of the empty row. That is what lets the unchanged `kb_admin_publish` work: it sees the text change, demands a vector (KB005), and switching on needs an approver. The owner's INSERT is ten columns (never question, answer, content or embedding) and RLS admits only an inactive, text-less `qa_pair` from `Ming Hwee KB Admin` tagged `managed_by: ui`. kb-admin hides "Switch on" on such an entry. `007`'s INSERT check uses `has_table_privilege`, which does not see column grants; `008` checks the exact surface itself. |
| A document version reaches the live table only through an approver's publish, and never touches a Q&A row | `scripts/sql/kb_admin_009`-`011` (`kb_admin_doc_*`, owned by NOLOGIN `kb_admin_doc_owner`) | Upload, stage and edit write only the four new tables, which the bot never reads (012 proves a staged chunk with a perfect-match vector is invisible to `cb_match_knowledge_base_updated`). Publish needs an approver, a recorded impact check whose batch hash still matches, and every vector from the canary's model. It inserts the chunks as `document_chunk` (the live CHECK has no `passage`) or `table_unit`, and switches off - never deletes - every other active `document_chunk`/`table_unit` row of the same `source_document`, imported ones included, stamping them `managed_by: ui`. RLS limits the owner to `document_chunk`/`table_unit` rows: it can never update or insert a `qa_pair`, nor insert under 'Ming Hwee Service Notes' or 'Ming Hwee KB Admin'; it UPDATEs only `is_active` and `metadata`, and never DELETEs. `source_name` IS the live `source_document` string. Upload refuses the bot's internal sources (`rag._INTERNAL_SOURCES`, mirrored in SQL). |
| A document publish never strands the imported version, and the impact check ranks as the bot does | `kb_admin_014` (`kb_admin__doc_record_baseline`, `kb_admin_match_live`) + `kb-admin/lib/retrieval.ts` + `scripts/check_rerank_parity.py` | The first publish over an imported document records its live rows (in no batch) as a superseded baseline batch - same ids, text and vectors - so the unchanged `kb_admin_doc_restore` can switch them back on; afterwards only `is_active`, `metadata` (managed_by ui, restored_by_batch) and `updated_at` differ. "Now" in the impact check is the bot's exact live search, and the TS port of `_drop_non_evidence` / `_drop_internal` / `_enforce_row_floor` / `_rerank` must match Python exactly (5,000 generated cases). Chunks are embedded as `section_heading + "\n" + content`. 009-014 are on TEST and production (2026-10-05). |
| The loader never overwrites the KB Admin UI | `load_service_notes._ui_owned` + `metadata.managed_by` | Every row is `loader` or `ui`. All four write paths (ROWS, UPDATES, TEXT_REPLACEMENTS, RETIRED) skip and report a `ui` row — without it the first loader run after the UI went live would silently undo the client's edits, because three of the four find their targets by searching. Proved by RUNNING the loader against a stub DB holding one, in `selfcheck_kb_prep.py`. |
| Nobody without the preview key learns anything from the preview route | `main.create_app` + `admin.require_preview_key` + `selfcheck_kb_prep.py` | No secret: the route is not registered (404, absent from the schema). With one, the key is a route dependency and the body is NOT a declared parameter - FastAPI decodes a declared body before dependencies, so malformed JSON answered 422 to anyone. 422 is now only ever seen by a key holder. Rate-limited, one at a time, 32 KB cap. Proved over HTTP, eight faults injected, eight red. |
| "typing..." is shown only where a reply is coming, and never outlives the turn | `app/whapi/typing.py` + `webhook` (`handle_inbound` start, stop after send and in `process_batch`'s `finally`) | Started only past every gate, and not for a message `needs_no_reply` would leave unanswered or a chat with a parked topic. A late start (the turn finished while it was still deciding) is refused, so it cannot reappear after the reply. Best effort throughout: a presence call never delays or fails a turn. |
| A client who has finished does not wait the full debounce | `webhook.debounce_delay` / `looks_complete` + `MessageDebouncer(delay_for=)` | "?", 6+ words or a transcribed voice note -> `DEBOUNCE_SHORT_SECONDS`; a greeting, a fragment or bare media -> `DEBOUNCE_SECONDS`. The newest message decides and every message restarts the timer, so "hi" / "I need" / a full sentence is still one reply. A short answer to our own question ("Filipino") is complete too, unless it is a greeting or trails off. |
| A stuck LLM call is cut, retried once, and never retried a third time | `llm.LLM_TIMEOUTS` + `_invoke_with_timeout` | Limits several times the measured p90 per purpose; the client's own retries are off under them; a 400-class error is not retried. |
| Every handover tells the client its ticket reference, as the agency's sentence after the one it already has | `app/graph/reference.py` (`add_reference`, `REFERENCE_AS_SENTENCE`) from `handover_executor` + `blocked_topic_responder` | The reply is written before the ticket exists, so the number is added afterwards, after the sentence with "...to our team", else the live-agent sentence, else one naming our agent (in English or the reply's language); a reply with no such sentence is left alone. Step 2e: "Your reference number is CB-2026-NNNN. Please quote it whenever you ask about this request." the first time, "Your reference number is CB-2026-NNNN." once our earlier messages carry it, in the reply's language (`language.reply_language`, dominant script, else function words; the translations are unverified). Added after the clamp, which nothing re-runs. A message folded into an open ticket shows THAT ticket's number. Not on the safety reply (`SAFETY_REPLY_SHOWS_REFERENCE`, waiting on the agency). `ungrounded_figures` strips `guards.TICKET_REFERENCE` before reading figures. |
| Every reply on a parked topic that mentions the agent carries that topic's reference | `blocked_topic_responder` (applied once at the node's exit, `REFERENCE_ON_EVERY_PARKED_REPLY`) + the sweep in `smoke_nodes._run_case` | Step 2b: the first chase after a handover went down the model-written holding line with no reference, while the canned chase had one. Not on `NEW_SERVICE_HANDOVER`: that raises a new ticket, which handover_executor numbers. |
| A detail about a topic whose ticket is open stays on that topic | `intent_classifier.states_a_detail` + `DETAIL_STAYS_ON_PARKED_TOPIC`; the responder does not chase it | "also please note she prefers to fly on a weekend" was read as `home_leave` and opened a new intake beside open renewal CB-2026-0033. Naming another service, asking for something (anyone's want/need) or asking a question still switches; "please note"/"fyi" make it a detail even with a want in it. |
| An update request on a parked topic gets the status, never "Noted" | `intent_classifier.asks_for_an_update` (`CHASE_BEFORE_NOTE`), read by `states_a_detail`, `adds_information`, `answers_our_question` and the responder's repeat path | "ok can you tell me any updates on this" was filed as a detail (live 3766, CB-2026-0033): `any\s+update\b` misses the plural and `_ASKS_US` is anchored at the start, which "ok" defeats. With or without "?". A real detail ("she prefers window seat") is still noted. |
| A helper named earlier in the conversation is confirmed, not asked for again, after a switch | `info_collector.helpers_named_in` / `known_helpers_for` + `state.helpers_named` (`REMEMBER_NAMED_HELPERS`) | `helper_name` is dropped on a switch (rightly) and the webhook's ticket helpers are read only for a known employer. Never the client's own name (her own home leave or passport). |
| A closing briefing is built from the briefing's own records, however many answers arrived at once | `info_collector` (`BRIEFING_FETCHES_ITS_OWN_RECORDS`) -> `rag_retriever.briefing_records` | The retriever runs before the extraction, so a briefing that falls due on THIS turn's answers was written from a search for the client's words. Live 2026-10-13: a renewal answered in one message deferred "the exact fee" where the answer is $695. Only fetched when the briefing was not already due before the turn. |
| "(MDW)" never sits in front of a possessive | `guards.without_tag_before_possessive`, applied once in `graph.run_turn` (and the preview) behind `NO_TAG_BEFORE_POSSESSIVE` | "Devi lal singh (MDW)'s home leave" went out live. The style rule also says so; the code is the guarantee. |
| "As this is your first helper" only when the client said so | `guards.without_assumed_first_helper` in `graph.run_turn` (and the preview) + a style line, behind `FIRST_HELPER_CONDITIONAL` | Our records cannot show it: "first time with us - no placement on record" is about OUR file. Said as a condition ("If this is your first helper, ..."); left as written where the client's own lines say first helper / first time hiring / never had a helper. Measured in Step 5 Batch B: the model wrote it in 2 of 3 replies before, 1 draft in 4 after and 0 replies. |
| A known helper is named once, inside the question that confirms her | `info_collector.ASK_ONCE_ABOUT_KNOWN_HELPER` (the note) + `guards.one_mention_of_known_helper` (after `_write`) | Never stated and then asked about ("We have Devi on record. Is this for Devi...?"), and never asked twice. Any other sentence naming her is dropped; a reply with no confirmation question is left alone. |
| No cost is "approximate" without a figure, on any service | `guards.without_figureless_approximate` in `graph.run_turn` (and the preview) behind `NO_APPROXIMATE_COST_ANYWHERE` | Step 4b covered the nationality-priced services; this covers direct hire, replacement and the rest. Only a sentence with no digit at all is replaced (with the deferral, or dropped where the reply already defers), so "approximately 2 weeks ... our agent will confirm the cost" stays. |
| A fixed message promises only what happens | `blocked_topic_responder.CHASE_REPLY` / `PROBE_REPLY` (`NO_UNDELIVERED_PROMISES`) | "I am chasing them for you now" and "Let me put together exactly what it covers" promised work nobody does. Now "It is with a live agent, who will connect with you shortly" and "Our agent will take you through exactly what it covers", both with the reference. The old chase wording still counts as the chase already sent. |
| A ticket reference is never issued twice | `ticket.next_ticket_number` -> `cb_next_ticket_number` (`scripts/sql/ticket_number_001_counter.sql`, `TICKET_NUMBER_COUNTER`) | CB-2026-0033 went out three times in one day: the number was the highest ticket still on `cb_tickets` plus one, and reset-ui deletes tickets. A per-year counter in `cb_ticket_counters` only ever goes up, and the UPSERT gives two simultaneous tickets two numbers. 2026 starts after 0099, since numbers issued and deleted cannot be read back. **Applied on production (verified 2026-10-14)**; references start at CB-2026-0100. Where the function is missing, the old path runs, logged as an error. |
| A fee the records state exactly is stated exactly | `guards.state_fixed_fee_plainly` in `graph.run_turn` (and the preview) + prompt rule 5, `style.py`, `FEE_HANDOVER_INSTRUCTION`, `BLOCKED_TOPIC_ANSWER_INSTRUCTION` (`FIXED_FEE_STATED_PLAINLY`) | "Work permit renewal is $695" went out as "The approximate fee is $695" (3 of 3 replays), because rule 5 told the model to call every figure approximate and promise to confirm it. A figure the retrieved records only ever state plainly loses "approximately/about/around" and any clause promising the exact amount. A figure the records qualify (the passport row's "approximately $450", a range, "from", "subject to change") is left alone, and so is a reply that also carries one. Salary, levy and bond sentences are never touched. |
| "Why this much?" is told what the fee covers, never the price again | `guards.asks_why_the_price` / `without_repeated_price` + `blocked_topic_responder.PRICE_PROBE_NOTE` (`WHY_THE_PRICE_EXPLAINED`) | Live, after the renewal closing, "why this much" got the figure back with "the exact amount will be confirmed". On a parked topic with records the model is told to say what the fee covers and not restate the figure; any sentence that only restates a figure we already sent (or promises to confirm the amount) is dropped, and if nothing explaining the fee is left, or there are no records, `PROBE_REPLY` goes out with the reference. Replayed: 6 of 6 explain the coverage. |
| A helper's name typed in capitals or lower case is shown in title case | `guards.tidy_name_case` where `helper_name` is filed (`info_collector`) + `guards.tidy_helper_names_in_reply` in `graph.run_turn` (and the preview) (`TIDY_HELPER_NAME_CASE`) | "DEVI's home leave" went out live. "DEVI"/"devi" -> "Devi", "mary-jane" -> "Mary-Jane"; a mixed-case name ("McDonald", "de Silva") is the client's spelling and stays. In a reply an all-lower copy is only changed when the name is not also an everyday word, so "may I know" survives a helper called May. Helper names only; the client's own name is as typed (§9.24). |
| A home leave for a family matter or an emergency gets one caring line | `guards.with_caring_line` in `graph.run_turn` (and the preview) (`CARING_LINE_FOR_FAMILY_MATTERS`) | "I hope everything is alright at home." before the reply, on the turn the client gives such a reason (family matter, emergency, urgent, sick, hospital, passed away, funeral...), and only when the filed `leave_reason` says so too. Never for a regular home leave, never twice, and not when the reply already says it is sorry to hear. |
| Claire introduces herself once per conversation | `guards.without_reintroduction` in `graph.run_turn` (and the preview) (`NO_REINTRODUCTION`) | Phone test: "How much is a replacement?" got "Hi, I'm Claire..." two minutes after her previous reply. It did not reproduce in 9 replays and the live thread had been cleared, so the cause there is not known. Once a "You:" line is in the transcript, an opening greeting + "I'm Claire" is taken out and the rest of the reply stands. Not when the client asks who or what she is (rule 1). A thread with only our team's lines still gets the introduction. |
| A phone number that is not one is never filed or read back | `guards.looks_like_phone_number` + `info_collector.PHONE_FIELDS` / `PHONE_RECHECK_NOTE` (`VALIDATE_PHONE_NUMBERS`) | "+9612+654+941" was accepted as the employer's number and repeated in the closing. On `employer_contact` and `helper_contact`, an answer with 3+ digits must be 8-15 digits with at most one leading + (spaces, dashes, dots, brackets aside); otherwise it is dropped, the question goes back to the front with the reason, and the number is not repeated. The ask limit still applies, so a second bad number ends as "not provided". |
| A collection-turn reply asks the question it was meant to ask | `info_collector.with_the_question_asked` (`REPLY_ASKS_ITS_QUESTION`) | Batch C item 6. transfer_employer's "I'll ask a few details" asked nothing, and the e2e direct hire asked "Is she already in Singapore?" instead of the name. A reply with no question gets the field's written question; one whose questions share no content word with the field's question, label, key or options has its last question replaced by it. Not on a workload-advice or route-question turn. Replayed 24 real replies: 1 changed (a direct-hire opening that asked nothing), 0 reworded questions touched. |
| No rest day, or too few, is answered with the MOM rule from the KB, once | `info_collector.too_few_rest_days` / `rest_day_rule_record` / `REST_DAY_RULE_NOTE` (`REST_DAY_RULE`) | Batch C item 7. On the turn `rest_day` is answered with none, every day, or fewer than one a week with nothing said about paying for them, the row "Does my helper have to get a day off every week?" is fetched by its own search and the reply acknowledges, states the rule in one sentence from that row only, and asks the next question. The row is grounding for that turn (its date is not an invented figure). If it cannot be found, nothing is said. Never a refusal or a lecture. Replayed 3 of 3 with the rule, 0 of 3 on a weekly day off. |
| "Worked in Singapore before" is experience, not a transfer | `info_collector._EX_SINGAPORE` / `wants_a_transfer_helper` / `NOT_A_TRANSFER_NOTE` (`HIRE_SOURCE_NOT_TRANSFER`) | Batch C item 10, section 9.37. Filed as "Singapore experience", the new-hire closing briefing read it as a transfer: "1 to 2 weeks for a transfer helper" and the $1,428 fee deferred. The value is now filed as "worked in Singapore before (to be hired from overseas)", and unless the client chose the transfer option or said she is in Singapore now, the briefing is told to give the overseas timeline and the new-hire fee, never a transfer's. "not a transfer" is never read as one. |
| A start sooner than the new-hire timeline is said out loud | `info_collector.wants_sooner_than_a_new_hire` / `TIMELINE_MISMATCH_NOTE` (`TIMELINE_MISMATCH`) | Batch C item 8. In the new-hire closing briefing, a `start_timeline` under 4 weeks ("within 2 weeks", "next week") or "ASAP" gets one sentence after the timing line saying it is sooner than the overseas timeline, and that a transfer helper already in Singapore is usually faster - with the transfer timeline only if the records state one. No promised date. Not when she is a transfer already. |
| A conditional fee only when the client stated the condition | `guards.without_unasked_conditional_fee` in `graph.run_turn` (and the preview) (`CONDITIONAL_FEE_ONLY_IF_ASKED`) | Batch C item 12. The home-leave rows carry the $40 urgent surcharge, and the closing briefing volunteered it (Step 2c). In a home-leave reply a sentence pairing an urgency word (urgent, rushed, expedite, emergency, faster) with a money figure is dropped, and a list renumbered, unless the client's own lines say urgent, rushed, emergency, ASAP, a family matter or illness. A fee-free urgency sentence stays. The KB rows are untouched. |
| The employer's home leave asks the reason | `info_collector.names_a_leave_reason` (`LEAVE_REASON_ASKED`) | An UNASKED leave_reason is kept only when the client's own message names a reason. "go back to her home country" was filed as the reason, so the question never went (Batch E item 1). |
| An urgent home leave still asks the dates, and is flagged once | `info_collector.states_a_date` + `URGENT_LEAVE_NOTE` (`LEAVE_DATES_ASKED`) | "urgently" was filed as "as soon as possible - within 2 weeks". An unasked leave_dates needs a date in the client's message; the closing says once that we flag it as urgent, outside the steps, with no faster promise (item 3). |
| "Why this much?" never gets the price back, on any path | `guards.price_probe_reply` in `run_turn` (and the preview) + `PRICE_WHY_NOTE` (`WHY_THE_PRICE_EVERY_PATH`) | Whole multi-line messages are read (`recent_bot_messages`); a sentence restating a figure already sent loses it ("the fee covers...") or goes; with nothing explaining the fee left, `PROBE_REPLY` plus any pending question (item 2). |
| A side question does not close the collection | `info_collector` (`side_question`, `briefing_waits`) (`SIDE_QUESTION_KEEPS_PENDING`) | A question asked instead of answering the field we last asked does not use up its ask (once per field). A collection that completes on a question turn still gets its closing summary (item 4). |
| An overseas direct hire wanted immediately is told it cannot | `info_collector.overseas_start_too_soon` + `DIRECT_HIRE_TIMELINE_NOTE` (`DIRECT_HIRE_TIMELINE_MISMATCH`) | Not a transfer case and a start under 4 weeks or "immediately": one sentence after the timing line, records' timeline only. An unasked start date needs a time in the client's message (item 5). |
| No service-intro opening mid-thread; no name asked twice | `guards._ANY_INTRODUCTION` (`NO_REINTRODUCTION_ANYWHERE`) + `info_collector.name_given_earlier` (`NO_NAME_REASK`) | Greetings with a name, "this is Claire", dashes and colons after "assistant". A name given to our "may I know your name?" counts as known (item 6). |
| One caring sentence, never two | `guards._SAYS_SORRY` (`CARING_LINE_ONCE`) | The model's own "I'm sorry..." counts as the caring line; an apology does not (item 7). |
| Every inbound message is logged on arrival | `parser.parse_webhook` (`INBOUND_RECEIPT_LOG`) | id, type, from_me at INFO before any filter; every drop logs at INFO; no phone number added (item 8). |
| A rest-day pushback is answered, never ignored | `info_collector.pushes_back_on_rest_day` + `REST_DAY_PUSHBACK_NOTE` (`REST_DAY_PUSHBACK`) + `intent_classifier` (`REST_DAY_PUSHBACK_STAYS`) | Once with the KB rule, then without it, always followed by the pending question; and it never switches the live collection to dispute_salary, which reset the transfer intake (items 9, 10). |
| A timing answer is filed in the client's own words | `templates.TIMING_IN_CLIENT_WORDS` + `info_collector.timing_in_client_words` (`CLIENT_TIMING_WORDS`) | "immediately" was bucketed as "as soon as possible - within 2 weeks" and echoed. On a field whose question asks when, an added timeframe the client's message does not state gives way to their own ASAP word (Batch F item 1). |
| A reply never opens on a bare name | `guards.strip_repeated_opener` (`NO_BARE_NAME_OPENING`) | A repeated "Thanks," was cut from "Thanks, Vaidik. When..." and left "Vaidik." The name the filler addressed goes with it (item 2). |
| The safety reply addresses nobody by name | `handover_executor._assault_reply` + `guards.without_names_addressed` (`SAFETY_REPLY_NO_NAME`) | A helper may write on her employer's thread, and no record confirms whose number it is. No record name or full_name in its prompt; any held name used to address them is removed (item 4 = Step 5 item 13). |
| Bahasa Indonesia is answered in Indonesian, not Malay | `language.client_writes_indonesian` / `to_indonesian` + a system-prompt line (`INDONESIAN_NOT_MALAY`), in `run_turn` (and the preview) | From the client's words (their message, else their last lines), never a nationality. Malay-only words ("polis", "sila", "ejen", "sesiapa") swapped; a client writing Malay keeps Malay (item 5 = Step 5 item 14). |
| A ticket reference is shown as inline code | `reference.shown` + `guards.references_as_code` in `run_turn` (and the preview) (`REFERENCE_AS_CODE`) | WhatsApp linkified "2026-0100" as a phone number; inline code is not linkified. Every reference is wrapped, any other backtick dropped; the stored number is unchanged (item 6 = Step 5 item 16). |
| Two fields are asked together only when paired, adjacent and decided | `ticket.paired_field` + `Field.ask_with` + `info_collector.PAIRED_QUESTION_NOTE` (`PAIRED_QUESTIONS`) | Step 6 part 1. Only the next outstanding field, only the one `ask_with` names, only when both gates are decided, never three. Both are counted asked (max_asks per field); entry 26's closed note says "the two details". `ask_with` is not `group`, which names a topic for the transition line. Part 4: exactly the agency's approved pairs are wired (`ticket.APPROVED_PAIRS`, `APPROVED_PAIRS_WIRED`), per service via `dataclasses.replace` so a shared Field never pairs in another flow; each partner is the next field (asserted), and budget+rest_day, helper_profile+hire_source and the replacement pairs are not wired (asserted). |
| The client chooses one question at a time or all at once | `info_collector.QUESTION_STYLE_OFFER` (+ `QUESTION_STYLE_OFFER_SHORT` for renewal and passport renewal), `state.question_style` | Step 6c. Offered once, in the reply that thanks them for their name (for a name from our records, the turn after Claire's first question); never before the introduction, on a greeting, a complaint, a safety or a missing-helper report, or in a non-English conversation (fixed wording). "All at once" = one numbered message of every remaining question, pairs on one line, then only what is still missing; anything else = the normal flow. Remembered for the conversation. |
| An answer to our own question is extracted beside the classifier | `info_collector.start_speculative_extraction` from `graph._classify_with_prefetch` (`SPECULATIVE_EXTRACTION`) | Step 6b. Used only when its inputs (service, message, history, answers, ask counts) are exactly the collector's own; otherwise discarded and extracted as before. |
| Anyone who is not the helper herself is a third party | `ticket.resolve_service` + `THIRD_PARTY_EMPLOYER_RELAY` | Batch G F3 (section 9.41). An employer on file relaying "my friend's maid is looking for a new employer" is handed over like a supplier, never asked "your name" as the helper. An unknown sender is left to the classifier. |
| A collector message carries ONE question mark | `info_collector.one_question_mark` (`ONE_QUESTION_MARK`) + rule 8, the style line and `PAIRED_QUESTION_NOTE` | Section 9.44 (2026-10-15). Two questions at the end of the message are merged into one sentence ("A, and b?"); three, or a question in the middle, keep the text before the first question and ask only the first field's written question. Not on an overview or a numbered list. Rule 8 now lets only an instructed pair combine two details. |
| Rule 8 and the style guide agree: one topic per message | `system._RULE_8_ONE_TOPIC` + `style._ONE_TOPIC_LINE` (`ONE_TOPIC_RULE`) | Step 6 part 2: two closely related details may be asked in one natural sentence when the instruction names them; otherwise one question. Changed together so neither forbids what the other allows. |
| No stray script reaches the client | `guards.without_stray_script`, applied once in `graph.run_turn` (and the preview) behind `STRAY_SCRIPT_GUARD` | The model ended an Indonesian reply with "天天彩票中奖" (Step 2e replay). `GLITCH_STRINGS` always go; a run of letters in a script that is neither the reply's main script nor one in the client's own lines or the names we hold for them goes too. Latin is never a cut script, so "Claire", "Ming Hwee", the address, a CB reference and Latin names survive in a Burmese or Chinese reply; digits and punctuation are not letters. Han and kana are one bucket. A cut is logged. |
| A finished reply is not held back by Whapi | `message.send_bot_reply` (`SEND_WITHOUT_TYPING_TIME`) | With our own typing indicator running, no `typing_time` is sent: it only delayed delivery (whapi.send 1.4 s with 0.5 s asked). The channel's `/settings` holds no typing default. |
| The search embedding starts beside the classifier, and is used only for the query the retriever actually builds | `graph._classify_with_prefetch` (`PREFETCH_SEARCH_EMBEDDING`) + `rag.prefetch_query` / `embed_query` | Predicted from the turn as it stands before classification (intent and service carry over). `embed_query` takes over a prefetch for the SAME text only, finished or still running; a different query (the classifier changed the service) is embedded as before, and a failed prefetch is retried, never reused. The canary is unchanged (cosine 1.000000 both ways). |
| The timing line never costs a reply and never carries a client's words | `app/timing.py` + `smoke_nodes.py` (`_timing_checks`) | Every entry point swallows its own errors, the line holds the conversation id, durations and TABLE names only, and `TURN_TIMING_LOG=false` makes every hook return at once. Asserted through the real `_process_locked`, `handle_inbound` and `send_bot_reply` with I/O stubbed; eight faults injected, eight red. |
| A preview writes nothing | `app/readonly.py` at `Database.execute` / `Database.rpc` / the Whapi client | The graph writes as a side effect of answering (lead opened early, ticket, handover, round robin). Guarded at the two doors every write passes through rather than per writer, so a writer added tomorrow is covered. Refused DB writes return empty and are listed in the response; a Whapi request raises. |
| Claire introduces herself in her first message, however many our TEAM sent before it | `guards.claire_has_spoken` + `message.format_history` ("Agent:") + the stage line in `build_system_prompt` | Agent messages were rendered "You:", so a thread full of them read as Claire's own and she never said who she was (conversation 26, 2026-10-07). Only a "You:" line is her. Every node's first-contact test reads the one predicate. |
| A complaint is its own topic, raised whatever was being collected | `intent_classifier._COMPLAINT` + `ticket.COMPLAINT` | "Hi / I want to lodge a complaint" was glued to the direct-hire intake in progress and raised nothing. Keyword override like `_MISSING_HELPER`; a pay/leave `dispute_salary` the model recognised keeps its flow. While one is being taken down, what the client says next belongs to it unless they drop it ("never mind"). High priority, never merged, filed under `dispute_salary`. |
| ...but an answer to our own question that only MENTIONS complaining is still an answer | `intent_classifier._LODGES_COMPLAINT` in `_NAMED_SERVICE` | "Many times I have complained about this to you also", as the reason for a replacement, raised complaint CB-2026-0031 and dropped the replacement. Only an explicit request ("I want to lodge / file / make a complaint", "I have a complaint") names the complaint service, so the answer rule hands a mere mention back to the live collection. Unprompted, the bare word still opens a complaint. |
| A complaint is told the wait, the number to call and its reference - and never "anything else?" | `app/graph/complaint.py` (+ `ticket_creator` for the number) | The agency's own example reply, word for word. Fixed wording, because it carries a promised time and a phone number the guards strip from model output, and a reference that only exists after the ticket insert. `COMPLAINT_RESPONSE_TIME` / `COMPLAINT_URGENT_PHONE` in `ticket.py`, one place. |
| "I want to lodge a complaint" is not filed as the complaint | `complaint.states_a_complaint` | Filed as `complaint_detail` it would close the collection on the opening turn with an empty ticket. |
| A client asking to hear about a service is answered in full before being asked anything | `info_collector.enquiry_overview_due` + `templates.ENQUIRY_OVERVIEW_NOTE` | "find out more about direct hire process and costs" got the intake questions presented as "the process" and "timing depends on the case". The router, the retriever and the collector read one predicate. Timeline (each route labelled), steps, government costs apart from our fee, who can hire, the terms - or that our agent will take them through - then the first question on its own line. Only before the collection starts, never on a parked topic, never a bare price question. |
| A status question about finished work is answered as finished | `response_generator.completed_request` + `COMPLETED_REQUEST_INSTRUCTION`, routed by `graph.route_after_rag`; webhook `completed_topics` | A topic whose LATEST ticket on the conversation is resolved/closed, asked about with `case_enquiry`, gets "our team has completed it - tell me if anything is outstanding". Never re-collected into a duplicate ticket, never "I'll check and come back". Exempt from the weak-retrieval handover. A NEW request for the same service still collects. A greeting is never given a status. |
| A helper asking for her OWN home leave is served, and her employer's number taken | `info_collector._home_leave_for_herself` + `requested_by` + gated `employer_name`/`employer_contact` + `HELPER_OWN_LEAVE_NOTE` / `HELPER_HOME_LEAVE_BRIEFING_NOTE` | Agency's choice, 2026-10-08 (replaces the 2026-09-18 redirect to her employer). Her name is the helper's name; questions are put to her; her closing message gives her timeline, no fee (settled with her employer), only her own documents (a passport copy for Indonesia, the original for the Philippines), and "do not buy the ticket until your employer confirms". "Singapore" is never a home leave's home country - asked again with why. |
| A finished collection is never filed twice | `info_collector.finished_collection` + `asks_for_service_again`, routed by `graph.route_after_rag`; `state.restarted_topics` | Nothing else clears a collection: an open ticket parks it, and resolving the ticket handed the old answers back to the next collector turn, which filed them again (CB-2026-0028, 0030). Finished = topic completed, nothing left unasked, not already restarted for that ticket. Only a turn that names or asks for the service reopens it, and then it starts clean like a switch; the marker stops the new collection being mistaken for the old. |
| A helper's details are known in full and can be asked about | `webhook.merge_known_helpers` + `system.known_helpers_line` (response_generator only) | One entry per name, details merged across tickets: a renewal ticket, which never asks nationality, hid "Filipino" from her direct-hire ticket. Kept off the collector's prompt: it cost the closing briefing its heading 2 runs of 6. |
| A closing briefing has the service's own fee row | `rag_retriever._with_briefing_cost` / `_briefing_cost_due` | A one-row cost search on the briefing turn, same filters, for a service in `fee_stated_services` and a nationality we hold a fee for. The ten briefing rows were all process and timing, so "$695" was deferred to an agent (section 9.27's shape). |
| A replacement is priced only inside the package period | `info_collector.replacement_package_fee_due` + `rag_retriever._with_replacement_fees` + `REPLACEMENT_PACKAGE_FEE_NOTE` | Agency's choice, 2026-10-09. A helper WE placed (record, or the client's plain yes) under 6 months ago: quote the package's replacement and documentation fee ($238 / $288 / $328 new hire, $288 transfer), labelled where the package is unknown, and lift the cost guard for that message. Anything else (outside 6 months, not ours, a tenure we cannot read) still defers. The rows are filed under new_hiring and transfer, so they are fetched separately. Every other replacement turn keeps the `replacement` filter on a money question and carries `system.REPLACEMENT_COST_BLOCK` (the rule, no figure). |
| A helper who says who she is and asks a question is answered, not registered | `intent_classifier._is_jobseeker` (`KB_QUESTION_INTENTS`) + `_detected_contact_type` (self-ID -> candidate) | "i am helper i want to know my rights" was forced to `candidate_registration`, searched as "(candidate registration)" (employer hiring rows on top) and handed over (conversation 4443). Self-ID alone, or asking for work, still registers her. The rights summary row (`load_service_notes`, general + candidate) answers the question as a whole. |
| A helper's rights go out as a list of all ten | `guards.asks_for_rights` + `templates.RIGHTS_INSTRUCTION` + `_HELPER_RIGHTS_ANSWER` | Agency, 2026-10-12: "cover all 10 rights" (Module 27: salary, rest day, passport, food, room, phone, placement loan, safety, protection from harassment, transfer). A rights question with records gets the list instruction and room for it (22 sentences, 700 tokens); one right asked about ("can my employer keep my passport") stays short. Plural "rights" only. |
| A helper asking her rights gets the detailed Module 27 list, word for word | `app/graph/helper_rights.py` (`HELPER_RIGHTS_MESSAGE`) + `response_generator` | Agency, 2026-10-12: "detailed rights message ... in listed format properly". Fixed text, not a model reply: ~3,250 chars (kb-admin caps an entry at 1,200), bullets (`looks_like_document` bans them in model output), phone numbers that must arrive exact. Only for a known CANDIDATE asking about her rights as a whole; an unknown sender still gets the model's ten-line list or is asked who she is. Asked again right after it, she gets `RIGHTS_ALREADY_SENT` - the 90 s repeat guard would otherwise drop the resend and send nothing. Vetted at import (no old 8011 number, all ten sections, under 4,096). Edit it in code. |
| A follow-up that points back is searched with the question before it | `rag_retriever` (`_REFERS_BACK` + `guards.last_client_line`) | Only when this message found nothing above the floor, only for a question (or `other`), only on "that/it/this...", same filters, kept only if better. |
| A helper's own home leave is told her fee | `HELPER_HOME_LEAVE_BRIEFING_NOTE` / `HELPER_OWN_LEAVE_NOTE` | The fee for her nationality ($250 ID, $400 PH), with our agent going through it with her employer; never who pays. Myanmar still defers. |
| A question that was never SENT is not counted as asked | `info_collector._undelivered_question` (`last_question`) | A reply held while the client is still typing is never delivered, but its ask was counted, so a `max_asks=1` field was filed "not provided" unseen. The next turn checks the transcript and records -1 (the counts are summed). |
| Resolving one ticket does not close a conversation with others open | `portal-ui/.../TicketDetailDrawer.jsx` | A `resolved` conversation is a finished one: the bot starts a fresh thread on the next message and forgets everything collected. |
| A helper we know the client has is CONFIRMED by name, never asked for and never assumed | `info_collector.HELPER_CONFIRM_SERVICES` + `helper_confirm_note` / `confirmed_helper` + webhook `known_helpers` | Known = live placements, then helpers named on this number's earlier tickets (`placements` is empty live, so the tickets are usually all we have). First ask only: "Is this home leave for Yoyo, or for another helper?". A known name or a lone yes fills her name and what we hold about her; an unknown name or a "no/another" is the other helper. A single placed helper is no longer filled in silently on these services. Not direct_hiring (a NEW helper). |
| "Welcome back" after a break, to anyone we have dealt with | `info_collector.existing_client` + `after_a_break` (`WELCOME_BACK_AFTER_HOURS` 6, webhook `hours_since_last_message`) | Was: placements only (none live) and on every new collection. Agency's choice, 2026-10-08: only after a real break. A client whose message already says what they want is not asked "follow-up or something new?". Batch G (2026-10-15) made it MORE than 6 hours (`STRICTLY_AFTER_BREAK`); the client's decision F the same day reverted it to 6 hours OR MORE (`STRICTLY_AFTER_BREAK = False`). A helper on our candidates file counts too (`CANDIDATE_WELCOME_BACK`); and the welcome and a known-helper or candidate-name confirmation come before the Step 6c question-style offer, which waits a turn and needs 4+ questions left (`WELCOME_BEFORE_STYLE_OFFER`). |
| Languages, religion, cooking and house rules are asked of nobody | `ticket.ASK_LANGUAGES` / `ASK_RELIGION` / `ASK_COOKING` / `ASK_HOUSE_RULES` -> `_REMOVED_QUESTION_KEYS`, applied to `SERVICE_FIELDS` after every list is built | **Removed on Thomas's instruction, 2026-10-15; do not reintroduce unless he asks.** "A generic yes tells us nothing useful for matching." Every employer flow and the candidate registration (both sides stay matched); the replacement question no longer names languages, special_duties no longer says "cleaning and cooking" and is unpaired, her duties question no longer lists cooking, and the all-at-once list follows. Stop asking only: no column changes, collected values stay. `FIELDS_BEFORE_REMOVAL` keeps the old lists for the self-checks on the removed fields' wording. The religion / cooking / house-rules rows below describe the fields as they are if a switch is turned back on. A volunteered house rule is still acknowledged (`_VOLUNTEERED_REQUIREMENT`) but has no field to land in; it stays in the transcript. |
| No yes/no form where a choice or a figure is wanted | `ticket.WHICH_DUTIES_WORDING`, `SALARY_AS_A_FIGURE`, `NATIONALITY_AS_A_CHOICE`; `info_collector._OFFERS_NONE` | Thomas's decisions, 2026-10-15. Extra duties (both sides) is "Which of these ... or none?" and the items are stored; a bare "no" there is "none" (like a no to "any...?"), a bare "yes" is asked again. Salary is "What monthly salary are you budgeting for her?" / "...hoping for?", examples from the bands (`_effective_options`, from the nationality floor). Nationality is "Which nationality would you prefer: Filipino, Indonesian, Myanmar, or no preference?". The helper's pets question is unchanged. |
| A helper is never asked whether this is the best number to reach her | `ticket.CONTACT_NUMBER_FROM_WHATSAPP` + `info_collector._known_fields` | Thomas, 2026-10-15. `contact_number` (her own transfer) is filled as "the WhatsApp number she is writing from" - no digits, because collected values reach the prompt; the number is on the conversation. |
| An answer to the all-at-once list is an answer to our question | `guards.QUESTION_LIST_HEADS` in `answering_our_question` (`LIST_ANSWER_IS_AN_ANSWER`) | Found 2026-10-15: only a message's first line is marked "You:", and the list's first line has no "?", so a transfer client answering it was moved to new_hiring and quoted $1,428 and 4-6 weeks (replayed before and after the question removals alike; introduced with Step 6c). The two list heads are defined once in guards and written by `info_collector`. Replayed 2 of 2: stays a transfer, $1,688, 1-2 weeks. |
| Somebody else's helper wanting work is a third party, whoever sends it | `intent_classifier.relays_another_helper` (`THIRD_PARTY_RELAY_ANY_SENDER`) -> contact `partner` + `candidate_registration` | Phone test 2026-10-16: an unknown number's "my friend's maid is looking for a new employer" ran the candidate intake and thanked the sender as the helper. A relation's helper (or "I have / know a helper") plus a wish for work is handed over with a ticket, as F3 already did for an employer on file. A helper speaking for herself, or an employer releasing their own, is not a relay. |
| A one-word line answering a name question in the all-at-once list is that name | `info_collector.names_from_list_reply` + `last_question.lines` (`LIST_LINE_NAMES`) | "pingpong / she is from filipino / ..." had the helper's name on line 1 and was listed as missing. Only name fields the extractor left empty, only when the reply has one line per numbered question. |
| A name typed with a typo of "myself" is still a name | `info_collector._NAME_LEAD_IN` + `name_in_reply` (`NAME_FROM_REPLY`) | "my vd growwstacks" got "Sorry, I didn't catch your name" and was then filed with the "my". The lead-in takes my / my self / mysef / my nam is; what is left must pass `_looks_like_a_person`. |
| "On go" / "one go" mean all at once | `info_collector._STYLE_ALL` | A typo of "one go" got the questions one by one. "all at ones" / "all at onece" / "all questions" / "ask all" too (direct hire, 2026-10-16). |
| Where the client says the helper is answers the direct-hire route question | `info_collector.transfer_case_from_words` (`HELPER_PLACE_FROM_WORDS`) | "I found a Filipino helper in the Philippines" was asked "Is she currently in Singapore...?". "in / still in / back in" PH, ID or MM, overseas, abroad or back home in the client's own lines for this request, with no Singapore or transfer word, files "no - she is in ..., not in Singapore". "from the Philippines" is her nationality and is not read as where she is. |
| Half of a combined question left unanswered is asked once more on its own | `info_collector` (`last_question["partner"]`, the `exhausted` exception) (`REASK_PAIR_PARTNER`) | Phone test 2026-10-16 (3766): the rest-days + salary pair got the rest days only and the registration closed with the salary "not provided" - both halves had been counted as asked. Any flow; once only, then the ordinary limit. |
| No "Perfect —" in front of a collector question | `info_collector.without_perfect_lead_in` (`NO_PERFECT_LEAD_IN`) + the acknowledgement examples in `COLLECTOR_INSTRUCTION` | "Perfect — what email address should we use for updates?" (2026-10-16). The model's own lead-in, not the field's text (fixed the same day). |
| A chat a human is handling stays paused until the ticket is closed or the human has been quiet 30 min | `webhook.maybe_return_to_bot` + `last_human_activity_at` + `ticket.latest_closed_at` (`HUMAN_IDLE_GATE`, `HUMAN_IDLE_MINUTES` 30) | The agreed handover rule, on the per-chat pause that already existed (`agent_took_over` -> `human_active`): a human message from the agency number, a quoted staff message or an agent picking up the ticket pauses that chat only. It ends when a ticket on the chat is closed after the last human message, or after 30 min with no human message (each one restarts it). While paused the bot sends nothing and runs no turn. After it, a question pending from before the pause is dropped (`graph.stale_intake_reset(human_since=)`), so the next message is a new conversation; Claire does not re-introduce herself (`claire_has_spoken`). A bot-raised ticket still parks only its topic. Live 2026-10-23: staff wrote at 2:49 PM, the client answered at 3:20 PM, the 10-minute pause had expired and an old intake question went out. |
| Owner and staff numbers are never answered | `webhook.may_engage` + `app/services/internal_contacts.py` (`INTERNAL_NUMBERS_SILENT`) | `INTERNAL_NUMBERS` in .env, plus `cb_internal_contacts` once `internal_contacts_001` is applied. No emergency override for them. No number is written in code. |
| A client quoting a staff message is talking to that person | `webhook._human_conversation` + `message.quoted_message_origin` + `IncomingMessage.quoted_id` (`QUOTED_HUMAN_REPLY_PAUSES`) | Quoting a message the bot did not send (an agent's, or one we cannot find) gets no reply and starts the pause. Quoting the bot or their own message is an ordinary turn. |
| A ticket an agent has picked up keeps the bot quiet | `ticket.picked_up_recently` (`TICKET_PICKUP_PAUSES`) | Status `in_progress`, changed within the pause window. The safety reply still goes out. |
| A stale intake question is not answered by the next message | `graph.stale_intake_reset` in `run_turn` (`STALE_INTAKE_RESET`, `INTAKE_STALE_HOURS` 6) | The checkpoint's last turn is older than the window and a collector question is pending: the collection is dropped before the turn and the message is read as a fresh one. |
| Acknowledgements and greetings never answer an intake question | `intent_classifier.only_acknowledgements` (`ACKS_NEVER_ANSWER`) | Line by line: "Afternoon" / "Okay." arrived as one batch, matched neither pattern, and was taken as an answer. A bare yes or no still answers. |
| A "yes" to our clarifying question is about the question before it | `guards.confirms_our_question` / `subject_of_turn` in `rag_retriever` and `response_generator`; `guards.confirms_being_a_helper` (`CONFIRMATION_IS_FOLLOW_UP`) | CB-2026-0124: "what are the helper rights for me?" -> "are you asking about your rights as a domestic helper?" -> "yes", searched on its own (0.000) and handed over. Now searched with the question, she reads as a helper, and gets the rights list. |
| "Helper rights for me" is the helper asking | `guards.asks_own_helper_rights` (`HELPER_RIGHTS_SELF_ID`) | She gets the rights list on the first message. |
| No lead time where we hold none (a Myanmar home leave) | `guards.guard_unheld_timeline` inside `guard_nationality_fee`, all three reply paths (`NO_UNHELD_TIMELINE`, `TIMELINE_NOT_HELD`) | Fees document 2026-10-15: a helper's own Myanmar home leave was told "approximately 2 weeks" (the Indonesian span). A sentence giving a lead time is replaced with "Our agent will confirm the timeline for a Myanmar helper's home leave."; the embassy endorsement's ~10 working days (every nationality) is kept. |
| The agency's fees document is the source of truth for fees, timelines and wording | `load_service_notes.py` (ROWS + generated UPDATES, `TEXT_REPLACEMENTS`), `kb_rules` floors | 2026-10-15, with the client's decisions A-G: $288 replacement fee everywhere, direct hire 1-2 weeks here and PH 5-6 / ID 4 / MM 2-4 weeks after MOM approval, salary floors PH 650 / ID 550 / MM 500, the +$60 lines in the document's words, "falls under her package" never "guarantee period". The .docx is in `docs/`, kept out of git. A closing briefing now also states a fixed fee plainly from its OWN records (`info_collector._write`). |
| A reply never reads out an internal case number | `guards.without_case_numbers` in `graph.run_turn` (and the preview) (`NO_CASE_NUMBER_READ_OUT`) | Batch G G4. The case numbers held for the client (`matched_cases`, the case row) and anything in the portal's case format (MH-YYYY-NNNN) are taken out, keeping the sentence ("Your case is at the documents stage"). The CB-YYYY-NNNN ticket reference is never touched. |
| A dead pooled connection does not crash a turn, and a crash is not mislabelled | `checkpointer.CbAsyncPostgresSaver._retry` (`RETRY_ON_DEAD_CONNECTION`) + `handover.REASON_BOT_ERROR` (`DISTINCT_CRASH_REASON`) | Batch G G1. A checkpoint read or write that fails on the connection is tried once more on a fresh one (the read is a read, both writes are upserts). A real crash is `bot_error`; `bot_confused` now means only a turn that handed over because it could not answer. Both count as a standdown. |
| A database failure at startup never leaves the bot on memory | `graph._durable_checkpointer` (`REQUIRE_DURABLE_CHECKPOINTER`) | With `SUPABASE_DB_URL` set it retries for `CHECKPOINTER_RETRY_SECONDS` (60), then refuses to start, and `restart: unless-stopped` keeps trying. Keyed on the URL rather than `ENVIRONMENT`, which defaults to development. With no URL, memory is allowed unless `ENVIRONMENT` is production. The retry must fit inside the healthcheck's `start_period` (90s), and `smoke_resilience.py` compares them. Logs the exception's type only: psycopg errors can quote the URL. |
| The container reads as healthy only if `/health/ready` says ok | `app/healthcheck.py` (`python -m app.healthcheck`, in compose and the `Dockerfile`) + `health.CHECKPOINTER_IN_READY` | `/health/ready` always answers 200, so the command parses the body, and `/health` says ok whatever the state. Memory, or no checkpointer yet, is degraded. Standard library only, nothing from the app. Docker only labels the container: an unhealthy one is not restarted, so a short Supabase failure costs a label and no replies. Only the checkpointer, the database, the Whapi token and the live channel decide it (`health.CRITICAL_CHECKS_ONLY`); anything else failing is named under `warnings`. |
| A disconnected WhatsApp channel reads as unhealthy, without a public request reaching Whapi each time | `health._whapi_channel_ok` + `whapi.channel_connected` (`WHAPI_CHANNEL_IN_READY`) | One `GET /health?wakeup=false` per 60s, single flight, 2.5s limit (under the healthcheck command's 4s). Not `AUTH`, or a 4xx: false at once. A stall or a 5xx keeps the last good answer for one refresh, then false. Nothing from Whapi's body reaches ours. |
| The public health body gives nothing away | `health.readiness` + `smoke_resilience.py` | It has no auth, so: booleans and fixed names only. No exception text, count, version or value from the environment; asserted with secrets planted in the settings and every check failing. `/` and `/health` do show the version, and `/health` the environment. |
| Which settings are missing is not public | `health._may_see_warnings` (`WARNINGS_PRIVATE`) + `HEALTH_DETAILS_KEY` | `warnings` appears only for a request from inside the container with no forwarding header, or with the right `X-Health-Key`. nginx may pass a caller's own `X-Forwarded-For` through, so a loopback peer alone proves nothing; the header's presence is what is tested. curl from the server's own shell arrives from Docker's gateway, so it sees no warnings. The status does not change. |
| A caller cannot choose the address the app sees | `app/forwarded.py` (`NGINX_ONLY_FORWARDED`) -> `run.py`'s `forwarded_allow_ips` | `X-Forwarded-For` and `X-Forwarded-Proto` are believed only from the container's default gateway, which is how nginx on the host arrives. Read at startup from `/proc/net/route` and logged. `FORWARDED_ALLOW_IPS` overrides it and cannot be `*`. Wrong address = every request reads as the gateway, which costs nothing: `health._may_see_warnings` is the only reader of the client's address. |
| A model reply that carries on after a complete answer is still that answer | `llm.try_parse_json` (`_first_object`, `FIRST_JSON_OBJECT`) + `suggest.llm.draft` (`RETRY_UNPARSABLE`) | Section 9.54. Read from the first brace only, so a cut-off reply is never read from an inner object, and a stray `{}` in front is not an answer. Shared by the bot and the suggest route; only a reply that used to read as a failure changes. One more call on the suggest route if it still cannot be read (the bot's `complete_json` already did that), never for a call that failed. |
| A replaced thread is recorded before it is replaced, and a failed record never costs a turn | `conversation.record_replaced_thread` from `get_or_create` and `handover.back_to_bot` (`RECORD_REPLACED_THREADS`, default off) | Section 9.50. The old id goes into `cb_replaced_threads` before the new id is written; a failure logs an error and the turn carries on, and an unrecorded thread is never pruned. Recording only: nothing in the bot deletes a checkpoint. A reset deletes the record of the thread whose rows it deletes, and only that one. |
| A restart answers what it is holding | `debouncer._drain_all` (`DRAIN_ON_SHUTDOWN`) + `stop_grace_period: 60s` in compose | Waiting batches run at once on shutdown, running turns are waited for, before Whapi and the graph close. Limit `DRAIN_TIMEOUT_SECONDS` (45), which must stay under the grace period, and `smoke_resilience.py` compares them. Past it, turns are cancelled and message ids logged. Covers a normal stop or deploy; a crash or kill still loses the buffer, which is the startup scan's job. |
| The startup scan claims before it sends, and never answers another channel's message | `app/services/recovery.py` (`STARTUP_RECOVERY_SCAN`, default off) + `cb_recovery_claims` | Written and OFF. The unanswered messages under 10 min old are one batch (`BATCH_ONLY_INSIDE_WINDOW`); an older one is neither replied to nor claimed, though the model still reads it in the transcript. Each is claimed by Whapi id before any reply, and a failed claim sends nothing. An auto-reply is not an answer. Only messages from before startup, to our own `to_number` (not `business_number`, which 3,454 of 3,829 live rows disagree with). The same gates as `handle_inbound`, and a row whose number is LID-shaped is skipped (`LID_SHAPE_NOT_NAME`: 15+ digits, 14 unless it starts 62, 13 unless it starts 62/880/86). More than 25 to answer sends none of them. |
| One helper's details never become another helper's | `info_collector.nationality_carries` / `nationality_for_turn` + `_history_since` (`collected_since`) | `nationality` is portable for a hiring client (the nationality they want) and NOT across a switch into or out of `passport_renewal`/`home_leave`, where it is one helper's. Read by the collector's reset AND by `rag_retriever`, which runs before the reset. The extractor reads history only from the message that started the current request, on every turn after a switch, not just the switch turn. |
| One salesperson per client conversation, and the portal inbox never loses a hand-assigned owner | `assignment.resolve_agent` (`_portal_owner`) + `claim_portal_owner` | A ticket goes to whoever owns the chat in the portal before the round robin is asked; the bot only ever FILLS an empty `wp_chat_conversations.assigned_user_id` (the IS NULL is in the UPDATE itself). `to_human` used to set it unconditionally, and the ordinary ticket path (`log_escalation`) never set it at all. Profile ↔ portal login is `cb_agent_portal_users`, ours, not `wp_chat_users.profile_id`, theirs. |
| Nothing the KB watcher drafts reaches the chatbot without an APPROVER | `kb_admin_watch_approve` (015, `kb_admin__require_actor(..., 'approver')`) + `app/watch/actions.ts` (`canApprove` first) | A watched page's change becomes a PROPOSAL (`cb_kb_drafts`), never a live row. Approve writes the text through the existing `kb_admin_save_draft` / `kb_admin_create_entry` and it goes live only through the existing `kb_admin_publish` (canary-checked embedding). Proved on PGlite (real migrations 001-009 + 015): the live entry is unchanged until publish. |
| A watcher proposal can never change an agency fee, a pricing rule or a fees-document row | `kb_admin__watch_fee_lock` (SQL) + `lib/watcher/feeLock.ts` (twin) + `scripts/gen_fee_locked.py` | Blocked ("needs agency confirmation", KB007) if the target is one of the 23 fees-document questions / carries one of its 7 corrections, the text names an agency fee (a "MOM processing fee" / "work permit fee" is not one), a money figure sits beside a helper's salary, or a money figure comes from a page that is NOT in the "government rule" category. Re-checked at approval against the entry's CURRENT text and the page's category. The lists are generated from the loader and compared three ways (loader, TS, SQL). `kb_admin_fn_owner` holds no privilege on `cb_kb_rules`. |
| A government figure goes live only after the approver checked it against the source | `kb_admin__watch_money` + `kb_admin_watch_approve(..., p_confirm_figure)` (KB008) + `app/watch/[id]/page.tsx` / `app/watch/actions.ts` | Decision 2026-10-15: a money figure from a "government rule" page (levy, security bond, MOM fees, minimum income, insurance minimums) is approvable, with the banner "This changes a figure: check it against the source before approving" and a required tick. Refused without the tick in the action and in the database; recorded as `figure_confirmed` on the draft and in the audit. |
| A page with no readable text says why, and bot protection is never worked around | `lib/watcher/emptyPage.ts` + `fetcher.ts` (`BLOCKED_BY_SITE`, `renderPage`) + `pipeline.ts` | 2026-10-15: the MOM levy page failed "no readable main text" because the extractor dropped every `<form>` and ASP.NET wraps the whole page in one (`unwrapPageForms`, real MOM fixtures). Now: a challenge page (403/429/503 or an empty 200) is "Blocked by site", never retried or rendered; a /maintenance/ redirect is "under maintenance"; a JavaScript app shell is sent to `render-service/` through the same address, robots.txt and per-host-gap checks, or reported as needing it. A working page with a reCAPTCHA form is not "blocked". |
| A page that only changed its whitespace or date stamps produces no proposal | `lib/watcher/change.ts` (`normalisedForm`, `contentHash`) | Hash of normalised paragraphs: whitespace, case, curly quotes, date-only lines and date stamps ("Last updated ...", "Reviewed on ...") dropped. A date INSIDE a sentence is kept on purpose: a changed effective date is a changed rule. Unchanged = no model call at all. |
| The watcher fetches politely and never silently drops a failure | `lib/watcher/fetcher.ts` + `kb_admin_source_record_fetch(ok=false)` | Clear user-agent, https + public hosts only, robots.txt (and Crawl-delay) obeyed, 20 s timeout, 3 attempts with backoff on 5xx/429/network, no retry on other 4xx, 10 s minimum gap per host, 3 MB cap. A failure is a snapshot row and is shown on the source. |
| A watcher proposal states a fact a client can act on, and an index page drafts nothing | `lib/watcher/quality.ts` (`lowValueReason`) in `parseDrafts` + `lib/watcher/indexPage.ts` (`indexVerdict`) in `checkSource` | Production 2026-10-15: MOM's levy INDEX page drafted four "The MOM page provides information on..." entries. A draft that only points elsewhere, or carries no amount, rule, deadline, eligibility condition or step, is dropped; an index page drafts nothing and its sub-pages (below it, same site, named in its main text) become "Suggested pages to watch" (016). |
| A watcher approval never silently creates a second, conflicting answer | `lib/watcher/overlap.ts` + `draftFromSnapshot` + `kb_admin_watch_approve` (016, KB009) | Each draft is searched with the bot's own live search: a new draft at 0.72+ against a live entry becomes a change to that entry (or nothing, if it already says it); entries at 0.60+ are listed with the figures that differ; two figures of the same kind, period and subject that disagree raise the conflict banner and the approver's tick, which the database requires. Thresholds measured on the live KB (true duplicates 0.68-0.88, same topic 0.55-0.64). |
| A proposal cites the page word for word | `lib/watcher/drafting.ts` `parseDrafts` / `locatePassage` + the passage check in `kb_admin_watch_propose` | The model may only target an entry it was shown; the source passage must be on the fetched page or the draft is dropped (and refused by the database too). Spacing aside (spaces, tabs, line breaks, non-breaking and zero-width spaces, and a space beside punctuation or between a number and a letter, as in MOM's "1 st helper"), the words and figures must match exactly; the PAGE's own span is stored, so the database's whitespace-only check finds it verbatim. |
| A watcher draft is never proposed without the existing-entry search | `lib/watcher/pipeline.ts` (`liveSearch`, `OverlapCheckError`, `preflightOverlap`) + `lib/watchQueries.liveEntryTexts` + `app/watch/actions.ts` (`failure`) | `kb_admin_match_live` (014) returns a preview, never question/answer; the pipeline filtered on those, so on production every match was dropped silently and the paying-levy page was proposed as five NEW entries duplicating live ones (2026-10-16; the dry run's stand-in returned them, which hid it). Matches are now joined to their live text by the reader. A search error, an unreadable match, a failed embedding or no search account stops drafting with "Couldn't check existing entries" and proposes nothing; a re-draft proves the search works before it supersedes the open proposals. |
| A watcher change to a live entry is ADDITIVE: built from the live entry, never rewritten | `lib/watcher/additive.ts` (`parseUpdate`, `entryDiff`) via `parseDrafts`, `lib/watcher/changeRules.ts` (both prompts), `factDiff.replacementJustification`, `app/watch/[id]/page.tsx` | For an existing entry the model returns only `add` (new facts, each with its page passage and the live sentence it follows) and `replace` (a live sentence and its correction, with the page words that contradict it). kb-admin builds the answer: the live text character for character, accepted replacements swapped in place (one sentence each), additions inserted after the sentence named, the question unchanged, additions taken in order up to 1,200 characters. A replacement needs a contradiction: a figure of the same kind, period and subject (a bare number counts: 15th vs 17th), or the page saying the same thing differently (the page supports the new sentence, does not say the old one, the two share half the old sentence's content words, every old figure kept). An addition the entry already says (all figures, 80% of its words) is dropped. Nothing added or replaced = nothing proposed. The review page shows added (green), replaced (old -> new with the page line), unchanged (grey). The "Points removed" block ("This update drops existing information", page + action) stays as a safety net and uses the same justification, so it cannot fire on a built change. Dry runs: 11 changes over 6 runs, 0 blocked (was every change). |
| A watched page is rendered only when an editor marked it, and a renderer that is down is a visible failure | `pipeline.RENDER_PER_SOURCE` + `cb_kb_sources.render` (017) + `render-service` `RENDER_ALLOWED_HOSTS` | 2026-10-16. A plain page with ~0 text fails with `RENDER_SUGGESTION` ("switch on Render with browser"), never an empty "no change". The service renders only allowlisted sites (default kemlu.go.id), checked for the page and where it ends up. |
| An unverified connection is per page, approver-only, with a reason, and never leaves that page's host | `fetcher.UNVERIFIED_SOURCES` (`fetchPage(url, {unverified})`) + `lib/insecureFetch.ts` + `kb_admin_source_add_unverified` / `_set_unverified` (017) | The Myanmar embassy: self-signed certificate for another site, pages only on http. http:// or https without a certificate check for that host only (robots.txt too); any redirect off it must be https and verified. The address CHECK allows http:// only on such a row. Red "Unverified source" badge on the page and every proposal. |
| A page not in English keeps its quote in that language and gets an English proposal | `lib/watcher/language.ts` (`NON_ENGLISH_PAGES`) in both drafting prompts + the review page | Quote matching runs on the original text, so a translated "quote" is refused. The review page says "Translated from <language>", read off the passage (nothing stored). Fee lock and figure checks apply to the English text. |
| A draft that fails in a run is retried on the next run, never lost | `pipeline.RETRY_FAILED_DRAFTS` + `kb_admin_source_record_draft` (017) + `watchQueries.lastGoodText` / `sourcesDue` | Before: the changed snapshot became the baseline, the next run saw "unchanged", the change was never proposed. Now the snapshot is marked `draft_failed`, the page shows "Drafting failed", the page is due on the next scheduled run, and the diff is against the last snapshot that was drafted. A success clears the mark. |
| ...searched for the whole service, with the filter kept whatever money words it contains | `rag_retriever.ENQUIRY_OVERVIEW_QUERY` / `_service_filter` | "costs" dropped the service filter, and the wider search returned a no-agency comparison that told the client the permit and bond were theirs to do. 12 rows, never widened - plus `ENQUIRY_OVERVIEW_EXTRA_QUERIES`, a separate search per service for a question the agency named that the shared query cannot reach (direct hire's failed medical ranks 21st under it). |

| A vague request for something a person must do is asked about before it is ticketed | `clarify.vague_action` + `intent_classifier._clarify_decision` + `nodes/action_clarifier.py` (`VAGUE_ACTION_CLARIFY`) | Conversation 4443, 2026-10-28: "please send the video here" -> "A live agent is handling your placement ... CB-2026-0125". Send a video/photo/profile/document, update me, check the status (a call request no longer: `CALL_REQUEST_DIRECT`, 2026-10-29): one fixed question (which one, for whom / what about / which request), then the answer raises the ticket with the request, our question and the answer (`request_summary`), filed `case_enquiry` whatever collection is in flight. An answer quoting an open ticket's reference, or a status question with one open ticket, uses that ticket (follow-up) - never a duplicate. Before the parked-topic check. Still immediate: harm, missing helper, complaint, an explicit "talk to a person" (`_EXPLICIT_HUMAN`; "call me" is no longer one). |
| An open ticket is named only by its true topic | `ticket.service_types_label` (`TRUE_TOPIC_LABEL`) + `BLOCKED_TOPIC_INSTRUCTION` (`NAME_TOPIC_AS_GIVEN`) | The helper's registration is stored as `new_hiring`, so the holding prompt said "hiring a new helper" and the model wrote "your placement". The label now comes from `captured_info.topic_key` where the stored type is a substitute, and the prompt may use only those words. |
| "Hire a [nationality] helper" is a new hire, and a question about it is answered | `intent_classifier.hires_a_new_helper` (`HIRE_IS_NEW_HIRE`) + `answer_only` -> `route_after_rag` | Conversation 3766, 2026-10-28: mid transfer intake, "What documents do I need to hire a Filipino helper?" stayed `transfer` and got the MWO list plus the transfer question. No transfer/release/return/replace/direct-hire word -> `new_hiring`; lifted only out of nothing, a transfer flow or a money enquiry. Not an enquiry overview (`enquiry_overview_due` false). |
| On a service question the service's own rows come first | `rag_retriever.service_rows_first` (`SERVICE_ROWS_FIRST`) + `_with_hiring_document_rows` | Documents, fees, timeline or process: own `service_type` rows before `general`; a documents question with two or more own rows uses only those. A new-hire documents question fetches the three rows (from you / from the helper / we prepare) by their own searches. |
| A new-hire documents answer is three numbered groups | `templates.HIRING_DOCUMENTS_NOTE` (`response_generator.HIRING_DOCUMENTS_GROUPED`) | "From you:", "From the helper:", "We prepare for you to sign:", numbered straight through, no fee unless asked, no transfer question. Replayed: 4 of 4 on 3766's state, PH/ID/MM fresh. |
| Three or more numbered items, one per line | `guards.numbered_items_on_own_lines` in `run_turn` (and the preview) (`NUMBERED_ITEMS_ON_OWN_LINES`) | Only an inline run of 3+ consecutive numbers is split. Prose lists elsewhere stay prose: every non-list path still bans a numbered list (`looks_like_document`). |
| A call request always gets the same reply and one ticket | `clarify.asks_for_call` + `CALL_REPLY` / `call_reply` in `action_clarifier` and `handover_executor` (`CALL_REQUEST_DIRECT`) | 2026-10-29: the same "please call" got a topic-named holding line on 4443 and a reference-less model line on 3766. Now: never asked about, never model-written, no topic named. On the newest open ticket (follow-up, its reference); with none open, one `case_enquiry` ticket and its new reference. Ahead of `_EXPLICIT_HUMAN`; harm, missing helper and complaint still first. |
| A first-person "I need a job" is her intake, whatever the number carried | `intent_classifier` (`JOBSEEKER_SPEAKS_FOR_HERSELF`) | 3766, 29 Oct: an open employer lead from earlier testing kept `effective_contact_type` at employer, so the F3 relay rule kept a bare `candidate_registration` (no fields) and ticketed turn one. Resolved to `candidate_new_hiring` in the classifier unless someone else's helper is named or an employer master record exists. |
| The list is worded kindly, and a helper is "you" | `guards.FRIENDLIER_LIST_WORDING`, `ticket.HELPER_OPTIONS_SECOND_PERSON` | Full list closes "Take your time, and feel free to skip anything that doesn't apply to you."; the missing-details message opens "Just these few more and we're all set. Skip any that don't apply." (old head still read as our question). Employer options copied to her side say your/you. |
| "In one time", "one shot", "no time" mean all at once, and a correction switches mid-flow | `info_collector._STYLE_ALL` + `switches_to_all` (`STYLE_SWITCH_ANY_TIME`) | 2026-10-29 (4443): the style was read only while the offer was open, so "i mean all question in one time" after one-by-one still got one question. A clear request for every question switches at any point and sends the full list; a bare "all"/"all of them" answering a question does not. |
| Every completed intake gets its closing summary | `info_collector.closing_due_now` (`CLOSING_SUMMARY_ALWAYS`) | CB-2026-0133: the new-hire briefing is keyed on `start_timeline`, which ended "not provided", so the intake closed on the bare ticket line. Now due whenever the collection completes, however the key field ended. |
| A household partly described is asked only for the rest | `info_collector.household_follow_up` (`PARTIAL_ANSWER_FOLLOW_UP`) | "I want someone to handle my parents" was met with the full household question again. Members the client named -> "Besides your parents, who else lives with you, and how many people are there in total?" (list and one-by-one). |
| A workload concern is one gentle sentence, never a second helper | `info_collector.GENTLE_WORKLOAD_INSTRUCTION` / `WORKLOAD_LINE` (`GENTLE_WORKLOAD_NOTE`) | "would you prefer to focus her duties or consider more than one helper" questioned the client's choice and stopped the list. Now once, one sentence, the intake carries on in the same message; in the all-at-once flow the fixed line leads the list (`guards.answering_our_question` finds the list head anywhere in that line). Replaces the 2026-09-17 note. |
| A follow-up question names its subject | `ticket._CONTEXT_QUESTIONS` (`FOLLOW_UP_WITH_CONTEXT`) | 2026-10-30 (3766): "yes" to pets was followed by a bare "What kind, and how many?". pet_detail, children_detail and elderly_detail now open "You mentioned...". |
| A live collection survives a question about our question, and a sibling swap | `intent_classifier.asks_what_we_meant` + `LIVE_COLLECTION_HOLDS` | "i did not understand what is this for ?" carries a "?", so the answer rule let the model's new_hiring replace a live transfer and its answers were cleared. Such a question, or a turn naming no service while the model swaps new_hiring / transfer / transfer_employer, keeps the live flow (a named service or "hire a helper" still switches). |
| Answers are never dropped on a switch between hiring flows | `info_collector.sibling_switch` (`SIBLING_SWITCH_KEEPS_ANSWERS`) | Every answer the new flow also asks is carried with its ask count. |
| "What did you mean?" re-asks the same question | `info_collector.CLARIFY_NOTE` (`CLARIFY_REASKS_PENDING`) | The pending question (`last_question`) goes first, explained in one sentence and asked with its subject; no other question. |
| A bare yes/no to an either/or question means its option | `info_collector._EITHER_OR_MEANING` (`EITHER_OR_YES_NO`) | "yes" to "own room, or sharing?" = own room, "no" = sharing. |
| Stated experience answers "first-timer or experienced" | `info_collector` (`EXPERIENCE_ANSWERS_HIRE_SOURCE`) | `hire_source` filled from a `helper_profile` that states experience; replaces the narrowed question. |
| The direct-hire closing summary is built from the fees document | `info_collector.direct_hire_summary` (`DIRECT_HIRE_FIXED_SUMMARY`) + `guards.with_after_mom_approval` (`CLIENT_DATE_KEPT`) | 2026-10-30: "She cannot start in 5 to 6 weeks because ... 5 to 6 weeks" - the guard swapped the client's "2 weeks" for the span. Heading with her first name; the client's date against her route's timeline (a sentence only when too soon); documents "From you" / "From the helper"; steps per nationality and in-Singapore. English only. |
| "skip" answers an optional question | `info_collector._SKIPS_IT` (`SKIP_IS_AN_ANSWER`) | 2026-10-30: "skip" to the helper's number got "could you share another number?". skip / don't have / not sure / no idea to the optional field we last asked files it "not provided". |
| A nationality the client named is not asked; the name question asks the name only | `info_collector` (`NATIONALITY_FROM_WORDS`, `NO_NATIONALITY_WITH_NAME`) | 2026-10-30: "may I know the helper's full name and nationality?", then the nationality again. `helper_nationality` is filled from the one nationality named in the client's lines for this request; a helper-name reply that asks a nationality becomes the written name question. |
| Each group of a closing summary is numbered from 1 | `guards.numbered_from_one_per_group` (`NUMBER_EACH_GROUP`), on every briefing turn in `info_collector` | "From you" 1-2, "From the helper" 1-3; a label line ending ":" restarts the count. |
| The replacement closing summary is built from the fees document | `info_collector.replacement_summary` (`REPLACEMENT_FIXED_SUMMARY`) | 2026-10-30: a 2-year helper being sent home got "our agent will confirm the exact fee" with no rule and none of her exit steps. Heading with her first name; the package rule (2 replacements within 6 months: $288 inside it, no figure after 6 months, not placed by us, or tenure unknown); a transfer-helper line on ASAP/urgent; "From you" / "About your current helper"; her Work Permit cancelled, flight home, bond discharged, then the new helper's steps. English only. |
| The safety reply carries the reference, 995 and the MOM helpline, and no introduction | `handover_executor.complete_crisis_reply` (`CRISIS_REPLY_COMPLETE`) | 2026-10-30: "hey i was beaten up by my employer please help me" raised CB-2026-0143 (high) but the reply had no reference and nothing for someone injured. Every dispute_assault reply: 999 sentence, then "If you are injured, please call an ambulance on 995." and the MOM helpline 1800-339-5505 (English: fixed text; other languages: the model is told), the reference after the handover sentence, any "I'm Claire" opening removed, still no "anything else?". Supersedes `SAFETY_REPLY_SHOWS_REFERENCE` while on. |
| More crisis phrases force the safety reply without the model | `intent_classifier.CRISIS_PATTERNS` / `crisis_keyword` (`CRISIS_KEYWORDS`), in the classifier override and `matches_assault_keywords` | 2026-10-30: locked in / not allowed out, not given food / starving, passport taken, not paid for months, touched / sexual / harassed, threatened, hit / slapped / beaten / hurt me, suicide / want to die (no self-harm flow exists, so it takes the same safety reply). First person where an employer uses the same words about a helper; "no food" only as none given. English plus a few Bahasa/Tagalog phrases. The model harm check is still the second layer. |
| A helper asking for herself is asked as "you"; the ticket is booked only after our agent confirms; a stated reason is kept; travel sooner than usual is said | `info_collector.for_herself`, `ticket_step_after_confirm`, `names_a_leave_reason` over the request's lines, `leave_timeline_line` (`HELPER_QUESTIONS_SECOND_PERSON`, `TICKET_AFTER_CONFIRM`, `OPENING_ANSWERS_KEPT`, `LEAVE_TIMELINE_CONFLICT`) | Home leave tests 2 Nov: Meera's list said "Which country is she from?"; step 1 said "book Sneaky's air ticket now"; "she is not well" in the opening message was asked again; "this week" against ID ~2 weeks got no comment. Second person on home leave and passport renewal for the helper herself; any numbered ticket step becomes the fixed "Once our agent confirms..." sentence (helper: "you or your employer"); "not well"/health is a reason and the check reads the client's lines for this request; ID 2 / PH 4 weeks, travel sooner -> "It usually takes about N weeks. We'll treat it as urgent, but we can't promise it will be ready by then." replacing the timing line. |

| A helper's complaint is graded on every message, and P1 is never preceded by a question | `complaint_triage.decide_turn` / `assess` / `open_case` / `advance` (`COMPLAINT_TRIAGE_ENABLED`) | Helper and unknown-role chats. A keyword net (`keyword_floor`) holds when the model fails: at least P2, P1 on self-harm, assault, injury or a report happening now. An employer's chat is not graded and keeps its flows, unless the message is a helper's words about "my ma'am" on that phone. An employer's emergency takes the crisis path (`EMPLOYER_EMERGENCY`, `CRISIS_REPLY_COMPLETE`). Highest of several issues; the level never falls. A bare "ya" or the time she gives cannot raise it on the model's word (it re-read the old report in the history, on the real model, and sent the emergency template to a phone someone could see). |
| A complaint's messages are the approved wording | `complaint_templates.py` + `reply_is_fixed` in `run_turn` | No reply guard rewrites them; only the reference is shown as code. A translation must keep 999, 995, A&E and the reference, or the English goes (`translated_ok`). `FORBIDDEN` is asserted over every template and checked on the one model-written answer (P4). The recruiter's number only ever comes from `FCC_CONTACT_NUMBER`; unset, its clause or sentence goes. |
| A complaint ticket exists before the first triage question, and goes on the portal's Complaints tab | `complaint_case.raise_ticket` + `ticket.create(complaint_level=, priority=)` | The portal's rule: `service_type` holds `dispute_salary` or `dispute_assault` (its `tickets_repo._CB_IS_COMPLAINT`), so that is what is stored, by type; `complaint_level` holds P1-P4. Topic key `helper_complaint`, in `ALWAYS_SEPARATE` by its service, so nothing folds into it. No owner (the FCC pool) and it does not pause the chat. Every P1 is created (or, raised to P1, set once) with `workflow_status` escalated, so it stands out until assignment is decided. A "not safe", or any reply to the suicide template that does not plainly say she is safe (`clearly_safe_after_suicide_template`; the rest get the 995 line, once), sets priority high and `workflow_status` escalated with status still `open`: `in_progress` would read as an agent picking it up and quieten the bot. |
| A helper's question about her own rights is answered to her, in the P4 template | `complaint_triage.asks_own_rights` + `nodes/complaint_triage._kb_answer` (`OWN_RIGHTS_QUESTION`) | First person on a helper's or unknown chat, whatever the model graded it; a type inherited from an earlier enquiry does not stop it, an employer record does. An answer about "your helper" is rewritten once, then becomes a P4 ticket. Two sentences, no bold (no reply guard runs on it). On a first message the introduction goes before the template. |
| A time given after NOT-SAFE is saved and answered | `complaint_triage._next_step` (`_GIVES_TIME`, `BEST_TIME_LINE`) | `best_time_to_contact` on the ticket, `FOLLOW_BEST_TIME` sent. "ok" is not a time, whatever the model says. |
| Her name is asked once, only after safety, as its own message | `complaint_triage.name_due` / `reply_name` / `note_name` + `complaint_templates.NAME_QUESTION` (`COMPLAINT_ASK_NAME_ENABLED`) | After the safe line (a clear "safe" / "I'm ok", after P1, NOT-SAFE, the suicide template or the safety question), the P2 template (the no-sleep one after its own question is answered no), the P3 template if she answered safe, or a P4 ticket on her reply after the KB answer. Never with a safety question open, after "not safe", or in a case where "is it safe to chat?" was no. Not asked when she gave it herself ("I'm Maria", "my name is ...") or our candidates file holds it; the WhatsApp profile name never counts. Saved as `captured_info.details.full_name`, with `triage.name_step`. Any reply that is not a name ends it, and the message goes on as before. The safety texts are unchanged. |
| No follow-up goes twice in a row on a case | `complaint_triage.advance` (`SHORT_FOLLOW_UPS`) | A bare ack after FOLLOW_OTHER, or a line that would repeat, becomes `SHORT_REPLY`, the reference once per case. If that would repeat too, nothing is sent and the message stays on the ticket. "You're welcome" only when she thanked us. NOT-SAFE, 995 and P1 lines are never shortened. |
| A rest-day span she gave is reflected, not asked for | `complaint_triage.rest_day_span` + `templates.p3` (`REFLECT_REST_DAYS`) | Replaces only the P3 ask sentence. The salary ask is unchanged: a span is not which months. |
| "I want a job" ends an employer flow at any point | `intent_classifier.seeks_work_herself` (`JOBSEEKER_ANY_POINT`), last of the classifier's rules | First person only, even with an employer record; "she is looking for work", "for my helper", a relay and "work permit" are not it. The new flow keeps her name and nothing else from the enquiry (`info_collector.JOB_SEEKER_KEEPS_NAME_ONLY`). Conversation 4443, CB-2026-0170. |
| A reply that answers nothing is not asked the same question again | `info_collector.not_an_answer` (`NO_QUESTION_TWICE`) | 3+ words, no field filled, no question, one-by-one flow. The next question goes; with none left the field is filed unanswered and the collection closes, raising its ticket. |
| A P1 does not wait on the database or a typing client | `nodes/complaint_triage._ticket_for` (`P1_TICKET_SECONDS`) + `reply_must_send` in `webhook._process_locked` | 3 s, then the template goes without its reference while the ticket retries, and "Your reference is ..." follows. Never held while she is typing, never dropped as a repeat. A chat a human holds gets the same words (`emergency_reply`). |

| What was said on a phone call is never asked again, and never changed | `app/services/call_context.py` (`CALL_CONTEXT_ENABLED`, default off) via `graph.run_turn`, `info_collector._known_from_calls`, `system.build_system_prompt` | Read from `call_details`. Which side is the client is decided by `customer_side`; several conversations or none is `unmatched` with the reason, never a guess. Only allowlisted numbers go to the model. Every item needs a quote found in the transcript, and a fact's quote must be on a line our agent did not say. Facts go in UNDER the client's own words at turn time, so the job never touches a checkpoint; a value the call replaced cannot be extracted back from the old chat line. A newer explicit call beats an older chat value, the older is kept in `call_fact_history`, and the agent gets the note, not the client. Asked about something our team agreed: fixed wording, never ahead of a safety report. A complaint on a call raises its ticket (`source: call`) with nothing pending, and nothing is sent. |
| The question-style offer is replaced by Claire's intro line, then the next question | `info_collector.intro_v2_line` at the old offer's turn (`INTRO_V2_ENABLED`) | Thomas, 15 Nov. No "which would you prefer"; `question_style` becomes "one" and `switches_to_all` still sends the list on request. The question is the field's own text (pairs joined, household follow-up kept). Purpose clauses other than new hire are PENDING THOMAS APPROVAL. |
| An employer's help-type answer gets one acknowledgement sentence, never an assumption | `info_collector.EMPATHY_ACK_NOTE` + `empathy_ack_assumes` / `empathy_fallback` (`EMPATHY_ACK_ENABLED`) | New hire and employer transfer only, on the turn `requirement` is answered. Same model call. A spouse, divorce, death, illness or being alone the client did not say, "I understand", or a model failure sends the fixed fallback. |
| Special needs or routines are asked in place of extra duties | `ticket._SPECIAL_REQUIREMENTS` replacing `special_duties` (`SPECIAL_REQUIREMENTS_Q_ENABLED`) + `info_collector.with_special_requirements_line` | Same place in both employer flows. "Special requirements" on the ticket and in the closing summary; "no" moves on, a bare "yes" is asked once more. The helper's `duties_willing` is unchanged. |
| Nobody is asked how they want updates, nor for an email | `update_channel` dropped from `SERVICE_FIELDS` (`ASK_CONTACT_PREFERENCE` False) | `email` keeps its gate, now always undecided: never asked, still extracted when volunteered. No default value is written. |
| A spouse the client says they do not have is never named | `info_collector.denies_a_spouse` in `household_follow_up` and after the collector's reply (`HOUSEHOLD_NEGATION_FIX_ENABLED`) | "don't have wife", "no husband", "I'm single", "living alone with my kids": no spouse in the household line, and a reply naming one is replaced by the field's question. "my wife and I both work" is unchanged. |
| A job seeker's run of files gets one reply | `info_collector.jobseeker_file_burst` from `graph._classify` + `state.jobseeker_media_at` (`JOBSEEKER_DOCS_REQUEST_ENABLED`) | With her registration ticket open, a file with no text is answered as before; further caption-less files within 30 minutes get no reply and no ticket note. Anyone else's media is unchanged. |
| A job seeker is asked for her documents just before her closing message | `info_collector.JOBSEEKER_DOCS_REQUEST` -> `lead_replies` -> `webhook._process_locked` (`JOBSEEKER_DOCS_REQUEST_ENABLED`) | Fixed text vetted at import, sent as its own message before the reply; translated via `complaint_triage._in_her_language` when she is not writing English. PENDING THOMAS APPROVAL. |
| Clear chat removes everything linked to the number, or nothing | `scripts/full_clear_plan.json` (+ its copy `reset-ui/lib/full-clear-plan.json`), run by `reset-ui/lib/fullClear.ts` and `scripts/full_clear.py` (`RESET_FULL_CLEAR_ENABLED`) | 2026-12-15: Clear chat failed on `employer_match_profile_lead_id_fkey`; the chat went, the lead and its matching data stayed. `leads` has 16 inbound FKs on production, all NO ACTION. One transaction, children first, scoped to the conversation, the leads matched on the last 8 digits (as `lead.find_by_phone`) and the old thread. A row also owned by a case, an employer, an invoice trail or another conversation is kept and its link set to NULL (nullable columns only); invoices and payments are never deleted. A lead held by a NOT NULL link to another conversation (lead flag, lead parties) is left whole and listed. The confirm screen shows table + count from the same plan, read-only; a JSON backup of every touched row is downloaded (UI) or written outside the repo (script). `selfcheck_reset_ui.py` runs it on PGlite with production's FKs, replays the Python twin, and checks the production FK list is covered. |
| The household question is asked in Thomas's words | `ticket.HOUSEHOLD_QUESTION` + `info_collector.household_in_approved_words` (`HOUSEHOLD_Q_V2_ENABLED`) | One by one and in the list. On a first ask the model's paraphrase (live: "...including adults, elderly parents and children?") is replaced by the sentence; a second ask may rephrase, and the "Besides your..." follow-up is left alone. |
| Sending a helper home is its own request, never a replacement intake | `send_back.request_kind` + `intent_classifier._after_the_model` + `SERVICE_FIELDS["send_back"]` (`SEND_BACK_INTENT_ENABLED`) | Thomas's test, 29 Nov: "send back my helper" ran the replacement intake (how long, reason, start date). Now: the KB's own process row quoted (none: left out), then name, helper's name, last day, one ticket filed `replacement` with `topic_key` send_back. Unclear -> "Would you like a replacement helper, or just to send her home?" once. "I don't need a new helper" in a new-hire enquiry is not sending anyone home. The first reply (16 Dec 2026): the opening line, a blank line, "Here's how it works:" and the row as a numbered list, one step per sentence in its own words (`send_back.process_block`, built from the row at runtime), a closing non-step sentence ("Contact Ming Hwee...") as its own paragraph, then the question alone on the last line; a row that does not split cleanly goes as one paragraph. |
| No option list shows the same option twice | `guards.without_duplicate_options` in `run_turn` + `names.is_helper_descriptor` | "Is this replacement for Another Helper, or for another helper?": helper_name had been filed as the descriptor "another helper" and offered back as a known helper. Descriptors are never filed or offered; the guard dedupes any list. |
| "I don't need X" drops X; a question is never asked three times | `corrections.dropped_by` + `state.dropped_services` + `info_collector` third-ask rule (`CORRECTION_GUARD_ENABLED`) | Apologise once, then follow the request or "What can I help you with?". The second ask is rephrased; the third goes to the team ("No problem, I'll pass that one to our team...") and the next question follows. Naming the service again brings it back. |
| "Talk to Shirley" is a handover, never an intake or a helper's name | `staff.staff_requested` + `action_clarifier` kinds `staff` / `staff_reason` (`SPEAK_TO_STAFF_ENABLED`) | Thomas, 29 Nov: "I need to talk to Shirley" got "Our team has completed your direct hire processing, Thomas" (a resolved ticket, read as a status question). Now one ticket with `captured_info.requested_staff`, the reason saved on it next turn, the reference once, assignment unchanged. A completed case never starts an intake for a message not about it. |
| Claire introduces herself once a day | `guards.without_repeat_intro` in `run_turn` + webhook `claire_intro_hours` (`INTRO_ONCE_ENABLED`) | "Hi, I'm Claire..." then "Thanks lucas. I'm Claire, Ming Hwee's AI assistant..." (24 Nov). Within 24 h of her introduction the sentence is removed from later lines, unless the client asks who she is. |
| The client's name comes only from this WhatsApp conversation | `names.valid_client_name` + `intent_classifier._name_question` + `lead.clear_bot_written_name` (`NAME_GUARD_ENABLED`) | Thomas's number was greeted "Lucas" (a lead the bot wrote in an earlier test) and "Thanks not" ("I'm not Lucas"). Lead, case, placement and profile names are never used; not/no/yes/ok/elderly/sure, service words and verbs are not names; names are capitalised. "I'm not X" apologises, removes X (from a bot-written lead too, set to the fallback name since `full_name` is NOT NULL) and asks; "do you know who I am?" is answered honestly. |
| New hire asks the help type, then Thomas's intake message | `info_collector.INTAKE_HELP_QUESTION` / `INTAKE_MESSAGE` / `intake_first_question` (`INTAKE_MSG_V2_ENABLED`) | Replaces the 15 Nov intro and empathy lines for new hire; the last sentence adapts to childcare, eldercare or housework. One empathy sentence only for a personal detail the client gave. Other services: the same structure, PENDING THOMAS APPROVAL. |
| "All at once" sends every missing question, the pending one included | `info_collector` (`switching_to_all`, the final check) (`ALL_AT_ONCE_FIX_ENABLED`) | The bedrooms/bathrooms question (paired with the home question, max_asks 1) was counted out the turn the client asked for the list, and "all at once" itself read as a non-answer. Before the closing summary a required field still missing is asked once. |
| `last_question.text` is what was sent | `info_collector.info_collector` (wrapper) | A rewritten opening (send-back wording, the pass-to-team prefix) made the next turn read the question as never sent and uncount it, so the send-back name question went out three times. |
| "I'm not X" is a denial even when we hold no name | `names.denied_name(name_pending=)` from `intent_classifier._name_question` (`NAME_GUARD_ENABLED`) | Live 16 Dec: on a cleared chat (no lead), "Sorry I'm not Lucas" matched no held name, went to the model and was answered with the help-type question. With our name question pending, a word that is a name makes it a denial: "Sorry about that. May I know your name?". Nothing is "taken back" when nothing was held, so "who am I?" then says we hold no name. "I'm not sure" is not a denial. |
| A bare "ok" with our question pending gets the question again | `intent_classifier._ack_reask` (`ACK_REASK_ENABLED`) | Live 16 Dec: "ok" to the name question was silenced and the chat stopped. Only an acknowledgement `needs_no_reply` would silence, only when our pending question is the last line of the chat (so never after a staff message, a closing or a handover) and the field is still empty. It counts as an ask: a second "ok" goes to the collector, where the third-ask rule passes it to the team. A bare yes/no is unchanged (it already reached the collector). |
| The third ask is the team line and the next question, nothing else | `info_collector._next_question_text` in the wrapper (`CORRECTION_GUARD_ENABLED`) | Live 16 Dec: the line was put in front of the model's whole reply, which explained the dropped question ("I'm asking what kind of help..."). Now the field's written question (pair partner joined, the household follow-up kept); the model's reply only when nothing is asked next. |
| A request to speak to someone is its own ticket topic | `ticket.SPEAK_TO_STAFF` / `staff_description` / `is_staff_ticket` + `ticket_creator` + `action_clarifier` (`SPEAK_TO_STAFF_ENABLED`) | Live 16 Dec (CB-2026-0332): filed as a case enquiry, stored `transfer`, blocking case questions, described "asking about their existing case" on a number with none. Now topic `speak_to_staff` (no classification computes it, so it blocks nothing), stored under `fee_enquiry` whatever the conversation's service (`_ALWAYS_FALLBACK`), never folded into another ticket or folded into, described "Client asked to speak to <Name>. Reason: <their words>." Assignment unchanged. |
| Claire introduces herself on every fixed first reply | `intent_classifier._with_intro` + `info_collector._send_back_reply` | Live 16 Dec: the send-back opening on a cleared chat had no introduction. A fixed reply from the Dec 2026 paths (send-back, its clarifying question, a correction, a name answer) gets "Hi, I'm Claire, Ming Hwee's AI assistant." when Claire has not spoken yet. Under each path's own switch. |
| On a send-back, an unanswered question is asked again before the next | `info_collector` (`not_an_answer` exception) + `send_back.REASK` (`SEND_BACK_INTENT_ENABLED`) | Live 16 Dec: "i do not need her anymore" to the name question moved on to the helper's name (`NO_QUESTION_TWICE`, 3+ words), and the name came a turn later. On send-back only, it is asked again in other words; the third ask still goes to the team. Other flows keep `NO_QUESTION_TWICE`. |
| A send-back in progress is never switched by the model's word alone | `intent_classifier._after_the_model` + `send_back.changes_to_home_leave` (`SEND_BACK_INTENT_ENABLED`) | Live on eb10b39: the client's name "greta" came back `home_leave` (0.94; 0.97-0.99 replayed) and the collector cleared the send-back ("To arrange the home leave...", "which country is Jane from?"). The answer-to-our-question rule did not hold it because `last_bot_line` reads a message's FIRST line, and the multi-line re-ask's first line has no "?". While `service_type` or `collected_service` (the bot's own checkpoint, never the portal column, which drops `send_back`) is send_back, a model `home_leave`, `replacement` or `new_hiring` is held unless the client says she is coming back (home leave, holiday, "come back", not "won't come back") or asks for a new helper; that clear switch also gets past the answer rule. |
| An answer to our question is read against the question wherever it sits in our last message | `guards.pending_question_text` in `answering_our_question` (`ANSWER_READS_WHOLE_MESSAGE_ENABLED`) | Only a message's first line carries "You:", so `last_bot_line` missed the question at the end of a multi-line reply: 19 of 102 question-asking replies in the replays, on eight services (every "Thanks, X. To arrange..." opening, Thomas's intake message, the send-back opening). On those turns any model slip switched the service. The first line is still read as before; the rest counts only when it asks something other than the standing "anything else?" offer, so a closing briefing is not a question to answer. Read by the classifier's answer rule, `route_after_rag`'s money diversion and the collector's question check. |
| No closing message and no ticket until the client confirms what we collected | `app/graph/confirm.py` + `info_collector` (the step before the completion branch) + `intent_classifier._confirm_reply` (`CONFIRM_BEFORE_CLOSE_ENABLED`) | 16 Dec 2026. New hire, direct hire, replacement, both transfers, work permit and passport renewal, home leave, the helper's registration and send-back: the last answer gets "Thanks, <Name>. Here's what I have:", the numbered details (short labels, the client's own answers, `Not provided` for one asked and not answered, nothing filled from our records) and "Is everything correct?". A bare yes / ok / thumbs-up is the confirmation (never silence, never the model) and the closing goes out as before, with the ticket. A change is applied and the list shown again ("Updated."); a detail the change opens is shown as `Not provided`, not asked alone; "no" asks what to change; a question is answered and the confirmation asked again. The third round of changes closes with a `confirmation_note` on the ticket. Complaints, speak-to-staff, fee/salary enquiries and services with no fields close as before. Held in `state.confirmation`, cleared on a switch and by the stale-intake reset. |
| The details list shows the client's own words, never an invented count, and a count correction moves everywhere it applies | `info_collector.client_quotes` / `stated_counts_only` + `state.said_info` + `confirm.own_words` / `reconcile` (`CONFIRM_BEFORE_CLOSE_ENABLED`; the bedroom guard `ALL_AT_ONCE_FIX_ENABLED`) | Live 3766, 16 Dec 2026: "HDB 4 room 2 bathrooms" was listed "HDB 4-5 room" and "2 bedrooms, 2 bathrooms"; "actually 3 kids" left Household "4 adults and 2 kids" and dropped the ages. The extraction (confirming flows only) also returns `_said`, each field's exact words; a quote is kept only if it is in THIS message and only while the field holds the value it came with, and the list shows it (the ticket keeps the filed value). A bedroom/bathroom count not beside that noun in the client's words is not filed. A correction that is only a count is spliced into the old answer; the same old count in another detail moves with it ("I've also changed Household to match"); a household given only as a total is asked once ("Is your household now 7 people?"). Labels distinct per flow ("First-timer or experienced", "Reason for the replacement"...). |
| A helper's registration closes on two fixed messages | `app/graph/candidate_close.py` (`MESSAGE_1`, `message_2`) from `info_collector`, reference by `ticket_creator` (`CANDIDATE_CLOSE_V2_ENABLED`) | 16 Dec 2026 (live CB-2026-0334). After she confirms: what to send us (1-5, the video tips as `•`), then what happens next (1-6) with "Your reference number is <REF>..." once; without a ticket that sentence is left out. Approved text, `reply_is_fixed`, so no list guard renumbers it. English only; a helper mainly not writing English keeps the translated documents request and the model's closing. Her all-at-once list has one question per item (`ALL_AT_ONCE_FIX_ENABLED`). |
| The same safety message goes once per case in 10 minutes | `complaint_triage.safety_once` + `triage.safety_sent` / `safety_added` on the ticket (`SAFETY_TEMPLATE_ONCE`) | Live 17-18 Dec (CB-2026-0343, 0347): "no" and "she hit me" seconds apart ran as two turns, and both sent the full P1 template with the same reference. A P1 reply is must-send, so the webhook's repeat guard let it through. Now a message that would bring back a template sent in the last 10 minutes is added to the case. If it says something new, the reply is the short `SAFETY_ADDED` line, once; otherwise nothing is sent. A different safety template (P1 -> suicide) still goes. Messages inside one grouping wait were already one turn (`debouncer`); this covers a message that lands after the turn started. |
| A send that timed out is not lost and not doubled | `message.send_bot_reply` (`RESEND_AFTER_NO_ECHO`) + `note_echo` from `webhook.handle_outbound`; `typing_time_for` (`TYPING_TIME_CAP`) | 18 Dec, 12:43 UTC: the not-safe reply hit a ReadTimeout after 30 s, was rightly not retried, and the chat went to a human (`bot_error`). Now, after a ReadTimeout, the bot waits up to 10 s for Whapi's from_me echo of that text: if the echo comes, the message was delivered; if not, it is resent once. A second failure still hands the chat over. `typing_time` was not the cause: with the indicator on it is not sent, and otherwise it is 0.5 s (at most 15 s in the client). It is now capped at 5 s. |
| After "safe": what happened, then her name, then the reference message | `complaint_triage._after_safe` / `what_happened_due` / `_finish_kind` + `triage.wh_step` / `ref_due` (`REFERENCE_LAST`, `ASK_WHAT_HAPPENED`) | A P3 "safe" sent the ask and the ticket paragraph together, with the name question as a separate message, so two questions were open at once. A P2 case that went to P1 never asked what happened. Now every path asks what happened once (unless she already said in full), then her name, then the ticket paragraph with the reference. The ticket is still created on her first message. A skipped name, or any other next message, gets the reference message. P4 is unchanged. |
| A question while "safe / not safe" is open is answered | `complaint_triage.asks_a_question` -> `SAFETY_KB` in `nodes/complaint_triage` (`ANSWER_WHILE_SAFETY_PENDING`) | 18 Dec, 3766: "Can my employer keep my passport?" got only "added to your case". Now a question the records answer gets the P4 short answer, then "Are you safe right now? Please reply \"safe\" or \"not safe\"". The same case, no new ticket, and safety is still awaited. With no answer in the records, she gets today's reply. |
| The P1 message asks only for "safe", and a "not safe" after it gets the short line | `complaint_templates.p1_emergency` + `complaint_triage` `NOT_SAFE_SHORT` (`NOT_SAFE_CLOSING_V2_ENABLED`, a setting) | The closing is now "When you are safe, please reply "safe" so we can continue helping you. Your reference is CB-…." and the rest of the template is word for word. "safe" continues the flow as before. "not safe" or a bare "no" after it is added to the case and gets the short "added to your case … call 999" line each time (the case marked urgent), never the full template again. |
| The reference message goes last on every path except suicide | `nodes/complaint_triage` `hold_reference` + `ref_short` (`REFERENCE_LAST_ALL_PATHS`), `SUICIDE_NO_WHAT_HAPPENED` | Live (CB-2026-0349, P2 physical): "This sounds serious … Your reference is" went before the name question. The P2 template and the P4 ticket now go without their reference when her name is asked next. Her name (or her next message, if she skips it) gets the reference: "Your reference is …" after P1/P2, which already said a ticket was issued, or the full ticket paragraph on P3/P4. The P1 message keeps its own reference (its closing names it), and on a case whose P1 message went out nothing after it carries the number: her name gets only the thank-you line, later replies say "your case" (`P1_REFERENCE_ONCE`, decided 18 Dec 2026). The suicide path is as before c1750d3: no "what happened", and its reference as before. The ticket is still raised on her first message. |
| One complaint case per chat while it is open | `complaint_triage._case_still_open` -> `complaint_case.open_ticket` / `ticket_if_open` (`ONE_CASE_WHILE_OPEN`) | Cases are matched by the open `helper_complaint` ticket on this conversation, read fresh each turn into `blocked_topics`. That read "fails open" (an error returns nothing), so a new complaint could open a second ticket. Before a new case is opened, the open ticket is now read again, and the ticket on the checkpoint's case is re-checked. If either is open, the complaint joins it: re-graded if more serious, level history kept. A resolved or deleted ticket is never joined. |
| A complaint re-graded to a safety type is stored as dispute_assault only | `complaint_case.write_through` (`SAFETY_LABEL_REPLACES`) | CB-2026-0349 (P3 verbal -> P2 physical) showed "Salary Dispute" and "Safety Report" together. dispute_salary is now replaced, not added beside. A complaint that stays non-safety keeps dispute_salary. |

`closure.py` is the other half: `needs_no_reply()` decides when to say nothing. It never
silences the first message of a conversation, and never silences a bare yes/no when our
own last line contained a question mark.

---

## 6. Data model (the parts that bite)

**`cb_tickets.service_type` is `text[]`** with a containment CHECK over 11 values. The
bot's vocabulary is wider (13 flows), so `_storable_service()` substitutes an allowed
value and preserves the truth in `captured_info.topic_key` / `enquiry_type`. Never insert
a value outside the 11.

Live constraints, confirmed against the DB:

```
cb_tkt_service_check    service_type <@ ARRAY[new_hiring, direct_hiring, replacement,
                        transfer, renewal, home_leave, passport_renewal, dispute_salary,
                        dispute_assault, fee_enquiry, salary_enquiry]
                        AND cardinality(service_type) > 0
cb_tkt_priority_check   high | medium | low
cb_tkt_status_check     open | in_progress | resolved | closed
cb_tickets_created_lead_id_fkey -> leads(id)   [no ON DELETE SET NULL yet — §9]
```

**`placements` is the only record of "they hired through us."** One row per helper
placed with an employer (`employer_id`, `candidate_id`, `archived_at`, confirmed live
2026-09-03; 6 rows). An `employers` row means the portal holds their details and a
`leads` row means they once enquired — neither is a hire. `contact.count_prior_hires()`
counts the non-archived rows and the webhook puts the number on every turn as
`prior_hires`, which is what stops the hiring flow asking a returning client whether they
have hired before. `cases.case_type` also carries a label like `First-time hire`, but its
full vocabulary is unconfirmed (one row exists), so nothing reads it.

**Passport data lives inside `candidates.biodata`, not in a column.** There is no
passport column on any table — which is exactly why an audit by column name concluded
the data did not exist at all, and was wrong. `biodata` is a jsonb blob the portal
writes, holding `passportExpiry` (ISO, e.g. `2033-09-27`) and `passportNo`, alongside
health, skills, family, education and languages. All 6 candidate rows carry both,
confirmed 2026-09-04. **When you need a field that is not a column, look in `biodata`
before concluding it is missing.**

`contact._passport_expiry()` reads **only** the expiry. `passportNo` is deliberately
never read: anything returned there lands in `collected_info`, which goes into the
model's prompt, and Rule 4a keeps the Singpass block off WhatsApp. The office already
has the number; the client does not need to be told it.

**`placements.candidate_id` is null on most rows** — 2 of 6, live 2026-09-04 — and one
employer holds 4 placements with a single candidate among them. That is why
`get_placed_helper()` returns a helper only when there is exactly one live placement AND
it names a candidate: naming the wrong helper on a ticket is worse than asking.

**`candidates.biodata` IS the matching form.** Its `commitments` block holds the 19
things every helper is profiled on — `share_room`, `no_offday`, `window_clean`,
`wash_car`, `gardening`, `go_marketing`, `hand_wash`, `handle_pork`, `handle_beef`,
`care_newborn`/`children`/`elderly`/`disabled`/`bedridden`, `cook_family`, `long_hours`,
`pet_care`, `use_appliances`, `general_house` — plus `skills` in three groups
(housework, infant_child, elderly_disabled) and `languages` with proficiency. The
`candidates` columns add `age`, `experience_years`, `english_level`, `religion`,
`off_days_per_month`, `asking_salary_cents` and `candidate_type`. **When asked what the
employer flow should collect, this is the form to read** — it is what the office actually
filters on.

**`cases` is the portal's, and every one of its interesting columns is
CHECK-constrained.** Derived by attempting inserts against the live constraints on
2026-09-09 (`scripts/seed_case_testdata.py` re-derives them on demand, so this can be
checked rather than trusted):

```
cases_status_check      active | completed | cancelled | on_hold
                        rejects open, closed, in_progress, new, pending, draft
cases_country_check     PH | ID | MM          rejects "Philippines", "SG", "PHL"
cases_case_type_check   First-time hire | Home leave | Transfer | Renewal |
                        Direct hire | NULL    (see section 9 — two services missing)
current_stage_key       free text, no constraint
```

`cases.placement_id` is **NOT NULL**, so every case hangs off a `placements` row and
there is no direct employer link — which is why `get_cases` reads the two
`converted_case_id` columns as well. The table was **empty on every check made against
it**; the whole layer is written for data that has not arrived yet, which is why the
seeder exists.

**`cb_tickets.complaint_level`** is the portal's (its migration 0133): P1 | P2 | P3 | P4 or null, and
the console only reads it. There are no complaint tables: the Complaints tab is a split of `cb_tickets`
and `call_tickets` on `service_type` (and `category` for a call), see `docs/ticket-management.md` in the
portal repo. A helper complaint's other fields are on `captured_info`: `complaint` (type, her words,
safe_to_chat, safe_status, best time, consent, employer contact, next follow-up, level history) and
`triage` (where the flow has got to), both shown by the portal's drawer. That ticket row is the record
and what the next turn reads. `scripts/sql/cb_complaint_cases_001.sql` (NOT APPLIED) adds a copy with real
columns plus the transcript; `COMPLAINT_CASE_TABLE` writes it, and nothing reads it.

**Phone calls: `call_details` is the source, and the bot only reads it.** RingQ / Cal4Care -> n8n
("Cal4Care Recording URL") -> one row per call, written whole with its transcript (0 of 370 rows updated
after insert, a median 2.5 minutes after the call ended; measured 2026-11-04). `call_id` is a unique uuid,
`tenant_id` is text, RLS on with no policies. `ai_summary` is empty on every row. Labels in `transcript` are
only "Speaker N". `call_from`/`call_to` are NOT clean numbers: an extension, `<caller> (<the dialled line's
last 4>)` (one bracket value on all 128 rows), a staff name, `Anonymous`, `false`. `agent_details` is a number,
an extension or a uuid; a number there is staff. `call_tickets` / `call_ticket_calls` are the portal's (migration
0124): only the few calls n8n turned into tickets (8 rows), joined to `call_details` on `call_id`, read to confirm
a match and never written. `wp_chat_call_logs` is click-to-call from the inbox, with no transcript.
`cb_call_context` (ours, APPLIED on production 2026-11-04; RLS on, no policies, 0 rows while the switch is off) is one row
per call decided, with the analysis and no transcript.

**The bot never closes a ticket.** No code path writes `cb_tickets.status` after insert.
The portal owns resolution.

**`wp_chat_conversations.customer_number` is bare digits and UNIQUE.** Writing E.164
there creates a duplicate conversation — that bug happened, and
`scripts/fix_split_conversations.py` repairs it.

**`leads` / `leads_candidate`** — `branch_id` is NOT NULL with no default, so
`resolve_branch_id()` must succeed or no lead is created. `leads_candidate` has no
`interest_type`, `requirement`, `budget` or `summary` column.

**`branches` holds exactly ONE row: `CHINA TOWN` (code `CT`).** Confirmed live
2026-09-16. That is the whole agency — 101 Upper Cross Street, #03-54, People's Park
Centre, Singapore 058357, which is also the Registered Business Address on the Client
Service Agreement. The system prompt claimed three branches (Jurong, Tampines,
Woodlands) until that date and they exist in no table and no knowledge-base row; the
bot volunteered them to a client and was then asked for an address it could not have.
`resolve_branch_id()` picking "the tenant's HQ" therefore has exactly one candidate.

**Ticket and lead numbers** are read-max-and-increment, retried on duplicate key by
`db.insert_numbered`. Ticket numbers order by `ticket_number`; lead numbers order by
`created_at` — that asymmetry matters (§9).

**RLS does not apply to the bot.** It uses the service-role key and bypasses RLS
entirely. RLS exists only to constrain the portal's anon/authenticated key.

**The KB watcher's tables (migration 015, on production since 2026-10-15, empty)** are kb-admin's and the bot
reads none of them: `cb_kb_sources` (watched pages; removed = `active false`, never
deleted), `cb_kb_source_snapshots` (every fetch: the main text + its normalised SHA-256,
or the error), `cb_kb_drafts` (proposals, `kind` `edit`|`new`, status pending | blocked |
approved | published | rejected | superseded, and the provenance of an approved one:
`source_url`, `source_fetched_at`, `approved_by(_email)`, `approved_at`, `entry_id_after`,
`version_id`; `figure_check` / `figure_confirmed` for a government figure). RLS on, nothing for anon/authenticated/service_role; `kb_admin_reader`
SELECTs, `kb_admin_fn_owner` writes through the functions only. The live KB table gets no
new column; `cb_kb_audit`'s action CHECK gains nine watcher actions. Migration 016 (on production
since 2026-10-16) adds `cb_kb_sources.suggested_pages`/`suggested_at`, `cb_kb_drafts.similar_entries`/
`conflict_check`/`conflict_note`/`conflict_confirmed`, and the audit actions `source_redrafted`,
`source_suggested`.
Migration 017 (on production since 2026-10-16) adds `cb_kb_sources.render`,
`allow_unverified`, `unverified_reason`, `unverified_set_by_email`, `unverified_set_at`,
`cb_kb_source_snapshots.draft_failed`/`draft_error`, `last_status` 'draft_failed', an address
CHECK that allows http:// only on an unverified row, four functions (31 editor functions) and
the audit actions `source_options`, `source_unverified`, `source_draft_failed`. kb-admin detects
it (`watcherSchema17`) and until then behaves exactly as with 016.

---

## 7. Configuration

All settings live in `app/config.py`, loaded from `.env`, **`lru_cache`d — a restart is
required for any change.** `.env` is gitignored, so `git pull` never updates it: edit it
on the server and run `docker compose up -d` (**not** `restart` — restart does not
re-read `env_file`).

Easy to get wrong:

- `BOT_ALLOWED_NUMBERS` — the safety gate. Fails **closed** if malformed. The startup log
  prints the resolved list; trust that, not the file.
- `WHAPI_SENDER_PHONE` — **our own** WhatsApp number, and it does less than the name
  suggests: it drops self-chat messages in `parser.parse_webhook` and stamps
  `to_number`/`from_number` on stored rows for the portal. It authenticates nothing and
  routes nothing — that is `WHAPI_API_TOKEN` plus the webhook registered on the channel.
  So when the agency's number changes, **which of the two happened decides the work**:
  the same Whapi channel re-paired to a new handset keeps its token, its channel id and
  its webhook, and this is the only line that moves (2026-09-11, channel `SPRWMN-VC9N4`);
  a genuinely new channel also needs the new token and the webhook set on it. Confirm by
  comparing the token, not by assuming: `docker compose exec chatbot sh -c 'printenv
  WHAPI_API_TOKEN | tail -c 5'`. **Neither case touches the knowledge base, and that is
  the half that bites** — see the 2026-09-11 change log.
- `WHAPI_WEBHOOK_SECRET` — ours, not Whapi's. It is carried in the URL path
  (`POST /webhook/whapi/{secret}`), which is how the portal's webhook on this channel is
  configured, so a channel change does not require a new one.
- `OPENROUTER_MODEL` — currently `openai/gpt-5.6-luna` (switched from `moonshotai/kimi-k3`
  on 2026-09-03; rollback = set it back and `docker compose up -d`). `llm.py` is
  model-agnostic: it reads this setting, sends `temperature`/`frequency_penalty` and a
  `reasoning` field via `extra_body`, and never sends `budget_tokens`. Provider routing is
  deliberately unconstrained — OpenRouter drops parameters the target provider does not
  accept, and `require_parameters` made every call 404, so **do not reintroduce it**.
  **Use plain `luna`, not `luna-pro`** — the pro slug bakes in `reasoning.mode=pro` (heavy
  thinking billed as output, 7–55s latency), the opposite of a quick-reply bot. (If you
  switch back to Sonnet 5: `off` maps to Anthropic thinking disabled, and `budget_tokens`
  400s there — but `llm.py` sends none.) **All guards were tuned against Kimi's failure
  modes; a new model fails differently — a model change needs a full scenario pass, not a
  spot check.**
- `LLM_REASONING=off` — Luna (like Kimi) is a reasoning model; `off` turns the thinking
  down for fast, far cheaper replies. Whether `off` actually overrides a `-pro` slug's
  baked-in reasoning is untested — another reason to stay on plain `luna`.
- `RAG_SOFT_FLOOR` (0.40) is the real retrieval knob. `RAG_CONFIDENCE_FLOOR` is **dead
  config, read by nothing** — kept only so existing `.env` files still parse.
- `TENANT_ID` must be set or lead and ticket numbering break.
- `APP_ENV_FILE` — which env file settings load (default `.env`). Set it to a whole
  file, never override a few variables: with the file fixed at `.env`, any key a test
  file forgot is filled in from production's. `.env.test` points at the restored test
  copy (`cupwomqvevxravkppuxt`) with WhatsApp blanked.
- `RULES_FROM_DB` (default **false**) — read the pricing rules from `cb_kb_rules`
  instead of `kb_rules.DEFAULTS`. Off is byte-for-byte the old behaviour. Switch on only
  after `selfcheck_kb_prep.py`'s DRIFT check passes against that database. Refreshed
  before each turn, at most once a minute; a failed or invalid read keeps the last
  good set, else the defaults — never "quote everything" or "withhold everything".
- `ADMIN_PREVIEW_SECRET` — header `X-Admin-Preview-Key` for `POST /admin/preview`.
  Empty means the route is **never registered**: 404 whatever the body, and absent
  from the schema. That is production's state (measured 2026-11-04). Setting it there also
  needs a POST-only block in `docs/nginx_allowlist.conf` once that is applied.
- `ADMIN_PREVIEW_PER_MINUTE` (10) — previews run the real model in the live bot's
  one process; over the limit is 429, and a second concurrent preview is 429 too.
- `ENABLE_API_DOCS` (default **false**) — `/docs`, `/redoc`, `/openapi.json`.
  Opt-in rather than keyed on `ENVIRONMENT`, because `ENVIRONMENT` defaults to
  `development` and `.env.example` sets it so.
- `DEBOUNCE_SECONDS` (code default 2) — how long the client must stop typing
  before a turn runs. The server's `.env` had **8**, which was 8 s of every
  ~22 s reply (measured on conversation 4551, 2026-10-08). 3 is the
  recommendation: a reply written while they are still typing is held anyway
  (`debouncer.has_pending`), so a short debounce does not split answers.
- `TURN_TIMING_LOG` (default **true**) — write the per-turn `TURN_TIMING` line
  (`app/timing.py`). False switches it off completely; nothing reads it but
  `scripts/latency_report.py`.
- The 2026-10-12 latency switches, each independent and each `false`/`0` to
  restore the old behaviour exactly:
  - `SMART_DEBOUNCE` (true) + `DEBOUNCE_SHORT_SECONDS` (2.5) — a message that
    ends with "?", has 6+ words or is a transcribed voice note waits the short
    time; anything else waits `DEBOUNCE_SECONDS` (6 on the server now).
  - `DEBOUNCE_AFTER_OUR_QUESTION` (true) — a reply to the question our last
    message asked also gets the short wait, however short, unless it is a bare
    greeting or trails off ("," / and / or / but / also / "..."). Our last reply
    per number is held in memory (`message.last_bot_reply`), so after a restart
    the rule above applies until we have sent something.
  - `TYPING_INDICATOR` (true), `TYPING_REFRESH_SECONDS` (20),
    `TYPING_MAX_SECONDS` (120) — `app/whapi/typing.py`.
  - `SHORT_SEND_TYPING` (true) + `SEND_TYPING_SECONDS` (0.5) — how long Whapi
    holds a reply showing "typing" before delivering it. Off is the old
    `max(1, min(len // 25, 2))` seconds.
  - `EMBED_CACHE_SIZE` (256) — query embeddings remembered by `rag.embed_query`.
  - `LLM_CALL_TIMEOUTS` (true) — `llm.LLM_TIMEOUTS` per purpose with one
    immediate retry; off is the old single 45 s timeout and the OpenAI
    client's two backed-off retries.
- `HANDOVER_REFERENCE` (true) — the ticket's CB-YYYY-NNNN in the handover
  sentence and in the parked-topic chase replies (`app/graph/reference.py`).
  False is the old wording. The safety reply is separately off, by constant.
  Step 2b's three switches are constants, each `False` for the Step 2
  behaviour: `blocked_topic_responder.REFERENCE_ON_EVERY_PARKED_REPLY`,
  `intent_classifier.DETAIL_STAYS_ON_PARKED_TOPIC`,
  `info_collector.REMEMBER_NAMED_HELPERS`.
  Step 2c's two, each `False` for the Step 2b behaviour:
  `info_collector.BRIEFING_FETCHES_ITS_OWN_RECORDS`,
  `graph.NO_TAG_BEFORE_POSSESSIVE`.
  Step 1d's two, each `False` for the Step 2c behaviour:
  `message.SEND_WITHOUT_TYPING_TIME` (no Whapi `typing_time` while the
  typing indicator is on), `graph.PREFETCH_SEARCH_EMBEDDING`.
  Step 2d's one, `False` for the Step 1d behaviour:
  `intent_classifier.CHASE_BEFORE_NOTE`.
  Step 3's one, `False` for the Step 2d behaviour (English keywords only):
  `intent_classifier.NON_ENGLISH_HARM_CHECK`.
  Step 2e's one, `False` for the bracket "(reference CB-...)" form:
  `reference.REFERENCE_AS_SENTENCE`.
  Step 4's one, `False` for the Step 2e behaviour (the prompt note alone):
  `guards.NATIONALITY_FEE_GUARD`.
  Step 4b's two, each `False` for the Step 4 behaviour:
  `lead.FEE_NATIONALITY_FROM_TICKET` (the parked ticket as the third source),
  `guards.NO_APPROXIMATE_WITHOUT_FIGURE` (Step 5 item 17).
  Step 5a's one, `False` for the Step 4b behaviour (the reply as the node
  wrote it): `guards.STRAY_SCRIPT_GUARD`.
  Step 5 Batch B's six, each `False` for the Step 5a behaviour:
  `style.ONE_QUESTION_STYLE` (item 1), `templates.NO_DEPENDS_ON_THE_CASE`
  (item 3), `blocked_topic_responder.NO_UNDELIVERED_PROMISES` (item 4),
  `guards.FIRST_HELPER_CONDITIONAL` (item 9, the guard and the style line),
  `info_collector.ASK_ONCE_ABOUT_KNOWN_HELPER` (item 11),
  `guards.NO_APPROXIMATE_COST_ANYWHERE` (item 17). The first three pick their
  text at import, so they take effect on a restart like any code change.
  Step 5 Batch B2's switches, each `False` for the Batch B behaviour:
  `ticket.TICKET_NUMBER_COUNTER` (item 1; also needs
  `scripts/sql/ticket_number_001_counter.sql` applied),
  `guards.FIXED_FEE_STATED_PLAINLY` (item 2; the guard and the four prompt lines),
  `guards.WHY_THE_PRICE_EXPLAINED` (item 3),
  `guards.TIDY_HELPER_NAME_CASE` (item 4),
  `guards.CARING_LINE_FOR_FAMILY_MATTERS` (item 5),
  `guards.NO_REINTRODUCTION` (item 6),
  `guards.VALIDATE_PHONE_NUMBERS` (item 7).
  Step 5 Batch C's switches, each `False` for the Batch B2 behaviour:
  `info_collector.REPLY_ASKS_ITS_QUESTION` (item 6),
  `info_collector.REST_DAY_RULE` (item 7),
  `info_collector.HIRE_SOURCE_NOT_TRANSFER` (item 10),
  `info_collector.TIMELINE_MISMATCH` (item 8),
  `guards.CONDITIONAL_FEE_ONLY_IF_ASKED` (item 12).
  Step 5 Batch E's switches, each `False` for the Batch C behaviour:
  `info_collector.LEAVE_REASON_ASKED` (item 1),
  `guards.WHY_THE_PRICE_EVERY_PATH` (item 2),
  `info_collector.LEAVE_DATES_ASKED` (item 3),
  `info_collector.SIDE_QUESTION_KEEPS_PENDING` (item 4),
  `info_collector.DIRECT_HIRE_TIMELINE_MISMATCH` (item 5),
  `guards.NO_REINTRODUCTION_ANYWHERE` and `info_collector.NO_NAME_REASK` (item 6),
  `guards.CARING_LINE_ONCE` (item 7),
  `parser.INBOUND_RECEIPT_LOG` (item 8, logging only),
  `info_collector.REST_DAY_PUSHBACK` (item 9),
  `intent_classifier.REST_DAY_PUSHBACK_STAYS` (item 10),
  `info_collector.SHORT_RELIGION_QUESTION` (item 11).
  Step 5 Batch F's switches, each `False` for the Batch E behaviour:
  `templates.TIMING_IN_CLIENT_WORDS` and `info_collector.CLIENT_TIMING_WORDS`
  (item 1), `guards.NO_BARE_NAME_OPENING` (item 2),
  `handover_executor.SAFETY_REPLY_NO_NAME` (item 4),
  `language.INDONESIAN_NOT_MALAY` (item 5), `reference.REFERENCE_AS_CODE`
  (item 6).
  Step 6 parts 1-3's two, each `False` for the Batch F behaviour:
  `ticket.PAIRED_QUESTIONS` (a Field's `ask_with` partner asked in the same
  message; no Field sets one yet) and `style.ONE_TOPIC_RULE` (rule 8 and the
  style guide say one topic per message, read by system.py too).
  Batch G and Step 6 parts 4, 6c and 6b, each `False` for the earlier
  behaviour: `ticket.THIRD_PARTY_EMPLOYER_RELAY` (F3: an employer relaying a
  helper is handed over), `ticket.APPROVED_PAIRS_WIRED` (the approved pairs),
  `info_collector.QUESTION_STYLE_OFFER` and `QUESTION_STYLE_OFFER_SHORT` (the
  one-by-one / all-at-once choice; the second covers work permit and passport
  renewal), `info_collector.SPECULATIVE_EXTRACTION` (extraction beside the
  classifier).
  Batch G (2026-10-15), each `False` for the Step 6 behaviour:
  `checkpointer.RETRY_ON_DEAD_CONNECTION` and `handover.DISTINCT_CRASH_REASON`
  (G1), `info_collector.WELCOME_BEFORE_STYLE_OFFER` (G2, with
  `STYLE_OFFER_AFTER_WELCOME_MIN_MISSING` = 4), `info_collector.STRICTLY_AFTER_BREAK`
  (G3), `guards.NO_CASE_NUMBER_READ_OUT` (G4), `info_collector.CONFIRM_CANDIDATE_NAME`
  (G5), `info_collector.CANDIDATE_COUNTRY_ON_FILE` (G6),
  `info_collector.CANDIDATE_WELCOME_BACK` (G7). `STRICTLY_AFTER_BREAK` is now
  `False` (decision F, 2026-10-15: 6 hours or more).
  Fees document (2026-10-15), `False` for the earlier behaviour:
  `guards.NO_UNHELD_TIMELINE` (no lead time on a Myanmar home leave).
  Section 9.44 (2026-10-15), `False` for the Batch G behaviour:
  `info_collector.ONE_QUESTION_MARK` (one question mark per collector message).
  Thomas's removals (2026-10-15), each `False` now and `True` to ask that
  question again (removed on his instruction; do not reintroduce unless he
  asks): `ticket.ASK_LANGUAGES`, `ticket.ASK_RELIGION`, `ticket.ASK_COOKING`
  (also re-pairs cooking + special_duties), `ticket.ASK_HOUSE_RULES`.
  Thomas's wording decisions (2026-10-15), each `True` for the new wording and
  `False` for the old question: `ticket.CONTACT_NUMBER_FROM_WHATSAPP`,
  `ticket.WHICH_DUTIES_WORDING`, `ticket.SALARY_AS_A_FIGURE`,
  `ticket.NATIONALITY_AS_A_CHOICE`.
  `guards.LIST_ANSWER_IS_AN_ANSWER` (2026-10-15), `False` for the Step 6c
  behaviour (answers to the all-at-once list not read as answers).
  Phone-test fixes (2026-10-16), each `False` for the earlier behaviour:
  `intent_classifier.THIRD_PARTY_RELAY_ANY_SENDER` (a relay from any sender is
  handed over), `info_collector.LIST_LINE_NAMES` (name fields read line by line
  from a reply to the list), `info_collector.NAME_FROM_REPLY` (the typed name
  taken when the extractor misses it), `info_collector.HELPER_PLACE_FROM_WORDS`
  (where the client says the helper is answers the direct-hire route question),
  `info_collector.NO_PERFECT_LEAD_IN` (no "Perfect —" lead-in),
  `info_collector.REASK_PAIR_PARTNER` (the unanswered half of a combined
  question is asked once more).
  Go-live guard (2026-10-23), each `False` for the earlier behaviour:
  `webhook.HUMAN_IDLE_GATE`, `webhook.INTERNAL_NUMBERS_SILENT`,
  `webhook.QUOTED_HUMAN_REPLY_PAUSES`, `webhook.TICKET_PICKUP_PAUSES`,
  `graph.STALE_INTAKE_RESET`, `intent_classifier.ACKS_NEVER_ANSWER`,
  `guards.CONFIRMATION_IS_FOLLOW_UP`, `guards.HELPER_RIGHTS_SELF_ID`. Settings:
  `HUMAN_IDLE_MINUTES` (30), `INTAKE_STALE_HOURS` (6), `INTERNAL_NUMBERS`
  (empty; owner/staff numbers, comma-separated, never in code).
  `parser.RECEIPT_LOG_CHAT_KIND` (2026-10-23): the receipt line also says
  chat=phone/lid/group/broadcast/other, never the id.
  2026-10-28, each `False` for the earlier behaviour:
  `clarify.VAGUE_ACTION_CLARIFY`, `ticket.TRUE_TOPIC_LABEL`,
  `templates.NAME_TOPIC_AS_GIVEN`, `intent_classifier.HIRE_IS_NEW_HIRE`,
  `rag_retriever.SERVICE_ROWS_FIRST`, `response_generator.HIRING_DOCUMENTS_GROUPED`,
  `guards.NUMBERED_ITEMS_ON_OWN_LINES`.
  2026-10-29, each `False` for the earlier behaviour:
  `clarify.CALL_REQUEST_DIRECT`, `guards.FRIENDLIER_LIST_WORDING`,
  `ticket.HELPER_OPTIONS_SECOND_PERSON`,
  `intent_classifier.JOBSEEKER_SPEAKS_FOR_HERSELF`.
  2026-10-29 (Xing Chain), each `False` for the earlier behaviour:
  `info_collector.STYLE_SWITCH_ANY_TIME`, `info_collector.CLOSING_SUMMARY_ALWAYS`,
  `info_collector.PARTIAL_ANSWER_FOLLOW_UP`, `info_collector.GENTLE_WORKLOAD_NOTE`.
  2026-10-30 (VD transfer), each `False` for the earlier behaviour:
  `ticket.FOLLOW_UP_WITH_CONTEXT`, `intent_classifier.LIVE_COLLECTION_HOLDS`,
  `info_collector.SIBLING_SWITCH_KEEPS_ANSWERS`, `info_collector.CLARIFY_REASKS_PENDING`,
  `info_collector.EITHER_OR_YES_NO`, `info_collector.EXPERIENCE_ANSWERS_HIRE_SOURCE`.
  2026-10-30 (direct-hire summary), each `False` for the earlier behaviour:
  `info_collector.DIRECT_HIRE_FIXED_SUMMARY`, `guards.CLIENT_DATE_KEPT`.
  2026-10-30 (direct-hire intake), each `False` for the earlier behaviour:
  `info_collector.SKIP_IS_AN_ANSWER`, `info_collector.NATIONALITY_FROM_WORDS`,
  `info_collector.NO_NATIONALITY_WITH_NAME`, `guards.NUMBER_EACH_GROUP`.
  2026-10-30 (replacement summary), `False` for the model-written summary:
  `info_collector.REPLACEMENT_FIXED_SUMMARY`.
  2026-10-30 (crisis reply), `False` for the earlier safety reply:
  `handover_executor.CRISIS_REPLY_COMPLETE`.
  2026-10-30 (crisis keywords), `False` for ASSAULT_PATTERNS alone:
  `intent_classifier.CRISIS_KEYWORDS`.
  2026-11-02 (home leave), each `False` for the earlier behaviour:
  `info_collector.HELPER_QUESTIONS_SECOND_PERSON`, `info_collector.TICKET_AFTER_CONFIRM`,
  `info_collector.OPENING_ANSWERS_KEPT`, `info_collector.LEAVE_TIMELINE_CONFLICT`.
  2026-11-02 (phone test), `False` for the earlier behaviour:
  `info_collector.OWN_LEAVE_COLLOQUIAL` ("i wanna go home" is the helper herself).
  2026-11-02 (phone test 8:08 PM), each `False` for the earlier behaviour:
  `info_collector.BRIEFING_FEE_THIS_TURN`, `info_collector.URGENT_SENTENCE_ONLY`.
  2026-11-04 (PM's test), each `False` for the earlier behaviour:
  `complaint_templates.WARM_WORDING`, `complaint_triage.OWN_RIGHTS_QUESTION`,
  `complaint_triage.BEST_TIME_LINE`, `complaint_triage.SHORT_FOLLOW_UPS`,
  `complaint_triage.REFLECT_REST_DAYS`, `intent_classifier.JOBSEEKER_ANY_POINT`,
  `info_collector.NO_QUESTION_TWICE`, `info_collector.JOB_SEEKER_KEEPS_NAME_ONLY`.
  Thomas's review of 15 Nov (built 2026-11-19), each with the new behaviour as its default
  and the other value restoring the earlier behaviour exactly:
  `info_collector.INTRO_V2_ENABLED` (True: Claire's intro line in place of the question-style
  offer), `info_collector.EMPATHY_ACK_ENABLED` (True: the warm acknowledgement after an
  employer's help-type answer), `ticket.SPECIAL_REQUIREMENTS_Q_ENABLED` (True: the
  special-requirements question in place of the employer's extra-duties question),
  `ticket.ASK_CONTACT_PREFERENCE` (False: the update-channel and email questions are asked in
  no flow; True asks them again), `info_collector.JOBSEEKER_DOCS_REQUEST_ENABLED` (True: a job
  seeker's document request before her closing message; also makes a job seeker's further
  files within 30 minutes silent), `info_collector.HOUSEHOLD_NEGATION_FIX_ENABLED` (True: a
  spouse the client denied is never named). **Since 2026-11-19 all six are settings** read once
  at import from env: `INTRO_V2_ENABLED`, `EMPATHY_ACK_ENABLED`,
  `SPECIAL_REQUIREMENTS_Q_ENABLED`, `ASK_CONTACT_PREFERENCE`,
  `JOBSEEKER_DOCS_REQUEST_ENABLED`, `HOUSEHOLD_NEGATION_FIX_ENABLED` (`app/config.py`; unset
  = the defaults above, so no `.env` change is needed; a change needs `docker compose up -d`).
  Thomas's testing of 29 Nov - 15 Dec (built 2026-12-15), settings read from env at import,
  each default true and `false` restoring the earlier behaviour exactly (verified: all eight off
  = the baseline replays and all 265 smoke states byte for byte): `HOUSEHOLD_Q_V2_ENABLED`,
  `SEND_BACK_INTENT_ENABLED` (also the duplicate-options guard), `CORRECTION_GUARD_ENABLED`,
  `SPEAK_TO_STAFF_ENABLED`, `INTRO_ONCE_ENABLED`, `NAME_GUARD_ENABLED`,
  `INTAKE_MSG_V2_ENABLED`, `ALL_AT_ONCE_FIX_ENABLED`. Unset = on; no `.env` change needed.
  Live test of 16 Dec (built 2026-12-16): the fixes sit behind the switches above, plus one new
  setting, `ACK_REASK_ENABLED` (default true; `false` = a bare "ok" is silent whatever is
  pending, as before). Verified: every switch off = the baseline replays (27, the five live
  chats included) and all 265 smoke states, byte for byte. The send-back hold of the same
  day (a model `home_leave` never ends a send-back in progress) is under
  `SEND_BACK_INTENT_ENABLED`; no new setting. `ANSWER_READS_WHOLE_MESSAGE_ENABLED` (default
  true; `false` = the answer rule reads only the first line of our last message, as before).
  The same day, two more settings, default true: `CONFIRM_BEFORE_CLOSE_ENABLED` (`false` = the
  closing and the ticket on the last answer, no details summary, as before) and
  `CANDIDATE_CLOSE_V2_ENABLED` (`false` = a job seeker's documents request and the
  model-written closing, as before). Verified: both off = the 72b3b98 replays and smoke states
  byte for byte; with every switch off as well, the all-off baseline.
  Helper-complaint live tests of 17-18 Dec (built 2026-12-18): module constants, default True,
  each False = the behaviour before. `complaint_triage.SAFETY_TEMPLATE_ONCE` (with
  `SAFETY_WINDOW_SECONDS` 600), `complaint_triage.REFERENCE_LAST`,
  `complaint_triage.ASK_WHAT_HAPPENED`, `complaint_triage.ANSWER_WHILE_SAFETY_PENDING`,
  `message.RESEND_AFTER_NO_ECHO` (with `ECHO_WAIT_SECONDS` 10) and `message.TYPING_TIME_CAP`
  (with `MAX_TYPING_SECONDS` 5). Verified: all six off = the 7d15b30 complaint replays, ticket
  data included.
  Follow-ups on c1750d3 (built 2026-12-18), default True, False = the c1750d3 behaviour:
  the setting `NOT_SAFE_CLOSING_V2_ENABLED` (env, `app/config.py`), and the constants
  `complaint_triage.SUICIDE_NO_WHAT_HAPPENED`, `complaint_triage.REFERENCE_LAST_ALL_PATHS`,
  `complaint_triage.ONE_CASE_WHILE_OPEN` and `complaint_case.SAFETY_LABEL_REPLACES`.
  Verified: all five off = the c1750d3 complaint replays (timestamps masked).
  The P1 decision of 18 Dec, default True, False = the d1a8458 behaviour:
  `complaint_triage.P1_REFERENCE_ONCE` (the reference only in the P1 message).
  2026-11-05, `False` for the wording Thomas approved on 2 Nov:
  `complaint_templates.WARM_P1_WORDING`.
  2026-11-04, `False` for the earlier behaviour:
  `graph.REQUIRE_DURABLE_CHECKPOINTER` (any checkpointer failure falls back to memory),
  `health.CHECKPOINTER_IN_READY` (`/health/ready` does not report the checkpointer),
  `debouncer.DRAIN_ON_SHUTDOWN` (shutdown discards waiting messages),
  `health.CRITICAL_CHECKS_ONLY` (any failing check makes `/health/ready` degraded),
  `recovery.BATCH_ONLY_INSIDE_WINDOW` (the scan batches everything since our last outbound),
  `recovery.LID_SHAPE_NOT_NAME` (the scan skips rows named after their own number),
  `health.WHAPI_CHANNEL_IN_READY` (`/health/ready` does not ask Whapi about the channel),
  `health.WARNINGS_PRIVATE` (`warnings` in the public body),
  `forwarded.NGINX_ONLY_FORWARDED` (forwarded headers believed from anyone),
  `llm.FIRST_JSON_OBJECT` (a reply with more after its first object is a failure),
  `suggest.llm.RETRY_UNPARSABLE` (an unreadable suggest reply is an `llm_error` at once).
  Settings: `HEALTH_DETAILS_KEY` (empty; the `X-Health-Key` value that shows `warnings`),
  `FORWARDED_ALLOW_IPS` (empty; only if nginx does not arrive from the default gateway;
  read from the process environment, and `*` is ignored).
- **kb-admin's KB watcher (Vercel env, not the bot's .env), all off by default:**
  `KB_SOURCES_ENABLED` (exactly `true`: the Watched pages / review pages and Fetch now;
  needs the editor settings and migration 015), `KB_ADMIN_LLM_API_KEY` (OpenRouter;
  empty = the embedding key if it is an OpenRouter key), `KB_ADMIN_DRAFT_MODEL` (default
  `openai/gpt-5.6-luna`, the bot's), `WATCHER_ENABLED` (the schedule), `WATCHER_INTERVAL_DAYS`
  (7), `CRON_SECRET` (32+, Vercel sends it), `KB_WATCHER_ACTOR_ID` (an active editor whose
  access the scheduled run uses for the read-only live search), `KB_RENDER_URL` (https) +
  `KB_RENDER_SECRET` (32+, the same as render-service's `RENDER_SECRET`; both or neither:
  the page renderer for JavaScript-built pages). A malformed value refuses
  to start; a missing one leaves that part off with a logged reason.
  Code switches (2026-10-16, each `false` for the earlier behaviour, all needing 017):
  `pipeline.RENDER_PER_SOURCE`, `pipeline.RETRY_FAILED_DRAFTS`,
  `fetcher.UNVERIFIED_SOURCES`, `language.NON_ENGLISH_PAGES`. render-service:
  `RENDER_ALLOWED_HOSTS` (default `kemlu.go.id`; `*` = any public host).
- `COMPLAINT_TRIAGE_ENABLED` (default **true**) - the helper complaint flow. False brings the single
  crisis reply back exactly, on every path. `FCC_CONTACT_NUMBER` - the recruiter's number in its
  messages, read only from here; **unset, the clause is dropped, so set it on the server.**
  `WORKING_DAYS` (Mon,Tue,Wed,Thu,Fri) and `PUBLIC_HOLIDAYS` (comma-separated ISO dates, empty) decide
  `next_followup_date`. `COMPLAINT_CASE_TABLE` (default **false**) - copy each case to
  `cb_complaint_cases`; only after that migration is applied. `COMPLAINT_ASK_NAME_ENABLED`
  (default **true**, 2026-11-19) - ask her name once, after safety; false = no name question and
  no name on the ticket, exactly as before.
- `CALL_CONTEXT_ENABLED` (default **false**) — carry phone calls into WhatsApp
  (`app/services/call_context.py`). `scripts/sql/cb_call_context_001.sql` is applied on production (2026-11-04). Before
  switching on: put any of our own lines that are not agents' numbers in `CALL_CONTEXT_AGENCY_NUMBERS`. With the table
  missing no call is claimed, so nothing goes to the model, and each run logs an error.
  `CALL_CONTEXT_POLL_MINUTES` (5), `CALL_CONTEXT_MAX_WAIT_HOURS` (24, given up on with no transcript),
  `CALL_CONTEXT_LOOKBACK_HOURS` (48: how far back a run looks, so switching on does not read every old call).
  Only numbers `BOT_ALLOWED_NUMBERS` lets the bot talk to are analysed.
- `RESET_FULL_CLEAR_ENABLED` (default **true**; reset-ui on Vercel and `scripts/reset_conversation.py`,
  read from the environment) - Clear chat clears every row linked to the number in one transaction.
  `false` restores the older per-table reset exactly. reset-ui needs `SUPABASE_DB_URL` for it (without it the
  older reset runs). reset-ui's `RESET_ALLOWED_NUMBERS` is required: unset or empty refuses every clear. The script now refuses a number not in `BOT_ALLOWED_NUMBERS` unless `--allow-any-number`,
  and with the switch on only previews until `--yes`.
- `STARTUP_RECOVERY_SCAN` (default **false**) — answer, once at startup, messages a crash
  left unanswered (`app/services/recovery.py`). Before switching on: apply
  `scripts/sql/recovery_001_claims.sql`, confirm `WHAPI_SENDER_PHONE` is right (the scan
  refuses without it, and uses it to ignore other channels), and try it on a test number
  with the allowlist in force. With the table missing it sends nothing and logs an error.
- `RECORD_REPLACED_THREADS` (default **false**) — note each thread a conversation stops using,
  for pruning later (section 9.50). Order: apply `scripts/sql/replaced_threads_001_create.sql`,
  set this, `docker compose up -d`, then run `scripts/backfill_replaced_threads.py --apply
  --expect-ref <ref>`. With the table missing, every replaced thread logs an error and the turn
  carries on.
- **`POST /internal/suggest` settings are read from the process environment, not
  `app/config.py`** (`app/suggest/settings.py`). In Docker, `env_file` puts `.env` there;
  locally they must be exported in the shell. `SUGGEST_SECRET`: empty means the route is
  never registered (404, absent from the schema). `SUGGEST_MODEL` (default
  `openai/gpt-6-luna`, deliberately not the bot's `OPENROUTER_MODEL`),
  `SUGGEST_MAX_CONCURRENCY` (2; over that is 429 at once), `SUGGEST_TIMEOUT_SECONDS` (25;
  past that is 504). Steps in `docs/DEPLOY_SUGGESTED_REPLIES.md`. Whether the server has
  the secret set is not recorded in this repo; check by counting, never by printing it.
- **Help (`app/help/`) settings are read from the process environment too**
  (`app/help/settings.py`), never from `app/config.py`, and never change Claire's.
  `HELP_SECRET`: empty means every Help route answers 404 (the health route still answers).
  `HELP_MODEL` (empty = `OPENROUTER_MODEL`), `HELP_MAX_CONCURRENCY` (4; over that is 429 at
  once), `HELP_TIMEOUT_SECONDS` (20; past that is 504), `HELP_PLANNER_TIMEOUT_SECONDS` (6;
  past that the last message is searched as it is), `HELP_HISTORY_TURNS` (10),
  `HELP_MATCH_COUNT` (8). The body cap (32 KB) and message limits are constants. An empty
  value takes the default. The nginx block (`docs/nginx_help_location.conf`, already added
  to `docs/nginx_allowlist.conf`) caps the body at 32k too.
- `HISTORY_LIMIT` (40) — past messages loaded into each prompt. The `.env` value
  **overrides** the code default, so bumping the default alone changes nothing on a box
  whose `.env` pins it. Collected fields persist in the checkpoint independently; this is
  only the free-text window.

---

## 8. Persona and language (current behaviour)

**Claire, Ming Hwee's AI assistant.** She introduces herself on the first message and
answers honestly when asked whether she is an AI. She must not hide behind it ("I'm only
an AI so I can't help" is banned) and must not raise it again unprompted.

**Handovers are announced**, not hidden: *"I've passed this to our team, a live agent
will connect with you shortly"*, followed by an offer to help with anything else. The one
exception is a harm report — no "anything else?" after someone reports violence (rule 2b;
`ASSAULT_FALLBACK_REPLY` is verified not to contain it).

**Any language in, same language out** (rule 12). Numbers always in Western digits (12b),
and `Claire` / `Ming Hwee` always in the Latin alphabet in every script. A **short or
ambiguous message never switches the language** (rule 12d): a name, a number, "yes",
"hiring" keeps the conversation in whatever language it was in. This exists because the
model flipped a running English chat to Mandarin on a one-word reply ("hiring") — and the
strongest foreign-language signal in the whole context was **our own prompt**. The
system prompt therefore now contains **no non-Latin script at all**: the anti-calque and
Latin-alphabet rules describe the wrong output ("never in Chinese characters") instead of
printing an example of it. Keep it that way — do not paste CJK/Devanagari/Burmese literals
back into `system.py`.

**Claire is the bot's name, never the client's** (rule 1b). With the persona change, when
`full_name` is unknown the only name in the prompt is Claire's, and the model addressed a
client as "Claire". The rule forbids using its own name where the client's belongs; if it
does not know the name, it uses none.

**Agent-facing data stays English** even when the conversation is not: extraction values
and lead summaries are written in English because Singapore staff read them off a ticket.

**"Transfer" is split by contact type** (`resolve_service`). The `transfer` field list is
written for the *helper* (her permit expiry, her employer's consent, her availability), so
only a `candidate` keeps it. An **employer** who says "transfer" resolves to
**`transfer_employer`** — its own service with its own short, employer-answerable field
list, whose first question disambiguates the two opposite things an employer can mean
(taking a transfer helper *on* vs *releasing* their own). `transfer` is not in
`_CONTACT_BY_INTENT` (forcing every transfer to `employer` is what put an employer into
the helper's questionnaire); it is an employer *fallback* instead, so a genuine job-seeker
can still be tagged a candidate.

> **Why `transfer_employer` is a separate service and not a remap onto `new_hiring`:**
> the blocked-topic key *is* the service key. The first version of this fix mapped an
> employer's transfer onto `new_hiring`, so once a hiring ticket existed, "I also want a
> transfer" computed the **same** topic key — the graph read a brand-new request as a
> follow-up on the parked hiring topic and replied "a live agent will connect with you
> shortly" indefinitely, collecting nothing (live, 2026-09-02). Any future "route service
> A into service B's questions" must keep its own key, or it inherits B's parked topic.
> `transfer_employer` is not one of the 11 values `cb_tkt_service_check` allows, so
> `TICKET_SERVICE_FALLBACK` files it under `transfer` with the true key in
> `captured_info.topic_key`; it is in `EMPLOYER_LEAD_SERVICES` so it still opens a lead.

---

## 9. Known issues (verified, not yet fixed)

Ordered by what will hurt first.

1. **RESOLVED 2026-10-08 - see the change log.** Round robin = every active `sales`
   profile (`assignment_001`); profile ↔ portal login in our own `cb_agent_portal_users`
   (`assignment_002`), so `wp_chat_users.profile_id` is left empty and untouched. **Re-run
   both files, in order, whenever the sales team changes.** `scripts/seed_assignment.sql`
   is stale (old ids) and superseded by those two.
2. **English-only safety nets, now that Claire replies in any language.**
   `ASSAULT_PATTERNS` — and therefore `emergency_override` in `webhook.py`, the
   out-of-hours path — will not fire on a harm report in Hindi or Burmese. The LLM
   classifier still catches it, but the deterministic net is gone. Same for
   `HUMAN_REQUEST_PATTERNS`, `closure.py`, and the `blocked_topic_responder` regexes.
   **The harm half is covered since 2026-10-13 (Phase 3 Step 3):** a message not
   mainly in English always gets the harm check, in the graph and out of hours
   (`NON_ENGLISH_HARM_CHECK`). Still English-only: the human-request, closure and
   blocked-topic regexes, and a harm report in mixed English with none of the
   keywords and no foreign function word.
3. **§1B is enforced per-table.** `create_if_absent` calls `find_by_phone(phone, kind)`
   (one table) while the webhook looks up unscoped (both). One phone can end up with both
   an employer and a candidate lead, and the two paths disagree about whether a lead
   exists.
4. **A second ticket overwrites the first enquiry's lead data.** `created_lead_id`
   persists for the life of the thread, so every later completed collection re-runs
   `_finish_lead` and rewrites `interest_type`, `requirement` and `summary` from the new
   topic.
5. **`cb_tickets_created_lead_id_fkey` has no `ON DELETE SET NULL`.** Migration written
   (`scripts/ticket_lead_fk_set_null.sql`), not applied. Until then, deleting a lead a
   ticket references fails with an FK error.
6. **`next_lead_number` orders by `created_at`, not by number.** If a lead's timestamp is
   out of order with its number, `insert_numbered`'s retry re-proposes the same taken
   number five times and then raises.
7. **Webhook secret committed in plaintext** in `.claude/settings.json` (git-tracked).
   **Untracked and ignored 2026-10-12** (see the change log); the code never read it
   from there - `WHAPI_WEBHOOK_SECRET` comes from `.env` only. **Still open: it is in
   git history (commit 6fdf826 onward) and is the value production uses today, so it
   must be ROTATED** on the server `.env` and in the portal's Whapi webhook URL.
   Rotation, not a history rewrite, is what closes it. The repo has been **private
   since 2026-10-12**, but it was public for weeks before that, and old commits can
   live on in forks and caches, so rotate before go-live all the same. The reset-ui
   built-in password is in the same state
   (`reset-ui/lib/env.ts`, by the client's request) - set `RESET_UI_PASSWORD` on its
   Vercel project before anything removes the default.
8. **Duplicated, divergent constants.** `EMPLOYER_LEAD_SERVICES` /
   `CANDIDATE_LEAD_SERVICES` are defined in both `lead.py` and `ticket_creator.py` and
   **disagree**; the `ticket_creator.py` copies are dead. `_lead_name` duplicates
   `lead.best_name`.
9. **`scripts/TEST_SCRIPT.md` §E is inverted** — it still treats "admits it is a bot" as
   a failure, which is now the required behaviour.
10. **Re-raising a parked topic mid-collection is answered with the wrong question.**
    With a transfer ticket parked and `new_hiring` collecting, "I want to transfer my
    helper" resolves through plain stickiness to `new_hiring`, so the client gets the
    next hiring question rather than "your transfer is with an agent". The named-service
    correction does not fire (the named service IS parked) and the live-collection rule
    does not fire (we did not land on a parked topic). Not fixed deliberately: forcing
    `service_type` to the parked service for one turn would overwrite the in-flight
    `service_type` on the checkpoint and strand the live collection.
11. **The platform has no case type for a passport renewal or a replacement.**
    `cases_case_type_check` accepts `First-time hire`, `Home leave`, `Transfer`,
    `Renewal`, `Direct hire` and NULL — measured against the live constraint,
    2026-09-09. Passport renewal is the service the agency has been testing all
    week and the one with the most flow work in it; replacement collects eight
    fields. Neither can be opened as a typed case on the portal, so the bot can
    read a case for five of the seven services and never for those two. Not
    fixable here: the constraint is the portal's, and widening it is their call.
    `process_templates` says the same thing from the other side — 5 rows, only
    two case types (First-time hire for PH/ID/MM, Home leave for PH).
12. **`transfer_direction` is still extracted as the bare word "transfer", and the
    2026-09-08 mitigation only bounds the damage.** Reproduced 3 runs out of 3 on
    2026-09-09: "Hi I am looking for a transfer helper" -> "Vaidik Dubey" -> "I am
    looking to take on a transfer helper" and the stored value is `'transfer'`,
    which matches NEITHER `_TAKING_ON_TRANSFER` nor `_RELEASING_HELPER`. Both
    gates close, `applicable_fields` drops to 2, and once `max_asks` (2) is spent
    the collection completes on `full_name` + `transfer_direction` alone - a
    4-turn conversation and a 2-field ticket, which is CB-2026-0004 exactly.
    `_undecidable_gate_keys` does its job (it blanks and re-asks) but cannot make
    the extractor return a decidable value. The field HAS options -
    `('taking on a transfer helper', 'releasing my current helper')` - and the
    extractor is not constrained to them, which is the likely fix; the other
    candidate is resolving the direction from the client's own opening message,
    which almost always says it. It is intermittent: a separate full run collected
    22 fields over 21 turns. Not fixed here because it is gating logic and a rushed
    change to it can strand a live collection.
13. **Unbounded in-memory caches** with no TTL: `_LOCKS` (webhook),
    `_AUTO_REPLY_VERDICTS` (message), `_MISSING_COLUMNS` (contact), `_vocabularies` (rag).
14. **The KB states three different medical-insurance minimums, and the note that
    used to sit here was wrong.** Two rows say medical insurance must cover at least
    **S$60,000/yr** (one of them sourced from Ming Hwee's own Client Service Agreement)
    and one says **S$15,000/yr**; the direct-hire flow the agency sent on 2026-09-08 also
    says $15,000. The earlier entry claimed "MOM's actual figure is $15,000, so the second
    looks wrong" — that is the pre-October-2023 minimum. MOM raised the medical minimum to
    $60,000/yr, and $15,000 survives as the **co-payment threshold** (claims above it are
    co-paid 75/25), which is almost certainly where the confusion started. Personal
    accident insurance is separately $60,000/yr, so a row naming both $15,000 and $60,000
    is not necessarily self-contradictory — it depends which policy each refers to.
    **Not fixed in code, because it is a legal minimum and Ming Hwee has to confirm it.**
    The 2026-09-08 direct-hire rows deliberately carry **no insurance figure at all** and
    defer it to a consultant; `scripts/load_service_notes.py` asserts that mechanically.
    The older rows are untouched and the bot may still quote either.

---

15. **Stale transfer timelines survive in the raw bulk-import chunks.**
    The routing half of this entry is FIXED — see the 2026-09-10 change log:
    `transfer_employer` is aliased onto `transfer` for retrieval, and the three
    marketing rows that stated a competing figure were corrected, so ten
    timing phrasings now reach only the agency's own numbers. What remains is
    the un-Q&A'd residue: the big `document_chunk` rows from
    `minghwee FAQs and Overview.md` still carry **2-3 weeks**, **3-4 weeks**
    and **6-8 weeks** for a transfer, and one is filed under `home_leave`.
    They did not surface in the top 5 for any of ten timing phrasings, and
    `UPDATES` cannot target them — it keys on `question`, and these have none —
    so they are recorded rather than edited. **The chunk-level correction path
    predicted here now exists** — `load_service_notes.TEXT_REPLACEMENTS`, built
    on 2026-09-11 when the agency's phone number changed and fourteen
    question-less chunk rows named the old one. It keys on the text rather than
    on `question`, so these timelines can be corrected with it the day one
    surfaces; they still have not, in any of the ten probes.
    Separately and **not** a contradiction: `27-helper-rights-simple-english.md`
    tells a helper a transfer takes **2-4 weeks**. That measures from her asking
    us to transfer, which includes finding an employer; the agency's 1-2 weeks
    is measured from the interview. Different clock, different audience, and the
    row is correctly `contact_type='candidate'` so an employer never sees it.
    Worth having Ming Hwee confirm rather than assuming.

16. **WhatsApp has migrated most of this channel to LIDs, and a migrated
    payload carries no phone number at all.** Fixed the same day — see the change log — but
    kept here because it will keep happening as more accounts migrate, and
    because the wrong fix is tempting. Live 2026-09-10: both `from` and
    `chat_id` were `116909177569373@lid`, `normalize_phone` turned that into
    the "number" `+116909177569373`, and an allowlisted tester was stood down
    on every message. `whapi.resolve_lid()` now asks `GET /chats/<lid>`, which
    carries `{"phone": "917970027379"}` — measured against the live channel;
    `GET /contacts/<lid>` returns the push name and **no** phone, so it is the
    wrong endpoint and reverting to it makes resolution return None silently.
    **That endpoint is necessary and not sufficient** (2026-09-14): for some
    chats it answers `{"type":"unknown"}` with no phone, or 404s outright,
    while the chat LIST holds the same chat WITH its number — so a miss falls
    back to sweeping the list. See the change log.
    **Do NOT put a LID in `BOT_ALLOWED_NUMBERS`**: every lookup is keyed on the
    number, so it would open a second conversation on an identifier that is not
    a phone number — the split-conversation bug `fix_split_conversations.py`
    exists to repair. **And that happened anyway, by a door this entry did not
    name** — see the 2026-09-14 change log. Nobody had to allowlist anything:
    an unresolvable LID kept its pseudo-number, and `handle_outbound` has no
    allowlist to stop it, so an agent replying in such a chat created the row.
    Fixed at source; **the 145 rows already on `wp_chat_conversations` are left
    alone and are the portal's call**, since that is their table and 14 real
    messages hang off them. If Whapi ever cannot resolve one, the bot stands down and
    says so in the log rather than guessing whose number it might be.
    **The scale, measured rather than assumed (2026-09-10):** the channel holds
    **3,422 chats**; of 2,000 scanned, **1,892 (94%) are already LIDs** and only
    40 still arrive as a phone JID. All three allowlisted Indian test numbers are
    LID chats. **Every one of the 1,892 carries a phone number Whapi returns**,
    so resolution covers the whole estate — but it also means this was never a
    one-tester problem: without the fix the bot stands down on nearly every
    conversation. It is *not* intermittent, which is what it looks like from the
    outside: it is a rollout that is nearly complete, and the ~2% still on phone
    JIDs are the only messages that get through untouched.

17. **A live candidate-facing row still carries an unfilled editorial
    placeholder.** `27.1a Your Placement Loan (Very Important - Read This)`,
    `contact_type='candidate'`, contains verbatim:
    *"**[INSERT - Ming Hwee to complete before launch]** The actual loan
    structure for each source country: who the creditor is, the typical total,
    the monthly deduction ... Until this is filled in and verified, the bot
    answers loan questions by routing to a human."* That is an instruction to
    Ming Hwee sitting in the retrievable text, and **whatever is in the records
    is what the model quotes** — the same rule that kept the internal pipeline
    brief out of the KB on 2026-09-08. It has not been seen in a reply and it
    did not top any of the fee probes run on 2026-09-10, so it is recorded
    rather than edited: the content is the agency's, the instruction it carries
    is still true (nothing here answers a loan question), and deleting somebody
    else's row on a hunch is not this repo's call. Two ways out, both theirs:
    fill it in, or have the placeholder stripped and the row left as the rights
    material it otherwise is.
18. **The candidate application checklist's preamble outranks her own journey
    rows.** `Purpose & Important Note` is top for *"what is the process"*
    (0.440 vs 0.428) and for both ways she asked for her documents (0.504 vs
    0.482), measured through the real retriever on 2026-09-10. It is the
    preamble to an internal consent form, written **about** her in the third
    person. Both of her own rows are still inside the top 5 the model receives,
    and the live replies used them and not this — verified, not assumed. So it
    is the accepted state, the same shape as the 0.009 transfer/new-hiring
    margin on 2026-09-10, and recorded because a future re-embed can flip it.
    Rewording her rows to widen the gap was **not** done: that trade was
    measured and rejected once already, and it swaps a real answer for a
    comfortable margin.
19. **The bot apologised for, and disowned, its own correct closing message.**
    Live 2026-09-10: after the candidate briefing she asked *"why did you tell
    the process"* and got *"Sorry, Ruru, I misunderstood - you meant WhatsApp
    for updates, not that you wanted the hiring process."* Nothing had been
    misunderstood; the briefing is the sanctioned closing message and the
    agency asked for it. Addressed at the CAUSE rather than the symptom - the
    message now says her registration is complete, so the question does not
    arise - because the apology is written a turn later by
    `response_generator`, which has no way to know that the message it is being
    asked about was deliberate. A prompt rule telling it never to disown an
    earlier reply is the obvious next move and is deliberately not taken on a
    hunch: it is broad, it would also suppress genuine corrections, and nobody
    has reported the shape twice.

20. **A bracketed placeholder reached a client, and no guard catches one.**
    Live 2026-09-16: *"Our Tampines branch is at [address not available in my
    records]. A live agent will confirm the exact office location shortly."*
    Measured against every guard that runs on that path —
    `strip_meta_commentary` leaves it (its `_META_MARKERS` do not match, and
    cutting it would produce *"Our Tampines branch is at ."*, which is worse),
    `leaks_internal_reasoning`, `is_degenerate` and `looks_like_document` all
    return False. The **cause** is fixed — the branch did not exist, and both
    the identity block and `AGENCY_INFO_INSTRUCTION` now forbid a placeholder
    by name — so this is the residue, not the defect.
    It is recorded rather than guarded because a guard here is a one-line
    temptation with a real cost: the honest fallbacks this bot sends are
    *"I'll confirm ... and come back to you"*, and a pattern loose enough to
    catch *"[address not available in my records]"* is loose enough to catch a
    legitimate bracketed aside — `(MDW)` is one, and `strip_meta_commentary`
    was deliberately written to leave those alone. **What makes it worth
    writing down is that this is the second arrival, from the opposite
    direction:** §9.17 is an unfilled `[INSERT — Ming Hwee to complete before
    launch]` sitting in a live candidate-facing KB row, which the model would
    quote verbatim if it ever topped a search. One placeholder written BY the
    model and one sitting IN the records. A third, by either route, is the
    point at which a shared `looks_like_a_placeholder` guard stops being a
    hunch — and both halves would use it, which is the §9.8 argument for one
    definition rather than two.

21. **A two-part question is closed by an answer to half of it.**
    `children_detail` asks *"How many children, and how old are they?"* and is
    filled by *"2 kids"* — so the count reaches the consultant and the **ages
    never do**, on the field that exists to carry them. Seen 2026-09-16 while
    verifying the care-type fix: *"childcare for my 2 kids"* fills
    `requirement` **and** `children_detail` in one turn, and the age question
    is then never asked.
    It is the same shape as the care-type defect above, one field along, and
    deliberately not fixed with it. Three reasons. The value is **grounded** —
    the client really did say "2 kids", so this is an incomplete answer rather
    than an invented one, which is a different and milder failure. Nobody has
    reported it. And the machinery that would fix it is the collection gating
    `_unfinished()` runs, which this file already says twice is not to be
    changed in a hurry: `_undecidable_gate_keys` stranded `requirement` for
    three asks on 2026-09-08 by assuming a field's gates covered its whole
    answer space, and §9.12 is still open for the same reason.
    The shape of the fix, when somebody wants it: `_unfinished()` already
    re-asks a field whose value asserts something without saying what
    (`_ASSERTS_WITHOUT_DETAIL`), and it runs only on fields that were ASKED.
    The missing case is a field that was never asked and was filled from half
    an answer. `_field_guidance` already knows which questions name more than
    one thing — it tells the model "if it names three things, a question that
    gets one of them is not this question" — so the test exists in prose and
    would need deriving in code rather than inventing.

22. **A client who answers the channel question with their bare email address
    closes the gate that would have asked for it.** `_mentions` anchors on a
    leading word boundary — `(?<![a-z])` — so `mail` does not match inside
    `gmail`, and `vd@gmail.com` contains none of `email`, `e-mail`, `mail`,
    `both`, `either` or `any`. The gate closes and `email` is never asked.
    Found on 2026-09-17 while fixing the "both" family above, and left alone on
    purpose. The damage is usually nil: the extractor files a bare address into
    `email` on its own, so the value reaches the ticket even though the question
    was skipped — this is a missed QUESTION, not a lost address, which is a
    milder failure than the one just fixed. Nobody has reported it. And the fix
    is not a one-liner: `@` cannot simply go into `matches`, because that
    lookbehind rejects it whenever a letter precedes it (`vd@` fails, `vd1@`
    passes), so it would work on some addresses and not others — which is worse
    than not working at all. The honest shape is to recognise an address as an
    answer to the EMAIL field rather than to the channel field, and that is
    collection gating, which §9.12 and §9.21 both say is not to be changed in a
    hurry.

23. **A country answers `helper_from_us`, whose three values are not countries.**
    Found 2026-09-18 while re-running the fixed transcript: replaying the
    original client's *"indonesia"* — which after the fix is a reply to a
    message that asked nothing — the extractor filed it as
    `helper_from_us = "Indonesia"`. That field carries where the current
    helper's Work Permit came from, and since 2026-09-17 it is filled from the
    records in three fixed wordings and **never asked**, so the only way a
    country reaches it is the extractor. The client's own words beat the fill
    by design (`extracted = {**known, **extracted}`), which is right for a real
    correction and is what lets this through.
    Left alone on purpose. The turn that produced it cannot arise from this
    path any more — the fee question is now answered without asking anything,
    so there is no bare nationality to mis-file. Nobody has reported it. The
    damage is bounded: it reaches a consultant as one odd line on a ticket
    beside the helper's name, not as a wrong price or a wrong document. And the
    fix is collection gating, which §9.12, §9.21 and §9.22 each say is not to be
    changed in a hurry. The honest shape, when somebody wants it: the field's
    three values are a closed set, so this is `Field.options_are_exhaustive`
    applied to a field nobody asks — a value outside the set is not an answer
    and should fall back to the record fill rather than overwrite it.

24. **The bot echoes a client's own capitalisation, so one name appears two ways
    in one conversation.** Live 2026-09-18: "sushi" in one turn and "Sushi" two
    turns later, "hoohoo" then "Hoohoo". Reported as a minor issue with the
    request to "normalise once on capture".
    Left alone deliberately. `RECORD_NAME_NOTE` tells the model to use the name
    the client gave and explicitly **not to change the spelling of what they
    wrote**, which is there because a client who types their name one way and
    reads it back another has been corrected by a machine. Title-casing is
    arguably not a spelling change, but the line between them is exactly the
    kind of judgement that needs the agency rather than a guess: "de Silva",
    "binti Abdullah" and "MARY GRACE" are all names that a naive
    `.title()` damages, and two of the three are common here.
    It is also cosmetic — nothing downstream keys on the casing, the lead and
    the ticket carry whatever was typed — and name handling is the single most
    reported area in this file (five separate complaints since 2026-09-08), so
    a change here is far more likely to reopen one of those than to fix
    anything. If the agency wants it normalised, it is one function at the
    point of capture plus a decision about the particles.

25. **Five internal pipeline chunks are retrievable under `new_hiring`, and
    they read as staff instructions.** Found on 2026-09-19 while sweeping the
    knowledge base for the word "consultant". Rows `6cf60cdb`, `f0bf5da9`,
    `ec41d419`, `6e6570a4` and `cacd5925` carry verbatim
    *"Milestone stage: IPA issued & recorded → HANDOFF | What happens: MOM
    issues the IPA letter; consultant records it; case hands to Admin for
    deployment logistics. | Owner: Sales → Admin"*. Four are
    `contact_type='employer'` and one is `all`, so a hiring client can reach
    all five.
    **This is the exact content the 2026-09-08 load was written to keep OUT** -
    that entry records a "what's the process" question retrieving the internal
    pipeline brief and the bot reciting our own workflow to the person it is
    being run on, and it is why every row written since has been rewritten from
    the client's side. These five predate that rule; they came in with the bulk
    import.
    They have not been seen in a reply and did not top any of the process
    probes run since, which is why this is recorded rather than acted on - and
    the honest fix is not a word swap. It is either deleting five rows of
    somebody else's imported content, or rewriting them from the client's side,
    and both are the agency's call. `TEXT_REPLACEMENTS` is the path if they
    only want the wording corrected; §9.15 is the same shape for stale transfer
    timelines in the same import.

26. **ANSWERED 2026-10-15 by the fees document** (decision A: the replacement
    fee is $288 everywhere; the Myanmar new hire now lists the $55 bond waiver).
    What was recorded:
    **Two items in the 2026-09-22 fee schedule need the agency to confirm
    them, and both are recorded rather than guessed at.**
    (a) **The Filipino new hire's replacement terms contradict themselves in
    their own document.** The flyer heading says *"2 replacements within 6
    months"* and the package section says *"2 - CONFIRM"*. The agency flagged
    this themselves and asked that it be kept as a validation item rather than
    silently resolved. The count agrees in both places, so the row states **2
    replacements within 6 months** - the flyer's own complete sentence - and
    the period is the half nobody has confirmed.
    (b) **Myanmar new hire lists "Bank Worker: $55 optional", and no row says
    it.** Every other service in the schedule lists *"Bond Waiver of Indemnity:
    $55"* in that slot, so this is almost certainly the same item typed
    differently - and "almost certainly" is not a condition that can be stated
    to a client. Rule 6 of their own brief says an optional fee is mentioned
    only when its condition applies, and rule 14 says to report what the KB
    does not hold rather than guess; there is no way to state the condition for
    "Bank Worker". It is therefore left OUT of the Myanmar new-hire row, which
    understates that one optional item by $55 and says in the same breath that
    an agent confirms the full breakdown. One word from them and it is one
    line. The same block of their brief also says *"confirm the exact treatment
    of optional/conditional fees before presenting them as mandatory"*, which
    is the instruction this follows.

27. **The new-hire closing briefing still defers a fee we now hold.** Found
    2026-09-23 while verifying the "your situation" wording on conversation
    1687, a Filipino new hire: re-run at HEAD with fresh retrieval, the
    closing message says *"Our agent will confirm the exact fee"* in 3 runs
    of 3, where the 2026-09-22 schedule gives **$1,428**. An ordinary fee
    QUESTION on the same service is answered with the figure (verified
    2026-09-22, EX5/EX6), so this is the briefing path alone. The likely cause
    is recorded rather than acted on: `BRIEFING_QUERY_BY_SERVICE["new_hiring"]`
    deliberately drops "how much does it cost" (2026-09-19 C), written when
    the cost was withheld, so the fee row may simply not be in the briefing's
    retrieved set. Not a wrong figure and not a guard failure - an answer we
    hold, not given. Left for its own change because it moves the briefing's
    retrieval, which the timing rows depend on.
    **Likely FIXED 2026-10-08, verified on renewal only.** The same shape hit a
    work permit renewal live ($695 deferred), and `_with_briefing_cost` now adds
    the service's cost row on every briefing turn without touching the main
    query: renewal quoted $695 in 13 replays of 13. The new-hire case was not
    re-run, so leave this open until it is.

28. **FIXED 2026-10-13 (Phase 3 Step 4), see the change log:**
    `guards.guard_nationality_fee` now replaces the sentence on all three
    reply paths. The model still writes it about one run in ten (2 of 20 on
    the first message); none reached a reply. On the PARKED path it writes it
    far more often - 5 of 10 drafts on 3766's own turn (Step 4b) - all cut.
    **A Myanmar passport renewal is quoted $450 about one run in ten, on the
    first message.** Measured 2026-09-24 on `main` against the restored test
    copy: *"How much is passport renewal for my Myanmar helper?"*, 10 live runs,
    one reply *"For a Myanmar helper, the passport renewal fee is approximately
    $450"* - the 2026-09-08 defect. On this path the Myanmar protection
    (`fee_is_known_for` + `FEE_NOT_HELD_FOR_NATIONALITY_NOTE`) is a PROMPT
    instruction, and `ungrounded_figures` cannot catch the figure because $450
    is genuinely in the retrieved records. It needs a mechanical guard of the
    `quotes_hiring_package_cost` shape - a stated fee on a service+nationality
    `fee_is_known_for` rejects - and that is its own change.
29. **An ambiguous "how much is the fee?" is answered with a transfer's
    third-party costs about one run in ten.** Same measurement: 1 of 10 on
    `main` quoted insurance $590, MOM $70 and lodging $120 for "a transfer
    helper" to a client who named no service - against the agency's rule 12.
    `fee_enquiry` is withheld, but `quotes_hiring_package_cost` only fires on a
    total/package framing, and "insurance is approximately $590" is not one.
30. **Three of the agency's six 2026-09-22 worked examples do not quote their
    fee at HEAD.** Probed 2026-09-24, 2 runs each, employer contact, no record
    name: EX1 (Indonesian transfer, $1,588) and EX5 (Filipino transfer, $1,688)
    go into the transfer intake and ask a question instead; EX6 (*"What are the
    fees for Indonesian new hire?"*) is classified `fee_enquiry` and deferred.
    The 2026-09-22 entry records 10 of 10 verified live, so either the state
    those runs used differs from a fresh number's or something since has moved
    them; not investigated here.
    **EX1 and EX5 FIXED 2026-09-29** - see the change log: retrieval searched
    the HELPER's rows for every employer transfer question. Both now quote
    their fee. EX6 was not re-probed and is still open.
36. **A price question naming a DIFFERENT service, asked while another
    collection is live and unparked, stays on the live one.** Seen replaying
    conversation 36 on 2026-09-29: mid home-leave intake, *"How about
    philippines transfer helper cost"* was held on `home_leave` by the
    soft-service stickiness rule in `intent_classifier`, so the transfer fee
    was not quoted. Live, the home-leave topic was already parked, the rule
    did not apply, and the money rule moved the turn to `transfer` - which is
    the case fixed that day. Not changed: making the sticky rule yield to a
    named service switches `service_type` mid-collection, and what that does
    to the live collection has not been measured.
37. **FIXED 2026-10-14 (Step 5 Batch C item 10), see the change log.**
    **A new hire whose helper "has worked in Singapore before" is briefed as
    a TRANSFER.** Phase 3 Step 5 item 10. Seen 2026-10-13 in the e2e: the
    scripted answer "someone who has worked in Singapore before" is filed as
    `hire_source` "Singapore experience" in some runs, and the closing
    briefing then quotes "1 to 2 weeks for a transfer helper already in
    Singapore" and defers the $1,428 agency fee (0 of 6 calls correct on that
    prompt; 6 of 6 when the value is "Singapore"). It happens with Step 2c
    switched off too (1 walk in 3). An ex-Singapore helper is hired from
    overseas; a transfer means she is in Singapore now with another employer.
    The briefing must take the transfer reading only when the client chose the
    transfer option or said she is in Singapore now.
31. **One `BOT_ALLOWED_NUMBERS` entry on the server looks malformed.** Seen in
    the startup log 2026-09-24: an entry of `+971` followed by only seven
    digits (ends `…9155`). It is too short for a UAE mobile and is most likely
    an Indian number (`+91 97…`) that lost a digit - so that tester is
    probably NOT allowlisted, and the bot stays silent for them. The digits are
    deliberately not written out here: phone numbers stay out of the repo, which
    was public when this was written (private since 2026-10-12). Confirm the
    intended number with whoever asked for it and correct it in the server
    `.env`, then `docker compose up -d` and check the "Safety gate" log line.
    **Still in the allowlist after the 2026-11-04 deploy.**
32. **`POST /admin/preview` answers 422, not 404, when switched off and sent no
    body.** Seen on the production deploy of 2026-09-24. FastAPI validates the
    `PreviewRequest` body BEFORE the handler runs, so `_check_key` - the line
    that returns 404 while `ADMIN_PREVIEW_SECRET` is empty - is never reached.
    Nothing executes; it only confirms the route exists and shows its schema.
    A valid body returns 404 as intended (verified on the server). Fix, before
    anyone sets the secret on production: (a) `include_router(admin_router)`
    only when the secret is set, so the route does not exist at all and leaves
    `/openapi.json`; (b) when it does exist, move the key check into a route
    dependency (`dependencies=[Depends(...)]`), which FastAPI runs before body
    validation, so a missing or wrong key is 404/401 and never 422; (c) offline
    checks in `selfcheck_kb_prep.py` for all three: no secret + no body -> 404,
    secret + no key + no body -> 401, secret + key + bad body -> 422.
    **FIXED IN CODE 2026-09-25, not yet deployed** - see the change log. One
    correction to (b): a dependency alone was not enough. FastAPI decodes a
    declared body before it runs dependencies, so malformed JSON still got 422
    ahead of the key check; the body is now read by hand after it.
    **RESOLVED 2026-11-04:** deployed, and a POST with no body answers 404 from outside.
33. **RESOLVED: deployed, and `/docs` answers 404 from outside (2026-11-04)**
    (`ENABLE_API_DOCS`, off by default). **The API docs are public wherever the app is.** `FastAPI(...)` in
    `main.py` leaves `/docs`, `/redoc` and `/openapi.json` on, so they list
    every route, `/admin/preview` and the webhook path pattern included.
    Pre-existing. Turn all three off outside development (`docs_url=None`,
    `redoc_url=None`, `openapi_url=None`).
34. **nginx forwards every path to the app, measured from outside on 2026-11-04.** So the
    "want" below is not met. `/`, `/health` and `/health/ready` answer 200, and an unknown path
    gets the app's own JSON 404, not nginx's. `GET /internal/suggest` gets the app's 405, so
    the `limit_except` block in `docs/DEPLOY_SUGGESTED_REPLIES.md` is either absent or not what
    answers, and the route is registered. `/docs`, `/redoc`, `/openapi.json` and a GET on
    `/admin/preview` are 404. `/` and `/health` show the version, and `/health` the
    environment (production). Nothing sensitive, but the app's routes are the only filter.
    **Allowlist written, not applied (2026-11-04):** `docs/nginx_allowlist.conf`, steps in
    `docs/DEPLOY_2026-11-04.md`: `/webhook/`, `/health`, `/health/ready`, `/internal/suggest`,
    `/kb-render/`, and 404 for the rest. Not parsed by nginx yet. `/internal/suggest` stays
    because it is in daily use: the portal's Team Inbox calls it server to server from
    `apps/Wp-chat-interface/functions/_lib/suggest.js`, 171 calls from 2026-10-28 to 2026-11-04,
    rollout `on`. `/kb-render/` stays because kb-admin on Vercel uses it. `/admin/preview` is
    left out: it is not registered on the server (GET 404), so kb-admin's "Test a question"
    does not reach production today; it needs its own block if that changes.
    Still unchecked: the rest of this entry.
    **What the server exposes has not been checked.** Whapi must reach
    `/webhook/`, so part of the app is necessarily public. To confirm: on the
    server `sudo ss -ltnp`, `sudo ufw status verbose` and
    `sudo nginx -T | grep -nE 'server_name|listen|location|proxy_pass'`; from
    outside, `curl -X POST` `/admin/preview` against the public hostname and
    against `<server-ip>:8000`. Want: port 8000 unreachable from outside, and
    nginx forwarding only `/webhook/` and `/health`.
35. ~~**The server's `docker-compose.yml` differs from the repo.**~~
    **RESOLVED 2026-09-25**: the repo's `docker-compose.yml` now carries the
    server's change, so a `git checkout` or a fresh clone keeps it. Found
    2026-09-24 on `/home/deploy/Minghwee_chatbot`: port 8000 bound to
    `127.0.0.1` only (`"127.0.0.1:8000:8000"`), and Docker log rotation
    (`json-file`, `max-size` 10m, `max-file` 5). Until then the repo's file
    published 8000 on every interface.

38. ~~**The ticket-number counter is not applied to any database yet**~~
    **RESOLVED: applied on production (verified 2026-10-14).**
    `scripts/sql/ticket_number_001_counter.sql` (Step 5 B2 item 1) is live, so
    `cb_next_ticket_number` exists and references now start at
    **CB-2026-0100** (phone-tested: 0100 to 0106, all unique). The fallback to
    the highest number on the table plus one, which re-issued a deleted
    ticket's number, no longer runs there. Rollback:
    `scripts/sql/rollback/rollback_ticket_number_001_counter.sql`, never run
    without an explicit go-word.

39. **Message lost before reaching the webhook (Whapi/WhatsApp side), 14 Oct.**
    Transfer flow, about 3:21 pm local (09:51 UTC): the client's answer "there
    are 1 child with the age of 2 years" got no reply. The server log shows our
    question sent at 09:50:46 and nothing inbound until 09:53:46 (only health
    checks), which was the client's resend, answered at 09:54:00. The bot never
    received the first copy. Nothing to fix in the bot; since Batch E item 8
    every message is logged on arrival by id and type, so the next one can be
    proved either way from the log.
40. **RESOLVED 2026-10-14: bands kept, nationality-based by design** (the
    agency's decision; no code change). Myanmar lower, Filipino from the S$650
    floor they asked for on 2026-09-17. What was recorded:
    **Salary bands differ between flows, and are not from the KB** (Batch E
    item 12). The budget question offers code options ("below SGD
    500" ... "above SGD 800"); a Filipino preference rewrites them to start at
    S$650 (2026-09-17, the agency's own request), which is why the new hire
    showed "SGD 650-700" and the transfer "below $500". The KB holds salary
    figures per nationality (Filipino S$650/S$670, Indonesian from S$550, a
    general S$450-850) but no budget bands. An open question would remove the
    floor behaviour the agency asked for, so it waits on a decision.
41. **RESOLVED 2026-10-14 (Batch G F3)**: the agency decided anyone who is
    not the helper herself is a third party, an existing employer included;
    `ticket.THIRD_PARTY_EMPLOYER_RELAY` hands the employer's relay over and
    prompt.md entry 53 now says so. Replayed 3 of 3 handed over. What was
    recorded:
    **A third party offering a helper is not always handed over** (Batch F
    item 3 = Step 5 item 2, stopped as instructed: the code differs from the
    rule). Measured read-only, 2 runs each: a helper offering herself is
    collected (`candidate_new_hiring`), and an agent or an unknown sender with
    "I have a helper looking for work" is handed over (`candidate_registration`
    with no fields). But a sender on file as an EMPLOYER relaying someone
    else's maid ("my friend's maid is looking for a new employer") is
    collected through the candidate flow, because `resolve_service` hands the
    bare registration only to `_THIRD_PARTY_CONTACTS` (supplier, partner); one
    run then asked the employer for "your name" as though they were the
    helper. prompt.md entry 53 still says the third-party instruction covers
    "a supplier, an agent, an employer, or the helper herself", which the code
    no longer does for the helper. Neither the code nor entry 53 was changed:
    decide whether an employer relaying a helper is handed over (then
    `resolve_service` treats an employer sender as a third party for
    `candidate_registration`), and entry 53 is then rewritten to match.

42. **FIXED 2026-10-15 (Batch G G2-G7), except the missing-data item below.**
    `selfcheck_recognition.py` is now 45 of 46, 0 code. What was found:
    **Existing-customer recognition: seven code gaps found by
    `scripts/selfcheck_recognition.py` (2026-10-15).**
    (a) A returning employer back after a break whose question style was never
    chosen gets the Step 6c offer ("Thanks, Tan. I can ask you one question at
    a time...") on the opening turn, which pre-empts the welcome back and the
    known-helper confirmation; on the next turn the break is minutes old, so
    the welcome is lost. `name_turn` fires on `record_name_note` for a record
    name. (b) `after_a_break` is `>= 6`, so exactly 6 hours counts as a break.
    (c) Only a prompt rule stops a case number being read out; no guard.
    (d) A candidate on our file: `get_record_name` reads `employers` only, so
    her `candidates.full_name` is never used and she is asked her name; her
    nationality on file is not read either; and `existing_client()` ignores
    `matched_candidate_id`, so she is never welcomed back. (d) is a design
    question as much as a gap (2026-09-10 chose to always ask her name).
    Plus one missing-data item: a placement with no `candidate_id` (most live
    rows) gives no helper to confirm. **Left as it is, by instruction**; it is
    in the waiting-on-Ming-Hwee list below.
43. **The bot crashes of 28 Sep - 6 Oct (Batch G G1, 2026-10-15).** The audit's
    12 `bot_confused` rows were 8 crashes and 4 ordinary handovers (a reply went
    out; 3 of them carry a ticket). Every crash came on the first message after
    an idle thread, seconds after the agent-pause expiry, and none wrote a
    checkpoint (the newest one before each is days older), so the turn failed
    at the checkpoint itself: the dead pooled connection fixed on 2026-10-08
    (`check_connection`). No crash since. Replayed from each crash's own
    checkpoint on current code: 9 of 9 turns run. Not confirmed from the server
    log; the crash times (UTC, handover row) are 2026-09-28 01:03:57,
    2026-09-30 02:39:25, 2026-10-01 05:53:14, 2026-10-02 05:11:33,
    2026-10-03 03:02:29, 2026-10-05 07:03:54, 2026-10-05 09:32:04,
    2026-10-06 07:40:24 - the `Graph execution failed` line just before each
    names the exception. Hardened anyway: one retry on a dead connection, and
    crashes are now `bot_error` so the next audit counts them apart.
44. **FIXED 2026-10-15 (`ONE_QUESTION_MARK`), see the change log.**
    **Two question marks in one message on new hiring and transfer (e2e "one
    question per message", seen 2026-10-15).** The approved cooking + extra-duties
    pair comes out as two questions ("...what type? Also, would she need to
    handle...?"), and the household question as "...apart from your two
    children? Who are the other household members?". Pre-existing: on 84e59ff
    (before Batch G) it failed 4 of 4 runs, on Batch G 3 of 4. The pair is meant
    to be one natural sentence (`PAIRED_QUESTION_NOTE`); not fixed here.

46. **Four webhooks on the SG Whapi channel, and two should not be there**
    (read with `GET /settings`, 2026-10-23): the portal
    (`os.minghwee.com/api/whapi/webhook/...`), this bot
    (`bot.minghwee.com/webhook/whapi/<secret>`), a **cloudflared quick tunnel**
    (`*.trycloudflare.com/webhook/whapi/<secret>` - our route shape, so a copy of
    this bot running on somebody's machine, receiving every client message), and
    **`requestbin.whapi.cloud/...`** receiving every event type. Both last two get
    clients' messages; remove them in the Whapi dashboard (channel -> Settings ->
    Webhooks) unless someone owns them. No n8n URL is subscribed. The portal also
    has a second account, `PH` (account 4, 5 conversations), whose token is not
    in the database, so its webhooks cannot be read from here.
47. **Watcher tags: two SQL files written, NOT applied (2026-10-28).**
    `kb_watch_tags_001_audit.sql` re-tags 13 watcher entries published as
    general/all/all (the 5 MWO pages -> PH, candidate, transfer/home_leave; 8 MOM
    rules -> transfer or employer); guard checked read-only, 13 of 13 still match.
    `kb_admin_019_watcher_tags.sql` lets an editor change a draft's tags and makes
    an edit publish with them (PGlite 27/27). Until 019 is applied kb-admin shows
    the proposed tags read-only. Until 001 is applied, `SERVICE_ROWS_FIRST` is what
    keeps the MWO row out of a new-hire documents answer. "Prose lists stay prose"
    (§5): the 3+-items rule is enforced only where a list is already allowed.
45. **The KB watcher (2026-10-15) is built and switched off; four things to know before
    switching it on.** (a) Migration `kb_admin_015_watcher.sql` is applied on PRODUCTION
    (2026-10-15, its checks PASS, every existing row unchanged) and on no other database;
    TEST has no service-role key. `kb_admin_012`'s editor check now follows what is
    installed (16 before 015, 24 after). (b) The scheduled
    run needs `KB_WATCHER_ACTOR_ID`, an active editor, because `kb_admin_match_live` (the
    read-only live search that finds the entries closest to a change) checks for one; its
    snapshots and proposals are still recorded as "watcher (scheduled)". A dedicated
    "kb-watcher" Supabase user with an editor row (a reviewed `kb_admin_users_*.sql`) is
    the clean choice. (c) A date-only line and date stamps are ignored, but a date INSIDE a
    sentence counts as a change on purpose (an effective date moving is a rule changing),
    so such a page will produce a proposal. (d) The first fetch of a page sends its whole
    main text (capped at 6,000 characters) to the drafting model and may propose several
    entries; review them like any other. (e) A page built by JavaScript (the Indonesian
    embassy's `kemlu.go.id/...`) needs `render-service/`, live at `/kb-render/`, and
    `KB_RENDER_URL`/`KB_RENDER_SECRET` on Vercel; without those two it is reported as "needs the
    page renderer". MOM's `foreign-domestic-worker-levy` URL is an index page - the rates
    are on `.../foreign-domestic-worker-levy/paying-levy`, which is the page to watch for them.
    (f) **Migration `kb_admin_016_watcher_overlap.sql` is applied on PRODUCTION (2026-10-16,
    its checks PASS, every existing row unchanged; export in
    `Minghwee_backups/kb_admin_016_2026-10-16/`)** and on no other database. The similar-entries
    panel, the conflict tick (KB009), suggested sub-pages and Re-draft are live in kb-admin; kb-admin
    detected it without a redeploy. Re-draft on the MOM levy index page proposes nothing.
    (g) Changes to live entries are additive (2026-10-16): the model says what to add and which
    contradicted sentences to replace, and kb-admin builds the entry, so live facts are not lost and
    the "drops existing information" block (page + action, not the database) is only a safety net -
    0 blocked in the paying-levy dry runs, against every change before. (h) **The five client sites
    (2026-10-16)**: render-service is live and 017 is on production; the 20 pages to add, and
    the switch-on steps for the schedule, are in the 2026-10-16 change log. What is still possible: an
    addition that sits beside a live sentence the page contradicts by a rule the mechanical test
    cannot see; the reviewer sees both, and Edit fixes it.

48. **There is no general rule for when a later value may overwrite an answered field.**
    `info_collector`: `collected = {**previous, **extracted}`, so whatever the extractor
    returns on any turn replaces what we hold, and the checkpoint's reducer does the same.
    What protects a field today is a list of one-off guards, each added after a live
    failure: `_ASKS_FOR_CARE` ("1 is elderly care" rewrote `requirement`),
    `_settled_transfer_direction` (the bare word "transfer" wiped a settled direction),
    `_echoes_another_answer`, `_restates_the_service`. The next field along has none. The
    shape of a rule: a field already answered is only replaced when this message plainly
    corrects it or answers it after we asked again, and a real correction must still win
    (2026-09-17, a client correcting our records beats our guess). This is collection
    gating, which sections 9.12, 9.21 and 9.22 say not to change in a hurry, so it wants a
    replay over real transcripts first.
49. **A new thread starts with nothing, even when we know plenty.** `back_to_bot` and a
    reopened conversation mint a fresh `langgraph_thread_id` for a clean slate, so the
    checkpoint's name, helpers, answers, `briefed_services`, `flagged_once` and
    `question_style` are gone, while the transcript and the live lookups stay. Live, 6 of
    the 18 threads in `cb_checkpoints` are no longer current on any conversation (2026-11-04).
    Seeding means copying chosen fields across when the id is replaced. The care is in what
    NOT to copy: `collected_info` is what the fresh thread exists to drop
    (`finished_collection`, CB-2026-0028 and 0030), and a crash recovery may have left the
    old state in whatever produced the exception. Candidates are the facts about the person
    (name, `helpers_named`, `question_style`), never a collection in progress.
50. **Nothing ever deletes a checkpoint.** Outside `reset_conversation.py` and reset-ui, no
    code removes `cb_checkpoint*` rows, and a replaced thread's rows are orphaned for good.
    Live, 2026-11-04: 869 checkpoints on 18 threads, 21 MB (5.6 MB checkpoints, 7.7 MB
    blobs, 8.0 MB writes), so about 25 KB a checkpoint. That is testers only, and resets
    delete rows, so it understates. A rough upper bound at go-live: 6,181 inbound messages
    in the last 30 days at a handful of checkpoints a turn is hundreds of MB a month, on a
    database shared with two other products.
    **Before go-live. Plan, not built (2026-11-04):**
    - *What it saves.* Measured live: keeping only each thread's latest checkpoint takes 869
      checkpoints to 18, 11,405 blobs to 1,003, 10,058 writes to 1, and blob bytes from 3.17 MB
      to 0.18 MB.
    - *What it costs.* Incident work in this file replays turns from older checkpoints, so
      pruning at once would remove that. Only a thread idle for 14 days is pruned (decided
      2026-11-04), and **never a thread whose conversation has an open ticket** (status `open`
      or `in_progress`), however long it has been idle: an agent may hand that client back.
      Checked inside the transaction, so a ticket raised mid-pass stops it.
    - *What to delete, per thread, in one transaction.* Older checkpoints; their writes; and
      a blob only if its version is older than the one the latest checkpoint's
      `channel_versions` gives for that channel. Blobs are keyed by channel and version, not
      by checkpoint, and a turn writes its blobs before its checkpoint, so "not referenced by
      the latest" could delete a running turn's blobs; "older than" cannot. Re-read the latest
      inside the transaction, and stop if it moved.
    - *Replaced threads.* Delete all of a thread only if no
      `wp_chat_conversations.langgraph_thread_id` points at it and it has been idle 14 days.
      A thread a conversation points at always keeps its latest: a parked client can come
      back weeks later, and that row is the collection. Never a broad delete by date. A replaced
      thread is pruned whole only if it is recorded, as below, and its conversation has no open
      ticket; the bot never reads a replaced thread, so what is lost there is replay evidence,
      not a client's state.
    - *Recording the old thread (built 2026-11-04, off, SQL not applied; no deletion).*
      `cb_replaced_threads`: thread_id (primary key), tenant_id, conversation_id, replaced_at,
      reason. Not a column on `wp_chat_conversations`, which is the portal's, and no foreign key
      to it. Two places in `app/` replace a live thread: `conversation.get_or_create` (a reopened
      or unclaimed conversation) and `handover.back_to_bot`. Each records BEFORE it writes the new
      id, skipping a null old id. If that fails, the thread is still replaced and an error logged,
      because a client's turn must not fail over evidence; an unrecorded thread is simply never
      pruned, so a failure keeps data. `reset_conversation.py` and reset-ui delete the old
      thread's rows, so they delete that thread's record too, enforced by
      `selfcheck_reset_ui.py`. They leave an OLDER replaced thread's record alone: its rows are
      still there, and the record is what lets pruning find them. `purge_test_contact.py` was in
      this plan and is deliberately unchanged: it touches no thread, and says to run the reset.
      `fix_split_conversations.py`, a one-off repair, can overwrite a keeper's thread unrecorded,
      which only means that thread is never pruned. Nothing in the portal's source writes this
      column. The pruner's test, in its transaction: recorded, idle 14 days, and no
      `open`/`in_progress` ticket on that conversation; it deletes the record with the last of the
      thread's rows.
      *The 6 replaced threads already there* (all last used 2026-10-08 or earlier): each id reads
      `conv-<conversation id>-...`, and `scripts/backfill_replaced_threads.py` records them from
      that name, `replaced_at` being the last use. **3 of the 6 belong to conversations that no
      longer exist** (3853, 3968, 4534), so they go in as `backfill_conversation_gone` rather than
      being dropped as this plan first said: nothing else will ever find them, and they cannot have
      an open ticket. The id's format is not a contract, so future threads are recorded rather than
      parsed. (This entry said before that replaced rows name no conversation. That was wrong.)
      *Proof before the pruner is switched on:* faults for a pruned thread with an open ticket and
      an unrecorded thread pruned, with the pruner. Not built.
    - *How.* `app/services/checkpoint_pruning.py` on the checkpointer's own pool, once at
      startup and then every 6 hours from `lifespan` (one worker, so one runner), a capped
      number of threads per pass, ids and counts in the log. Switch `CHECKPOINT_PRUNING`,
      default off; a dry-run mode logs what it would delete.
    - *Proof before switching on.* The test: `aget_tuple` returns identical state before and
      after pruning, and a real turn then runs from it, with a deleted referenced blob and a
      pruned open-ticket thread as the faults that must go red. On PGlite, then the TEST copy, then a production dry run and a
      full-column export before and after the first real pass. `reset_conversation.py` and
      reset-ui need no change.
51. **Alert: an external uptime monitor on `/health/ready`, decided 2026-11-04, not set up.**
    It runs outside the server, so it still fires when the process has refused to start
    (nginx answers 502, so the keyword is absent). **Keyword: `"status":"ok"` (decided
    2026-11-04)**, which catches all four critical checks and is asserted on the bytes sent;
    `postgres` would miss a later database outage, because it is set at startup. Set it up
    only after the next deploy, so the check it watches exists. It must match on the body,
    since this always answers 200 unless the process is down, and alert after 2 failures in a
    row. A Whapi outage now alerts too, by decision. Settings are in
    `docs/DEPLOY_2026-11-04.md`, and its rate limit in `docs/nginx_allowlist.conf`.
52. **How often the transcript window cuts something, measured 2026-11-04, no change made.**
    Bot traffic is too thin to decide on: 112 bot messages are stored, because the bot only
    serves the allowlist and resets delete rows. 36 of them (32%) went out with a cut-off
    transcript, on 4 conversations; 3 of 18 checkpoint threads passed 40 rows. The real
    clients' chats the bot would inherit at go-live are the better guide: of 333 active in
    the last 30 days, **152 (46%) are over 40 rows** (median 33, 90th percentile 333, largest
    3,839), but only **49 of 1,477 sittings (3.3%)** pass 40 on their own, with a 6-hour gap
    ending a sitting. So the window fills across days, not in one long intake, and agents
    are 48% of the rows. That points at `client_notes` (section 9.53) and a summary of earlier
    sittings, not a higher `HISTORY_LIMIT`. Re-measure once the bot has real traffic.
53. **What a client volunteers has nowhere to live.** Since the house-rules question went
    (2026-10-15), "no phone after 10pm" is acknowledged (`_VOLUNTEERED_REQUIREMENT`) and fills
    no field, so it stays only in the transcript: it rolls off the 40-row window and never
    reaches the agent.
    **Before go-live. Plan, not built (2026-11-04):**
    - *Capture.* One more key in the existing extraction call (`EXTRACTION_SYSTEM`), so no
      extra model call. Kept only if its words are in the client's own message, as
      `names_a_leave_reason` does, so the model cannot add one. Short, in English, NRIC
      redacted, capped at 10 notes. A detail on a parked topic already goes to the ticket's
      follow-ups; it is recorded here too.
    - *Where it lives (decided 2026-11-04).* A new `cb_client_notes`, keyed by tenant and phone
      number: bare digits, the same form as `wp_chat_conversations.customer_number`, read after
      a LID is resolved so a note never lands on a pseudo-number. It survives a new thread and
      a new conversation row, so section 9.49 need not seed it, at one more read per turn.
      Columns: id, tenant_id, customer_number, note, source message id, created_at, with RLS on
      and nothing for the portal's roles. A migration and rollback under `scripts/sql/`, applied
      only by `apply_sql.py --expect-ref`. Because the phone outlives the chat,
      `reset_conversation.py`, reset-ui and `purge_test_contact.py` must all clear it by that
      number, enforced by `selfcheck_reset_ui.py`. One number can be two people (a helper on her
      employer's phone), so a note is background, and is said to be from this number, never
      stated as a fact about the person writing.
    - *Reaching the agent.* On the ticket's `captured_info` with a `_DETAIL_LABELS` entry, and
      as a follow-up on an open ticket.
    - *Reaching the model.* A block labelled as background in `system._contact_block`, used
      but not read back at them (the `RETURNING_NOTE` rule). **Never grounding:** a figure in
      a note must not get past `ungrounded_figures`, and that is asserted.
    - *Switch and proof.* `CLIENT_NOTES`, default off; replay real transcripts, with
      invented-note and grounding faults that must go red, then the e2e.
    - *The portal's summaries are not safe to read as they are (sampled 2026-11-04, 10 random
      chats active in 30 days and over 40 rows, read-only).* One row per chat, overwritten, no
      history. **Facts looked right where checked**, including a refund sum, but only a few lines
      per chat were read against the messages, and one summary gives a helper two names that may
      be two people. **Freshness is uneven:** it refreshes when somebody
      opens the chat in the portal, at most every 2 hours, and only with new messages
      (`decideRefresh` in the portal's `functions/_lib/ai.js`, 2-hour gate), so a chat nobody opens goes
      stale. Of 153 such chats, 24 are fully up to date, the median is 4 messages behind, the
      90th percentile 62, and the worst 618. **It mixes up who is who:** a supplier chat where
      Ming Hwee is the customer reads "the agent is frustrated, accusing the customer", and
      another calls staff member Geraldine the customer. In 4 of the 10, the agency's auto-reply
      reads as an agent's action. **It is not always a client:** 3 of the 10 were a supplier, a
      group chat, and a chat carrying many employers' refunds. **It holds what a reply must not
      use:** bank details, emails, a helper's pregnancy, an accusation of theft, and old "Action
      needed" lines that read as instructions. If the bot ever reads it: `short_summary` only,
      one-to-one client chats only, 5 or fewer messages behind, digits removed, never grounding,
      own switch. `client_notes` does not depend on it. Nothing in `app/` reads it today.
54. **`POST /internal/suggest` failed when the model repeated its JSON. FIXED IN CODE 2026-11-04,
    not deployed; see the change log. The timeout below is still open.** The portal recorded 5 failures in 171 calls, 28 Oct to 4 Nov: 4
    `chatbot_http_500` and 1 `chatbot_timeout`, on 5 different conversations. Replaying those
    conversations read-only on the real model gave "model output was not JSON" in 8 of 29 runs. The
    3 whose output shape was captured each had a complete, valid first JSON object with more after
    it, at about half the length. `json.loads` refuses the extra data, `_JSON_BLOCK` spans both
    objects and fails too, and the route answers 500 (`llm_error`). **Not proved for the original 5:** the server's log was not read, and `up -d
    --build` recreates the container, which deletes the old one's log, so those lines are probably
    gone. The evidence is the replay and timing: the 500s took 8.5 to 13.8s, so they failed after a
    model call, and all 4 conversations got drafts on the next try within a minute. The replay's
    rate is far above production's 2.3%, on conversations picked because they failed. **The timeout**
    (conversation 1555, 25.3s, the app's 25s limit) did not reproduce: 6 to 14s in 3 runs.

55. **Phone calls into WhatsApp: decisions before `CALL_CONTEXT_ENABLED` goes on (2026-11-04).** (a) A complaint
    raised off a call sits open with no triage question asked, because nobody may message her because of a call.
    Her next message then gets the flow's standing line for an open P1/P2 (`FOLLOW_OTHER`). The agent spoke to her,
    so that seemed right; Thomas may want otherwise. The P1 has no owner, as for any P1 (see below). (b) A call
    with no WhatsApp conversation cannot raise a `cb_tickets` complaint: it needs `conversation_id`. Those calls are
    `unmatched` and the job never reads them for a complaint, so a helper who only phones is the portal's
    `call_tickets` to catch, and `complaint_level` there is the portal's to fill. (c) One 8-digit number
    is the caller on 46 calls and is on no conversation, so nothing is merged, but it looks like one of our own
    lines; name it in `CALL_CONTEXT_AGENCY_NUMBERS` if so. (d) LID rows hold no phone number, so a client whose
    conversation row is keyed on one is `no_conversation` (section 9.16). (e) Whether the portal should show
    `follow_ups[].source`; today a call note reads as an ordinary follow-up that starts "Phone call on".

56. **RESOLVED 2026-11-04: `CB-2026-0160`, a test row on production, was deleted on the user's go-word.** It was open, high
    priority, `dispute_assault`, assigned to an admin, on conversation 77 (a real client's thread, last message 8 Sep), with
    one `cb_handovers` row (`dispute_escalation`). Its text was a selfcheck fixture. Written 2026-11-04 13:18 UTC by a draft
    of a selfcheck case; see the change log. No message went to the client, the chat was not paused, and no assignment moved.
    The ticket number stays unused: the counter was not reset.

57. **Thomas's review of 15 Nov: what is still open (2026-11-19).** (a) Wording PENDING THOMAS
    APPROVAL: every intro purpose clause but new hire's, the special-requirements question, the
    job seeker's document request. (b) The acknowledgement when a job seeker sends a file is not
    built: media is stored, but whether an agent can open it is the OS Portal's, not checked here.
    (c) FIXED 2026-11-19 (`HOUSEHOLD_NEGATION_FIX_ENABLED`): "i don't have wife" was read as a
    wife in the household. (d) A
    returning hiring client's intro line lands on the turn of their help-type answer, so the
    acknowledgement is skipped for them. (e) The model may reword the special-requirements
    question like any other; the written text is the fallback. (f) The complaint name question and
    its thank-you line are PENDING THOMAS APPROVAL. A P4 answered and then closed with "no" or
    "thanks" raises no ticket, so she is not asked her name there: there is nowhere to save it.

58. **reset-ui is disabled until `RESET_ALLOWED_NUMBERS` is set on Vercel (2026-12-15).** The guard fails closed:
    empty, missing or with no usable number, every clear is refused with "Reset is disabled: no allowed numbers
    configured." (`env.resetEnabled`). Before the push, set it on the reset-ui Vercel project to the same list as
    `BOT_ALLOWED_NUMBERS`, or Clear chat stops working for everyone. Also confirm
    `SUPABASE_DB_URL` is set there, or Clear chat keeps the older reset and still fails on a lead with matching
    data. The portal's own per-conversation tables (`wp_chat_contact_*`, `household_members`,
    `organisation_people`, `person_numbers`, `group_members`, `inactivity_flags`, `conversation_reads`,
    `employer_link_alerts`) are not cleared: the bot does not read them and the conversation row is kept.
    Master records (`employers`, `candidates`, `placements`, `cases`) are not either: `purge_test_contact.py`.

59. **Thomas's testing of 29 Nov - 15 Dec: still open (2026-12-15).** (a) PENDING THOMAS
    APPROVAL: the send-back wording, the corrections wording, the staff "noted" line, the
    name-denial and who-am-I lines other than his own, and the intake message for every
    service but new hire (prompt.md, last section). (b) Send-back still asks the client's own
    name, by the standing rule that every employer intake does (FIX 2 lists only the helper's
    name and last day; FIX 6 and section 5 require the client's). (c) Conversation 1687's number
    still has bot-written lead L-2026-0002 ("greta") from the send-back test; no case or
    placement, so `purge_test_contact.py` is not needed for it. Thomas's own number now holds
    no lead, employer, candidate or ticket. (d) Live-model check: the model paraphrases a
    field's question; only the household question is pinned to its wording.

60. **The live WhatsApp test of 16 Dec: still open (2026-12-16).** (a) PENDING THOMAS
    APPROVAL: the three send-back re-ask lines (prompt.md, last section). (b) A request to
    speak to someone no longer blocks case questions, so "any update on my case?" after it is
    answered normally, and with the real model it raised a second (case-enquiry) ticket rather
    than landing on the staff one. (c) A client who answers the name question with "ok" twice
    has the name passed to the team and filed "not provided", by the never-three-times rule.
    (d) The model-written name question ("...so we can recommend someone who suits your
    needs") overlaps Thomas's intake message; waiting on Thomas, not changed. (e) The ticket
    header's "Contact type" is `wp_chat_conversations.contact_type`, written only by the contact
    lookup (master records and leads, `webhook.identify_contact`); `captured_info.contact_type`
    is `effective_contact_type`, the bot's reading of the chat. A new number with no record
    shows "Unknown" in the header and "employer" in the captured info until its next lookup
    finds the lead the bot opened. The bot writes neither wrongly, so nothing changed.
    CB-2026-0331 and 0332 were removed by the test's Clear chat and could not be read.
    (f) `NO_QUESTION_TWICE` still moves on after a 3+-word non-answer outside send-back.
    (g) Fixed the same day: send-back became home leave on the name turn (section 5). Checked
    and NOT a hole: the staff ticket is stored `fee_enquiry`, but both topic maps key on
    `captured_info.topic_key` (`speak_to_staff`), and `ticket_creator` never writes the stored
    value into the bot's `service_type`, so no later turn is steered into a fee flow; a real fee
    question is answered, not held. The "Dropping service_type='send_back'" log line is the
    portal column only: the bot never reads that column back.

61. **Confirmation before the closing (2026-12-16): what is still open.** (a) PENDING THOMAS
    APPROVAL: every line of the details summary (the heading, the labels, "Updated.", "No
    problem — what would you like to change?", the question line, the ticket note). The
    helper's two closing messages are APPROVED and to be shown to him. (b) **A client who never
    answers "Is everything correct?" gets no ticket.** The lead was opened early with the name
    only; the answers reach the lead (`_finish_lead`) and an agent (the ticket) only at the
    closing, so until then they sit in the checkpoint alone. If the client writes again within
    `INTAKE_STALE_HOURS` (6), the summary is still pending and "yes" closes it. After that the
    stale-intake reset drops the collection (and the pending summary) and the next message
    starts fresh, so the answers are lost. Proposed, not built (no timer): exempt a pending
    summary from the stale reset, and on the first message after the window raise the ticket
    from the details as shown, marked "not confirmed by the client", before handling the
    message. (c) A helper mainly not writing English keeps the earlier close; the summary itself
    is English for everyone. (d) A bare "none" inside a combined reply ("8. none" to the extra
    duties) is dropped by the extractor's cleaning and shows as `Not provided`; pre-existing,
    the client can correct it on the summary. (e) The live-model harness (outside the repo)
    passed hostnames to its allowlist as bytes and so refused OpenRouter; fixed for this
    change's live check. Earlier live checks run with it may not have reached the model.
    (f) 2026-12-16 data fixes: the client's words depend on the model quoting them; when it
    gives none (or a quote not in the message) the filed value shows, bucket included. The
    count guard covers bedrooms and bathrooms only; the count reconcile covers kids, adults and
    elderly. "3 kids aged 3 and 6" keeps the two ages given and does not ask the third. Label
    wording and the two new lines ("I've also changed ... to match", "Is your household now
    ...?") are PENDING THOMAS APPROVAL.

62. **Helper complaints, live tests of 17-18 Dec (2026-12-18): what is still open.** (a) PENDING
    THOMAS APPROVAL: the lines in prompt.md's last section (SAFETY_ADDED, the safety re-ask,
    "I'm glad you're safe right now." + what happened, "Thank you for letting us know.", "Thank
    you for telling us.", and the 999 sentence added to the reference message). (b) Reported
    and not changed, as instructed: "during the next working day" in the NOT-safe (P1)
    message; no "Hi, I'm Claire" on the first complaint reply; a food complaint answered "no"
    to "are you safe?" gets the police/999 (P1) message; the extra questions (when it
    happened, the employer's name, what she wants). (c) The 10-minute rule applies only to a
    message that would bring back the SAME safety template. Any other message in the window
    (e.g. "please help" after P1) still gets its usual follow-up. (d) A bare "no" answering
    "Are you safe right now?" still gets the short wait (2.5 s, `DEBOUNCE_AFTER_OUR_QUESTION`),
    so a second message 2-7 s later is often its own turn. It now gets the short line, not the
    template again. (e) "What happened" is also asked after the suicide template's "I'm ok",
    because the brief said every path; Thomas may want that path left out. (f) CB-2026-0344 to
    0346 were issued (counter 347) and are no longer on `cb_tickets`, so whether the 12:43 UTC
    failure left an orphan cannot be told from the database now. By design it would not: the
    ticket is raised before the send, carries the case, and the next turn reads it from
    `blocked_topics`. (g) The 12:43 UTC failure's own rows are gone, so its conversation could
    not be identified.

63. **Complaint follow-ups on c1750d3 (2026-12-18): open items.** (a) PENDING THOMAS APPROVAL:
    the P1 closing "When you are safe, please reply "safe" so we can continue helping you.", and
    the shortened reference message "Your reference is …" (+ the 999 sentence) after P1/P2. (b)
    CB-2026-0349 opened a second case because CB-2026-0348 no longer existed. Production holds
    no 0347 or 0348, and no message on 3766 before 13:22 UTC, though both were there that
    afternoon, so a Clear chat ran between the two tests. A deleted ticket is never joined, by
    design. The "fails open" gap is closed anyway. (c) "Same employer" is read as "same
    chat": a helper has one chat with us, and no complaint records her employer. (d) The P1
    message keeps its reference (item 2's wording names it). Decided 18 Dec: on the P1 path
    that is the only time she sees it (`P1_REFERENCE_ONCE`); later replies say "your case"
    without the number. (e) The service_type
    options for a non-safety complaint are in the 2026-12-18 follow-ups report (dispute_salary
    kept, no change to the portal or the constraint). (f) The P2 path does not ask "what
    happened" when triage ran out of questions (four asked, Q6 not reached), as before.

**Waiting on Ming Hwee, not on code.** None of these is a defect; each is a decision or
a figure only the agency can give, and the bot quotes or does the right thing the day it
arrives. Gathered here so they are asked in one conversation instead of rediscovered one
at a time.

- **The final pricing and fee structure, per service** — their own point 4, and the
  thing that blocks the Cost/Fee step of the flow they asked for in point 5. The bot
  already quotes a fee wherever the agency has given one (`FEE_STATED_SERVICES`:
  renewal, passport renewal, home leave) and defers everywhere else. Nothing here
  needs changing when the figures arrive; they are rows.
- ~~**And the half of that which is a decision, not a figure: may a new hire's cost
  be quoted at all?**~~ **ANSWERED 2026-09-22, and built.** What was put to them:
  their 2026-09-17 flow puts Cost/Fee immediately after Process & Timeline, their
  2026-09-04 instruction says a new hire's price never reaches anyone before a
  salesperson has spoken to them, and `quotes_hiring_package_cost` enforced the
  second. They settled it by sending the fee schedule and asking in as many words
  that the bot answer *"How much does Philippines transfer helper cost?"* with
  $1,688. `new_hiring`, `transfer` and `transfer_employer` have left
  `COST_WITHHELD_SERVICES`. **`direct_hiring` and `replacement` have NOT** - the
  schedule gives no figure for either, and their own rule stands: *"the service
  which do not have the timeline and cost ... live agent will handle that"*. Those
  two are what is still open on price, and the answer is a figure rather than a
  decision.
- ~~**Should a helper's religion be collected?**~~ **ANSWERED 2026-09-17, and
  built** — see the change log. What was put to them: we already hold
  `candidates.religion` on every live row, no flow asked it, and the thing it decides
  in a placement was already asked of both sides as a matched pair (*"would she need to
  handle pork or beef?"* / *"are you able to handle pork or beef?"*). Their decision was
  to ask religion **in place of** that pair, on both sides, because it is the higher
  priority for them. Done. **What is still open is the half that leaves behind:** an
  employer's pork/beef requirement is now captured nowhere, and religion does not
  predict handling reliably. The helper's own side survives on the registration form
  (`biodata.commitments.handle_pork` / `handle_beef`) and `halal kitchen` is still a
  cooking option, so a consultant is not blind — but if they want the employer's
  dietary requirement back as a question, it is one field beside the religion one
  rather than inside the cooking question it used to share.
- **The helper complaint guidelines: what is still theirs (2026-11-04).** Approve the three follow-ups
  on an open P1/P2 case and two lines the guidelines give no wording for (a fact added to a P3 case, a
  P4 ticket's message), plus the warmer questions, follow-ups, best-time line, short reply and rest-day
  reflection of 2026-11-04, and the P1 suicide template, one sentence of the P1 emergency template and the
  995 follow-up of 2026-11-05 (`WARM_P1_WORDING`), all marked PENDING THOMAS APPROVAL in `complaint_templates.py`. Whether Saturday
  counts as a working day, and the public holiday list. **Who is told when a P1 arrives**: the ticket has
  no owner by instruction (the FCC pool) and nothing notifies anyone, where the old crisis ticket went to
  an admin. Until that is decided every P1 is marked Escalated on the tab.
- **Helpers' names on placements.** Most live `placements` rows carry no
  `candidate_id`, so for those clients we cannot name the helper and the bot
  asks for her name instead of confirming it. Filling `candidate_id` in the
  portal is all it takes; no code change (Batch G, 2026-10-15).
- ~~**The Indonesian and Myanmar salary floors.**~~ **ANSWERED 2026-10-15**
  (decision C: ID S$550, MM S$500, in `cb_kb_rules` and the budget bands). The Philippines now has one (S$650
  fresh, from S$670 experienced) and it is enforced in the budget question. The KB's
  own figures for the other two are the ones that were already there and nobody has
  confirmed them, so they are not treated as floors. If Indonesia and Myanmar have
  minimums too, they are one line each and the same machinery applies.
- ~~**Whether `replacement` and `transfer_employer` should explain themselves too.**~~
  **ANSWERED 2026-09-18, both halves, and built.** They said so the way they say
  everything - by testing the flow and objecting to the silence. `replacement`
  first ("after getting all the required details the bot should reply the process,
  required documents, timeline and the cost"), then `transfer_employer` hours later
  ("after getting all the required details bot didnt message the process,
  documents, timline, cost/fees"). **No employer intake briefs at neither end any
  more**, and the self-check's list is empty rather than deleted. Recording them
  here as decisions rather than omissions is what made each one a single entry to
  close. What is still open is one BRANCH, not a service: an employer RELEASING
  their helper is gated out of `rest_day`, so that half still closes on the bare
  handover line. Its flow is four questions and both of its own fields are
  optional, so there is no key reliably filled a turn before the end - the honest
  fix is a second key, not a guess at one, and nobody has tested that half.
- **The WhatsApp Business away message.** Their own team asked, 2026-09-17: *"Why is
  there an immediate message that says reply next day when it is during working
  hours??"* - *"Thank You for your message. Our team will reply to you next following
  working day."* arriving at 1:42pm on a weekday, before Claire's own reply. **That
  string is in no file in this repo**: it is the away message configured on the
  WhatsApp Business handset, and nothing here can change it. `message.is_auto_reply`
  exists to RECOGNISE it so it is not mistaken for an agent taking the conversation
  over, which is our entire involvement. Turning it off, or setting its hours to match
  the office's, is two taps in WhatsApp Business and theirs to do.
- **Which MRT station the office brief meant.** Their words were *"Find Ming Hwee
  Agency at Exit D MRT Station"* — an exit with no station. The rows say **Chinatown
  MRT, Exit D**, which is the station People's Park Centre sits on and matches the
  `branches` row's own name (`CHINA TOWN`), but it is the one detail in the 2026-09-16
  load that was inferred rather than given. A client acts on it by getting on a train,
  so it is worth one line of confirmation. **And the other half: are Jurong, Tampines
  and Woodlands genuinely gone, or never existed?** The prompt claimed all three; the
  database, the Client Service Agreement and their own brief all say one office. The
  bot now says one. If there are others, their addresses are one row each.
- ~~**Which consultants receive new leads**~~ **ANSWERED 2026-10-08**: every active
  salesperson in `profiles`, in turn, one salesperson per client conversation. Built.
  (The tenant now holds exactly three `sales` profiles, all `@minghwee.com`, Shirley
  among them; the development accounts and her `admin` archetype noted here before are
  gone.) The portal link is our own table, so nothing of the portal's needs their go-ahead.
- **The medical insurance minimum** (§9.14). Three figures in the knowledge base and the
  bot may quote any of them.
- **The Settling-In Programme window.** Their flow says seven days; MOM's requirement for
  a first-time helper is tighter, and a missed registration is a penalty on the employer,
  so the rows say "within the window MOM allows" until this is confirmed.
- **Myanmar passport renewal AND Myanmar home leave**: no fee, no timeline, no
  document list, and no confirmation that the three-form passport route still
  stands as the 2026-09-07 document described it. Nothing is quoted for Myanmar
  because nothing was given — both closing briefings correctly defer the price to
  a consultant. The one thing that does leak through is a Myanmar home leave being
  told we need "a copy of her passport", which is the INDONESIAN row's item
  arriving via the `nationality='all'` row; NRIC and work permit are grounded for
  everyone. Recorded 2026-09-17 rather than guarded, because the honest fix is a
  Myanmar row from them, not a rule inferred from the other two.
- **A grounded salary band**, so the budget question can explain itself. Today the model
  supplies a range from its own knowledge and `ungrounded_figures` bins the whole reply,
  leaving the client the bare question (2026-09-09 C).
- **Payment.** Their stated end state is a payment link in the flow, then forms, then
  processing. **Nothing in this bot takes money**; the knowledge base only says who will
  raise it and when.
- ~~**Should the safety reply to a harm report carry the ticket reference?**~~
  **ANSWERED 2026-10-30: yes** (`CRISIS_REPLY_COMPLETE`). Every
  other handover does since 2026-10-12. It is one constant,
  `handover_executor.SAFETY_REPLY_SHOWS_REFERENCE`, and off until they say.
- **Whether "a live agent will reach out within 24 hours" is a commitment they want to
  make.** `strip_handover_talk` removes promised times deliberately, and a promise the
  agency cannot keep is worse than none — so this needs to be a carve-out they ask for,
  not a prompt tweak. **Answered for COMPLAINTS on 2026-10-07** - their own example says
  "a senior team member will contact you within [one working day]", so a complaint says
  exactly that (`ticket.COMPLAINT_RESPONSE_TIME`). The bracket in their message reads
  like a placeholder, so confirm the wording. Every other handover still promises no
  time, and that half is still theirs to decide.
- **The replacement and refund terms for a DIRECT HIRE.** Asked for by name on
  2026-10-07, and not in our records: the knowledge base says only that they are in
  the Service Agreement at the direct-hire rate, and the row written that day says
  exactly that and that our agent goes through them. A row of their actual terms is
  one entry in `load_service_notes.py`.
- **Widening `cases_case_type_check`** so a passport renewal or a replacement can be
  opened as a typed case at all (§9.11). The portal's constraint, and their call.
- **A helper-facing transfer document list.** The checklist they sent on 2026-09-10 is
  the employer's — their NRIC, their income proof, the forms the new employer signs — so
  it is filed `contact_type='employer'` and a HELPER asking what *she* needs gets a
  holding line. If she should be answered rather than handed to a human, that content has
  to come from them.
- **Whether "1 to 2 weeks from the interview" is the number they want quoted as the
  transfer timeline overall.** Their 2026-09-08 table gives it, and every employer-facing
  row now states it (2026-09-10) — but a client hears "how long does a transfer take" as
  end to end, and the figure excludes finding and shortlisting the helper. If they mean a
  longer number for the whole thing, it is one row to change.
- **Whether the helper-facing "2-4 weeks" is the same span or a different one** (§9.15).
- ~~**What a HELPER pays us, if anything.**~~ **ANSWERED 2026-09-10** — *"there is no
  fees, the candidate does not have to pay any fees for this"*. It is now a row of its
  own (`general` + `candidate`), and a job seeker asking it is answered rather than
  handed to a human. What is **still** open is the half beside it: the KB tells her, in
  her own language, that *"Often you do not pay cash — instead, money is taken from your
  salary for the first months. This is called a placement loan"*, and lists **"Ming
  Hwee?"** among the possible creditors. Those two are compatible — we charge her
  nothing, her home-country agency may not — but only Ming Hwee can say so, and the
  new row deliberately does not deny the loan. **Does a helper placed by Ming Hwee
  carry a placement loan, and to whom?** See also §9.17.
- **Corrected copies of the six original source documents** before any of them
  is re-uploaded through kb-admin (2026-10-05, §11 session 3 (F)). The files on
  hand predate the live corrections, and uploading them as they are would
  publish the old figures again.
- **What a helper can expect to earn.** *"What salary will I get"* scores **0.000** for a
  candidate - nothing in the KB answers it. The same missing grounded salary band as
  §9's entry above, from the other side of the desk.

## 10. Operations

```bash
# deploy
git pull && docker compose up -d --build     # code change
docker compose up -d                         # .env change only (NOT `restart`)

# verify a deploy actually took
docker compose exec chatbot grep -c created_lead_kind /app/app/graph/state.py
docker compose logs chatbot | grep "Safety gate"

# diagnostics (all read-only)
python scripts/smoke_nodes.py          # RUNS each node with the LLM and DB stubbed. Run this FIRST.
python scripts/selfcheck_reset_ui.py   # reset-ui/ still clears what reset_conversation.py clears
(cd kb-admin && npm run selfcheck)     # kb-admin: writes only via its kb_admin_* functions, auth and role
                                       #   on every route and action, no secret leaked
(cd kb-admin && npm run dev:test)      # kb-admin on 5177 against TEST (.env.test.local)
python scripts/selfcheck_flows.py      # behavioural assertions; also runs IN the container:
                                       #   docker compose cp scripts/. chatbot:/app/scripts
                                       #   docker compose exec chatbot python /app/scripts/selfcheck_flows.py
                                       # Note the `/.` — see "the second copy" below.
                                       # Run from /app (the image's WORKDIR, the default for
                                       #   exec). There it prints "SKIP (not available in this
                                       #   environment)" for the cb_kb_rules values (RULES_FROM_DB=true
                                       #   cannot be read offline) and for the checks reading
                                       #   portal-ui/ and prompt.md, which are not in the image;
                                       #   from the full repo they all run (2026-12-16).
                                       # Verifies BEHAVIOUR, not grep counts — see the note below.
                                       # The offline suites import scripts/no_network.py first: no
                                       #   credentials, no sockets but loopback, no psycopg, and they
                                       #   fail if anything tried. selfcheck_golive asserts each has it.
python scripts/selfcheck_golive.py     # the 2026-10-23 replays: staff message + client
                                       #   "Okay" -> silent, quoted staff message -> silent,
                                       #   internal number, picked-up ticket, stale intake +
                                       #   "ok", helper rights -> the list, no ticket. No network.
python scripts/smoke_resilience.py     # startup, health and shutdown, in seconds, no
                                       #   network. smoke_nodes.py runs it too.
python scripts/selfcheck_suggest.py    # POST /internal/suggest end to end with the DB,
                                       #   the model and WhatsApp faked. No network.
python scripts/selfcheck_help.py       # Help end to end, faked DB/model/search, no network.
HELP_SECRET=<value> python scripts/help_replay.py [--show id,..] [--only id,..]
                                       # replays the 45 golden questions against a running
                                       #   Help (default http://127.0.0.1:8001). Real model,
                                       #   KB read read-only; writes nothing.
# Help deploy (docs/DEPLOY_HELP.md): append HELP_SECRET to .env (openssl rand -hex 32,
#   never printed), then
docker compose up -d --build chatbot-help    # Help only; the chatbot container is untouched
curl -s http://127.0.0.1:8001/internal/help/health   # {"ok":true}
#   then paste docs/nginx_help_location.conf's block, sudo nginx -t, reload.
# Help rollback: docker compose stop chatbot-help, and remove the nginx block.
#   A plain `docker compose up -d --build` builds and restarts BOTH services.
python scripts/selfcheck_recognition.py   # 4 contacts (case employer, past placement,
                                       #   candidate, new) through identify, the webhook
                                       #   payload and the real nodes on a fake DB; no
                                       #   network. Findings labelled code / missing data;
                                       #   exit 1 only on a network attempt or a crash.
python scripts/selfcheck_kb_prep.py --offline   # rules table, fallbacks, loader
                                       #   ownership, preview guard. No DB.
python scripts/selfcheck_kb_prep.py --expect-ref <ref> [--preview]
                                       #   + DRIFT (table == code defaults) and a
                                       #   preview that must write nothing. Read-only.
python scripts/load_service_notes.py --expect-ref <ref>   # the loader now REQUIRES
                                       #   the ref it may write to (not for --dry-run)
                                       #   and never touches a row tagged managed_by=ui
python scripts/apply_sql.py --expect-ref <ref> scripts/sql/<file>.sql
python scripts/backfill_replaced_threads.py  # lists replaced threads; --apply --expect-ref <ref> records them
python scripts/gen_fee_locked.py [--check]   # the KB watcher's fee lock from the loader
                                       #   -> kb-admin/lib/watcher/fee-locked.ts + the 015 SQL arrays
python scripts/preflight.py            # go-live gate: KB, agents, branch, portal bridge
python scripts/check_retrieval.py      # retrieval calibration; tunes RAG_SOFT_FLOOR
python scripts/e2e_services.py         # walks all 7 services end to end against the
                                       #   real model and grades the transcripts.
                                       #   ~25 min, ~270 LLM calls. Writes nothing.
python scripts/seed_case_testdata.py   # the ONLY selfcheck that writes. Creates three
                                       #   cases down the three paths get_cases reads,
                                       #   runs the real lookup, deletes them again.
                                       #   `cases` is empty, so there is nothing live to
                                       #   test against. Add --keep to leave them, and
                                       #   --phone +65... to hang them off a number you
                                       #   can message from, which is the only way to see
                                       #   the case context in a reply. --remove clears
                                       #   a --keep run. Never touches a row it did not
                                       #   create.
python scripts/watch_conversation.py --follow
docker compose logs chatbot | python scripts/latency_report.py   # p50/p90 per step

python scripts/unsilence_conversation.py --list       # stood-down threads the bot should own
python scripts/unsilence_conversation.py +6591234567  # put the bot back, thread KEPT

# DESTRUCTIVE — test numbers only
python scripts/reset_conversation.py +6591234567          # full clear: prints the plan only
python scripts/reset_conversation.py +6591234567 --yes    # ...and runs it, backup to ../Minghwee_backups/resets
python scripts/purge_test_contact.py +6591234567         # show what holds the number
python scripts/purge_test_contact.py +6591234567 --yes   # ...and delete it
```

**`selfcheck_flows.py` reads data; `smoke_nodes.py` runs code. You need both.**
2026-09-04: `selfcheck_flows.py` passed all 18 assertions inside the running container
while `info_collector` raised `UnboundLocalError` on **every single turn** — the intro
note read `first_contact` eighty lines above the line that assigned it. Nothing caught
it: it compiles, no linter is installed, and the graph swallowed it as `bot_confused` and
handed each message to a human, so the symptom the client saw was the bot silently not
replying. `smoke_nodes.py` executes each node against seven stub states with the LLM and
`_open_lead_early` patched out, and fails all seven on that bug. **Run it before every
deploy.**

**Verify a deploy by behaviour, not by grep counts.** `grep -c` counts matching LINES,
and a predicted count is a guess about how many times a token was written — it goes wrong
often enough to be worse than useless, because a wrong prediction looks like a failed
deploy. `scripts/selfcheck_flows.py` asserts the things that actually matter (an employer
taking on a transfer is not asked the helper's name; a helper-initiated transfer reads as
a candidate; the hiring total is blocked while salary is not; neither renewal flow asks
for a case ID) and exits non-zero on any failure. Note `scripts/` is NOT in the image, so
it has to be copied in first — and that copy lives only in the running container's
writable layer, so it is lost on the next recreate.

**And the second copy goes to the wrong place.** `docker cp` into a destination
directory that **already exists** copies the source *into* it, so
`docker compose cp scripts chatbot:/app/scripts` creates `/app/scripts` correctly on a
freshly recreated container and then writes `/app/scripts/scripts/` on every run after
that. It prints `✔ Copied` either way. Live on 2026-09-10: a self-check was run against
a copy several commits old, reported **ALL PASS**, and was believed — the only thing that
gave it away was that two assertions known to be in the file did not appear in the
output. **A self-check that silently runs an old copy of itself is worse than no
self-check**, because it is evidence pointing the wrong way. Use `scripts/.` (copy the
contents, overwrite in place) or `rm -rf /app/scripts` first. Proven by the fix rather
than by reading the docs: the same command produced a stale script with the directory
present and the current one without it.

**A reset does NOT make a converted number look new again.** `reset_conversation.py`
clears the chat — messages, tickets, handovers, the checkpoint, the identity on the
conversation row — and stops at the platform's own tables, which is correct for a real
client. But the moment the portal converts a lead it creates an `employers` row **and** a
synthetic `profiles` row (`employer+<hex>@no-email.local`), and `identify()` matches a
phone against `employers` FIRST. So a converted test number stays recognised through any
number of resets: live on 2026-09-09 the agency reset conversation 3766, deleted its
lead, and still got *"Hi tunaktun"*. `scripts/purge_test_contact.py` closes that gap —
it prints everything first, deletes nothing without `--yes`, **refuses a contact that has
any placement** (a placement means a real client, not a test number), and keys every
delete on a resolved row id rather than the phone. Note the order it has to use:
`wp_chat_conversations.matched_employer_id` is a foreign key to `employers(id)`, so the
conversation's identity is blanked BEFORE the employer row goes — the other way round
fails on the constraint, after the leads and tickets have already been deleted.

**Resetting test data.** `reset_conversation.py` deliberately never deletes from `leads`.
Because of §1B a reset number therefore keeps its lead and will not produce a new one —
this looks like a bug and is not. To test lead creation properly, use a number with no
lead, **or delete the lead row and that thread's checkpoint together**. Deleting the lead
alone is what broke conversation 36: the checkpoint kept pointing at the dead row and
every ticket insert failed the foreign key, silently, ten times in twenty minutes.

**Verify a data migration against EVERY column, not the ones you expect to change.**
Export the table read-only before the migration, export it again after, and diff
every column of every row; the only differences allowed are the ones the migration
is meant to make. On 2026-09-24 the KB tagging migration was verified on the test
copy against a chosen list of seven content columns, reported "no other column
touched", and then on production also moved `updated_at` on all 401 rows through a
`BEFORE UPDATE` trigger nobody had listed. A subset check can only find what you
already thought of; triggers, defaults and generated columns are exactly what you
did not. Compare values, not strings: the REST export and a psycopg export format
the same timestamp and numeric differently.

**Commit the files you changed, not `git add -A`.** This repo is edited from an IDE and
from scripts at the same time, so the working tree routinely holds changes the commit in
front of you did not author. On 2026-09-10 a `git add -A` swept an unrelated one-line
edit into a documentation commit and put a **false claim** on `main` — the 2026-09-01
entry rewritten to say the model switched to Sonnet 5 *"from gpt 5.6 luna"*, a model that
did not arrive until 2026-09-03 and is contradicted two entries above it. The change log
is the only record of why the code looks the way it does, so a wrong line in it is worse
than a wrong line in a comment. Run `git status` first and commit by name.

---

## 10a. Phase 3 progress

The staged programme run from 2026-10-12 (v2 prompt): one commit per step,
stop and report after each, never deploy, production read-only, every new
behaviour behind one switch. Details of each step are in §11.

| Step | What | Commit |
|---|---|---|
| 0 | Stop tracking `.claude/settings.json` (it carried the webhook secret) | `ffc9928` |
| A | Valid production baseline; e2e harness checks brought up to date; prompt.md tracked | `0a02792`, `8f470be`, `d3355f7` |
| 1 | `TURN_TIMING` log line per turn + `scripts/latency_report.py` | `290ea5a` |
| 1b | Typing indicator, smart debounce, shorter send pause, embedding cache, LLM timeouts | `be75cd8` |
| 1c | Short debounce for an answer to our own question; smoke never calls Whapi | `60c57f7` |
| 2 | Every handover tells the client its ticket reference | `da84d2e` |
| 2b | Reference on every parked reply; a detail stays on its open topic | `5fdaa71` |
| 2c | A briefing fetches its own records ($695); no "(MDW)" before a possessive | `35286ae` |
| 1d | No Whapi `typing_time` under the indicator; search embedding starts beside the classifier | `d765360` |
| 2d | An update request on a parked topic gets the status, never "Noted" | `c34e48c` |
| 3 | A message not mainly in English always gets the harm check | `cfc0618` |
| 2e | The reference as the agency's sentence, in the reply's language | `ab4bd17` |
| 4 | Nationality-fee guard: no other nationality's fee, no fee where none is held | `48f889f` |
| 4b | Fee nationality from message, collection, then parked ticket; no "approximate" without a figure (item 17) | `fc55045` |
| 5a | Stray-script guard (item 15): glitch strings and foreign-script runs cut from the reply | `e8ca470` |
| 5B | Batch B (wording): items 1, 3, 4, 5, 9, 11, 17 | `c7bcdb8` |
| 5B2 | Batch B2 (phone-test fixes): reference never reused, fixed fees stated plainly, "why this much", name case, caring line, no re-introduction, phone validation | see git log |
| 5C | Batch C (behaviour): items 6, 7, 8, 10, 12 | see git log |
| 5E | Batch E (14 Oct phone test): items 1-11; 12 waits on a decision (section 9.40) | see git log |
| 6 (1-3) | Combined questions: `Field.ask_with` + `paired_field`, rule 8 / style guide to one topic per message; no pair wired | see git log |
| 5F | Batch F: "immediately" as said, no bare-name opening, safety reply names nobody (item 13), Indonesian not Malay (item 14), reference as inline code (item 16); item 2 stopped (section 9.41) | see git log |
| 5G | Batch G F3 (item 2): an employer relaying a helper is a third party, handed over | `62c78a7` |
| 6 (4) | The approved question pairs wired | `e9f0ca9` |
| 6c | One question at a time or all at once, the client's choice | `4d7b251` |
| 6b | Extraction beside the classifier when the client answers our question | `a9754ba` |
| 7 | Escalation audit, read-only; report outside the repo (`Minghwee_backups/step7_escalation_audit_2026-10-15.md`) | `0e80fac` |
| 8 | Recognition harness `scripts/selfcheck_recognition.py`; no seeding (live run waits on a choice) | `84e59ff` |
| 5G' | Batch G G1-G7: crash retry and label, welcome before the style offer, > 6 h, case-number guard, candidate name/country/welcome | see git log |
| KBW | KB watcher stages 1-3 (Thomas's item 5): watched pages, scheduled re-check, review queue; all off | see git log |
| KBW2 | Fee lock eased for government figures (warning + required tick, KB008); migration 015 applied to production | see git log |
| KBW3 | "No readable main text" diagnosed: extractor reads ASP.NET form-wrapped pages (MOM); blocked / maintenance / JS pages explained; render-service/ for JS pages | see git log |
| KBW4 | Drafting: overlap check (change instead of a duplicate, similar-entries panel, conflict tick KB009), low-value and index pages dropped (suggested sub-pages), approver re-draft; migration 016 written, not applied | see git log |
| KBW5 | Migration 016 applied to production; quote matching ignores spacing; a change that drops live facts is blocked ("Points removed"); rewording-only changes not proposed | see git log |
| KBW6 | Changes to live entries are additive: the model returns additions and contradicted replacements, kb-admin builds the entry; review shows added / replaced / unchanged | see git log |
| KBW7 | The live existing-entry search reads the entries' text (kb_admin_match_live returns none); a failed search stops with "Couldn't check existing entries" | see git log |
| KBW8 | All five client sites: per-source render (render-service with system Chrome + allowlist), non-English pages, approver-only unverified connection, failed drafts retried; migration 017 on production (2026-10-16) | see git log |

**Before go-live, added 2026-11-04:** checkpoint pruning (section 9.50) and `client_notes`
(section 9.53). Both plans are decided and neither is built. The deploy steps for the work
so far are in `docs/DEPLOY_2026-11-04.md`.

**Still to do, in order:** Step 5 is done (every item, the last being item 2 in Batch G), Step 6 is done (parts 1-4, 6b, 6c), Step 7 (escalation audit, read-only, report outside the repo),
Step 8 (recognition harness: build, then stop before seeding with two options;
the webhook builds `known_helpers` only when `contact_type == "employer"`).
Final report: the unused `_carries_an_overview` in `scripts/e2e_services.py`
can be removed. Parked, not in the programme: webhook secret rotation, the
reset-ui password and the phone-number scrub (before go-live), fee figures and
`cb_kb_rules`, the replacement scenario flow, cutting new-hiring questions,
medical insurance rows, the supplier reply language ("respond in English",
waiting on the client), the reference in the safety reply, the KB watcher.

**Step 5 queue** (prompt contradictions and wording; same method: reproduce,
fix, replay, assert, fault-inject). **Item 15 goes first.**

1. **DONE in Batch B.** Questions per message: the style guide's "ask 2-3 at most" against rule 8's
   one per message. Make the style guide match rule 8 (Step 6 changes both).
2. **DONE in Batch G** (`THIRD_PARTY_EMPLOYER_RELAY`, the agency's decision
   after Batch F stopped on it, section 9.41). A helper offering herself for work: report what the code does for her and
   for a supplier or agent offering a helper; make prompt.md entry 53 match
   (she is collected, a third party is handed over). Stop if the code differs.
3. **DONE in Batch B.** "Depends on the case" (entry 50), banned 2026-09-17: if they asked about
   timing and the records hold none, our agent will confirm the timeline;
   otherwise leave timing out.
4. **DONE in Batch B.** Fixed messages that promise what nobody does: "I am chasing them for you
   now" -> it is with a live agent who will connect shortly (keep the
   reference); "Let me put together exactly what it covers..." -> our agent
   will take them through exactly what it covers.
5. **DONE in Batch B.** prompt.md entries 38-39 still forbid a helper's own home-leave fee, which
   she has been told since 2026-10-09. Describe the code; change no code.
6. **DONE in Batch C.** A mechanical guard: a collection-turn reply must contain the question it
   was meant to ask, else the agency's written question (the transfer_employer
   "I'll ask a few details" that asked nothing).
7. **DONE in Batch C.** Rest days: no or too few rest days -> acknowledge, state the MOM rule in one
   sentence, continue. Only if the KB holds that rule (MOM guidelines); quote
   only it, else stop and report. Never refuse or lecture.
8. **DONE in Batch C.** Timeline mismatch: wanted sooner than the briefing's timeline -> say so in
   one sentence and mention a transfer helper in Singapore is usually faster.
   KB timelines only.
9. **DONE in Batch B.** "First helper": never "as this is your first helper" unless the records
   show it; otherwise "if this is your first helper".
10. **DONE in Batch C.** New hiring: "worked in Singapore before" / "Singapore experience" is an
    experience preference, not a transfer (§9.37). No transfer timeline or fee
    unless she chose the transfer option or said she is in Singapore now.
11. **DONE in Batch B.** Known-helper confirmation: ask once ("Is this home leave for Devi, or
    another helper?"). Never state the helper and then ask about her.
12. **DONE in Batch C.** A conditional fee (the $40 urgent home-leave surcharge) only when the
    client stated the condition (urgent, rushed, emergency, a family matter
    needing fast travel). From the KB rows "Home leave - urgent requests" and
    "Home leave - cost", which stay untouched.
13. **DONE in Batch F** (`SAFETY_REPLY_NO_NAME`). The safety / harm reply never addresses the sender by a record name unless
    the record confirms it is the sender's own (a helper may be writing on the
    employer's thread). Default: no name. Seen in Step 3 (Burmese reply).
14. **DONE in Batch F** (`INDONESIAN_NOT_MALAY`). A client writing Bahasa Indonesia gets Indonesian, not Malay - from the
    client's words, never from nationality alone. Seen in Step 3 ("Sila
    pastikan... hubungi polis").
15. **DONE in Step 5a** (2026-10-13), `guards.without_stray_script`.
    Stray-script guard: remove runs of characters in a script
    that is neither the reply's main script nor the client's, and always
    remove known glitch strings ("天天彩票中奖" ended an Indonesian reply in
    the Step 2e replay). Never strip names, the address, "Claire", CB
    references or digits.
16. **DONE in Batch F** (`REFERENCE_AS_CODE`). Reference shown as a phone link: WhatsApp turns the "2026-0033" in
    "CB-2026-0033" into a tappable phone number. Find a display-only fix that
    keeps the stored number unchanged (WhatsApp inline code, the reference in
    backticks, is not linkified); the formatting guards must allow exactly
    that one pattern. If no clean fix exists, report the options and change
    nothing.
17. **DONE in Step 4b, and on every service in Batch B** (2026-10-13), for the case where we hold no fee: a
    cost with no figure is never called "approximate"; the sentence is "Our
    agent will confirm the cost for a Myanmar helper's passport renewal."
    Elsewhere (a withheld service, a fee not on record for other reasons)
    the prompt rule is unchanged.

## 11. Change log

Append here, newest first. One entry per behavioural change.

- **2026-12-18** - **P1 path: the reference once, in the P1 message** (`P1_REFERENCE_ONCE`).
  Decision on the conflict in section 9.63(d): no reference message after a P1 message; her
  name gets only "Thank you, <Name>. I've added your name to your case."; later replies on the
  case name "your case" without the number (the short "added to your case" line included).
  P2/P3/P4 unchanged. Verified: `selfcheck_golive` 638 -> 643 checks (P1 walk, P1 with
  "no"/"not safe", a case re-graded to P1, the switch off); the reference appears exactly once
  in each P1 chat. Other suites unchanged (smoke_nodes 805, selfcheck_flows 963). One fault
  (the flag never set): five checks red. No production reads or writes.

- **2026-12-18** - **Complaint follow-ups on c1750d3: the suicide path, the P1 closing, the
  reference last on every path, one case while open, one safety label.** Rules in §5, switches
  in §7, open items in §9.63, wording in prompt.md. Production read-only: CB-2026-0349 is on 3766
  (P3 -> P2, ['dispute_salary', 'dispute_assault']). CB-2026-0348 and 0347 are gone, along
  with every earlier message on that chat (a Clear chat). Verified: `selfcheck_golive` 612 ->
  638 (`scenario_complaint_followups`; the four earlier complaint scenarios now run with these
  five switches off, as of c1750d3, so every one of their checks still proves the off state).
  Other suites unchanged. All five off = c1750d3's 14 complaint replays (timestamps masked).
  Switches on: 34/34 general replays and 268 smoke states identical. Seven faults injected,
  seven red; the open-case fault needed both locks removed. Live model (OpenRouter only, fake
  DB): the P2 chat word for word, P1, and a second complaint with the open-ticket read empty,
  all as intended. No production writes.

- **2026-12-18** - **Helper complaints: one safety message per case, a send that timed out,
  the order after "safe", what happened on every path, a question while safety is open.**
  Root causes, from production rows (read-only): on 4443 (CB-2026-0343) and 3766
  (CB-2026-0347), "no" and the next message arrived 2-7 s apart and ran as two turns (the
  second was folded into the next pass). Both turns sent the full P1 template, because the
  severity model re-graded the second message P1 and a P1 reply is must-send. It was not one
  turn sent twice. The 12:43 UTC ReadTimeout's rows had been cleared. `typing_time` is not
  sent while the typing indicator is on, so it did not hold the request open. Fixes are in
  §5, switches in §7, open items in §9.62, wording in prompt.md. Verified:
  `selfcheck_golive` 564 -> 612 (`scenario_complaint_dec18`, tests a-i). 13 existing checks
  were rewritten for the new order or the no-repeat rule, and each switch-off check is kept in
  the new scenario. All six switches off = 7d15b30's 12 complaint replays (ticket data
  included). Switches on: 34/34 general replays and 268 smoke states identical. Nine faults
  injected, nine red. Live model (OpenRouter only, fake DB, one real KB row read read-only)
  on a, b, e, f and i: as intended. The replays also showed an old bug this removes: on the
  food path, her account ("only rice") was saved as her name. No production writes.

- **2026-12-16** - **The details list: the client's own words, no invented count, corrections
  that carry** (`CONFIRM_BEFORE_CLOSE_ENABLED`; bedroom guard `ALL_AT_ONCE_FIX_ENABLED`). Live
  test of 5decfb9, conversation 3766 (read-only): "HDB 4 room 2 bathrooms" was listed "Home: HDB
  4-5 room" and "Bedrooms and bathrooms: 2 bedrooms, 2 bathrooms"; "SGD 600-700" as "$600-700";
  "actually 3 kids" gave Children "3 kids" (ages gone) with Household still "4 adults and 2 kids";
  "Age and experience" beside "Experience: First-timer ok". Rules in section 5, open items 9.61(f),
  wording in prompt.md. The real model filed the household as its own sum "6" with the quote "4
  adults and 2 kids", so the reconcile reads the client's words too. Verified: `selfcheck_golive`
  550 -> 564 (`scenario_live_3766`, the chat word for word, through the real graph); the Confirm 3
  and 11 expectations follow the new behaviour; other suites unchanged. Both switches off = the
  c4e798f replays (34) and smoke states (268) byte for byte. On: the extraction prompt differs
  everywhere (the `_said` note), sent text only on the confirmation lists. Five faults red. Live
  model (OpenRouter only) on the exact chat: the list, the correction and the closing as intended.

- **2026-12-16** - **The send-back opening is laid out** (`SEND_BACK_INTENT_ENABLED`). The KB's
  process came as one run-on line beside the opening and the question. Now: opening, "Here's how it
  works:", the row's sentences as a numbered list (words unchanged, built from the row each time),
  the "Contact Ming Hwee..." sentence as its own paragraph, the question alone last; one paragraph
  when the row will not split (fewer than two steps, or an "e.g." style full stop). The current row
  (read-only SELECT) is pinned in `scenario_send_back_format`, run through the real graph and
  `run_turn`'s guards, which leave it intact. No production writes.

- **2026-12-16** - **A details summary before every intake's closing, and the helper's
  registration close as two fixed messages** (`CONFIRM_BEFORE_CLOSE_ENABLED`,
  `CANDIDATE_CLOSE_V2_ENABLED`). Rules in section 5, open items in 9.61, wording in prompt.md.
  Mapped first: every intake closes in `info_collector`'s completion branch (the fixed direct-hire
  and replacement summaries, send-back's `CLOSING`, the candidate briefing and the documents
  request included), and `route_after_collector` sends `info_complete` to `ticket_creator`, then
  `handover_executor`. The summary is a return before that branch, so the ticket and the closing
  come only after the client's yes. Also fixed: the candidate all-at-once list paired the rest
  days and salary on item 6 (live CB-2026-0334); one question per item now
  (`ALL_AT_ONCE_FIX_ENABLED`). Found while replaying: a correction that opens a detail ("we have a
  dog") was sent as its own "few more" list in all-at-once mode, which swallowed the yes; it is
  shown as `Not provided` in the summary instead. Verified: `selfcheck_golive` 506 -> 544
  (`scenario_confirm`, the 13 tests, through the real compiled graph on a MemorySaver thread);
  `smoke_nodes` 802 -> 805 (three confirmation states; the closing states are marked confirmed
  in the harness); flows 963, reset_ui 47, resilience 244, recognition the same two standing
  findings, suggest 129, help 61, kb_prep 52. Both switches off = the 72b3b98 replays (28) and
  smoke states (265) byte for byte; every switch off = the all-off baseline. On: only closing
  turns differ (the renewal replay's last turn, the candidate closing state). Five faults
  injected (no summary, ticket before confirmation, correction ignored, the two messages
  reordered, renumbered), five red. Real model (OpenRouter only, fake DB and KB, no Whapi),
  cases 1, 3, 4, 5, 11 once: as intended. No production reads or writes.

- **2026-12-16** - **The answer rule reads the question wherever it sits in our last message**
  (`ANSWER_READS_WHOLE_MESSAGE_ENABLED`). The send-back fix above found that
  `answering_our_question` read only a message's first line. Measured on the 27 replays: 19 of 102
  question-asking replies put the question below line 1, on send_back, new_hiring, replacement,
  transfer_employer, renewal, passport_renewal, home_leave and candidate_new_hiring. On each of them,
  a stubbed model slip on the answer switched the service on f778d87 (switch off), and the service is
  now held (switch on). The real model, 2 runs each on 7 openings with the switch off, flipped only
  where the client named another service ("her passport expires next month too" mid-renewal), which
  the rule lets through by design. So send-back was the live casualty, and this closes the same gap
  for the rest. Verified: `selfcheck_golive` 490 -> 506; other suites unchanged (802 / 963 / 47 / 244;
  one `smoke_nodes` run showed the known clock-rollover flake in the rules comparison, two reruns
  clean). Every switch off = the dd49015 baseline; on = f778d87 (27 replays, 265 smoke states, no
  replay turn depends on it). No production reads or writes.

- **2026-12-16** - **A send-back no longer becomes a home leave on the name turn**
  (`SEND_BACK_INTENT_ENABLED`). Live on eb10b39, cleared chat: "send back my helper" ->
  send_back, "i do not need her anymore" -> the name re-asked, "greta" -> the model said
  `home_leave` (0.94) -> "switched from send_back to home_leave", "Thanks, Greta. To arrange the
  home leave..." -> "jane" -> "which country is Jane from?". Cause: the send-back override needs
  send-back words in the message, its hold covered only replacement/new_hiring, and the general
  answer rule missed the turn because `last_bot_line` reads only the first line of our multi-line
  re-ask, which has no "?". Fix in section 5. The portal column was not the cause: the bot keeps
  the service on its checkpoint and never reads the column. Speak-to-staff checked, no hole
  (section 9.60 g). Verified: `selfcheck_golive` 475 -> 490 (the chain, red on eb10b39 then
  green, plus switch and stay controls and the staff checks); other suites unchanged (802 / 963
  / 47 / 244 by the dd49015 count). Switches off = the dd49015 baseline, on = eb10b39 (27 replays,
  265 smoke states). The chain replayed offline (eb10b39 reproduces the live replies) and against
  the real model, 2 runs, held to the last-day question; the real model called "greta"
  `home_leave` 4 of 4 (0.97-0.99). No production reads or writes.

- **2026-12-16** - **Fixes from the live WhatsApp test of dd49015.** Each root cause was
  reproduced offline first:
  - "Sorry I'm not Lucas" on a cleared chat matched no held name and went to the model
    (`names.denied_name`).
  - "ok" was silenced by `closure.needs_no_reply` with the name question pending.
  - The staff request rode the generic action path, so it was filed as a case enquiry (stored
    `transfer`).
  - The send-back opening had no intro.
  - `NO_QUESTION_TWICE` skipped send-back's unanswered name question.
  - The third ask kept the model's whole reply after the team line.

  Fixes in section 5, wording in prompt.md's last section; new setting `ACK_REASK_ENABLED`.
  `selfcheck_flows` now SKIPs, rather than crashes, inside the container (section 10).
  Contact type (section 9.60) is reported, not changed.

  Verified offline:
  - 27 replays (five new live chats): every switch off = baseline exactly; on, only the
    intended scenarios differ. All 265 smoke states are unchanged either way.
  - `selfcheck_golive` 453 -> 475 checks (22 new, word for word from the live chats); the other
    suites the same.
  - Ten faults injected, ten red; the earlier nine still red.
  - `selfcheck_flows` in a container-like copy with `RULES_FROM_DB=true`: baseline crashes,
    new SKIPs 4 and passes.
  - Live model (fake DB, no Whapi, only OpenRouter allowed), cases 1, 2, 3, 6: as intended.

  No production writes (one read-only SELECT batch, in a READ ONLY transaction).
- **2026-12-15** - **Nine issues from Thomas's testing (29 Nov - 15 Dec), each behind its own
  switch.** Root causes, read-only from production (no number printed):
  - "Lucas" was lead L-2026-0001, written by the bot from a 24 Nov direct-hire test on his
    number and read back as the name (since deleted).
  - "Jane" was the helper named in a send-back test on another number, offered back from its
    tickets.
  - "Our team has completed your direct hire processing, Thomas" was a resolved direct-hire
    ticket answering "I need to talk to Shirley" as a status question, with "Thomas" taken
    from our staff's own lines.
  - "Thanks not" came from `_NAME_LEAD_IN` stripping "I'm" and leaving "not Lucas".
  - "Another Helper, or for another helper" was a descriptor filed as a helper's name.
  - The bedrooms question was counted out the turn the list was asked for.
  - Thomas's written feedback (29 Nov, 2 Dec) is in the group chat; the screenshot
    conversations had been cleared.

  Fixes in section 5; wording in prompt.md's last section. Verified offline:
  - 22 replays through the real webhook and graph: all eight switches off = baseline exactly.
    On, only the listed changes differ.
  - 265 smoke states: off = baseline; on, 17 change, each traced to a fix.
  - `selfcheck_golive` 412 -> 453 (`scenario_dec2026`, tests 1-9); every other suite the same.
  - Nine faults injected, nine red. The FIX 8 fault was green first: the check had the pending
    question asked once, not the paired one counted out.
  - Live-model run (real model; fake database and KB; Whapi never called; all hosts but
    OpenRouter refused) found the household paraphrase, now pinned.
  - Found while testing and fixed: `last_question.text` held the pre-rewrite reply, so the
    next turn uncounted the ask.

  No production writes.
- **2026-12-15** - **Clear chat clears everything linked to the number, in one transaction**
  (`RESET_FULL_CLEAR_ENABLED`, default on). It failed on `employer_match_profile_lead_id_fkey`: the chat was
  cleared, the lead and its matching data stayed, so old context leaked into the next test. Mapped read-only from
  production's pg_catalog: 16 FKs into `leads` (all NO ACTION; the old blocker list knew 3), the matching-engine
  chain (`employer_match_profile` -> `employer_match_requirements`, `match_runs` -> `match_results`,
  `match_ai_search`, `match_run_ai_output`), case requirement links, and `wp_chat_video_calls.reminder_message_id`,
  which would have blocked deleting messages. One plan (`scripts/full_clear_plan.json`, 45 steps) run by both
  reset-ui and the script; section 5 has the rules. Also cleared now: `wp_chat_summaries` for the conversation.
  The confirm screen lists table + count; a JSON backup of the touched rows downloads after the clear. The script
  refuses numbers outside `BOT_ALLOWED_NUMBERS` and previews until `--yes`. reset-ui's `RESET_ALLOWED_NUMBERS` now
  fails closed: unset or empty refuses every clear ("Reset is disabled: no allowed numbers configured."); it used to
  allow any number. The failing case, previewed read-only:
  1 lead, 1 match profile, 2 runs with 164 results, 1 case requirement, 1 lead flag, 1 summary; nothing shared,
  nothing blocked. `selfcheck_reset_ui.py` 45 (was 17), PGlite with production's FKs; 8 faults injected, 8 red
  (one first green: the fault changed nothing). `selfcheck_golive` 410. No production write. Section 9.58.

- **2026-11-19** - **A helper's name in the complaint flow, only after safety**
  (`COMPLAINT_ASK_NAME_ENABLED`, default true). The flow never asked her name, so the ticket had
  none. Now one short message, after the safe line or the template (section 5); "So our team knows
  who to look out for, may I know your name? It's fine to skip this if you prefer." and "Thank you,
  <name>. I've added your name to your case." (PENDING THOMAS APPROVAL), translated as the others
  are. Verified offline: 14 complaint replays (P1-P4, not-safe, suicide/995, safe follow-ups, chat =
  no, best time) before and after. Switch off is byte-identical to the baseline; on, the only
  differences are the name question, the thank-you line in place of the old reply to her name, and
  `details.full_name` / `triage.name_step` on the ticket. `selfcheck_golive` 23 new checks; other
  suites unchanged. No production read or write.

- **2026-11-19** - **Fast fix on the 15 Nov work: no denied spouse, switches from env, one
  reply to a run of files.** (1) Thomas's own answer "yes, with childcare and cooking, i don't
  have wife" was asked "Besides your wife and children...": a denied spouse is dropped from the
  household line, and a collector reply naming one is replaced by the field's question
  (`HOUSEHOLD_NEGATION_FIX_ENABLED`). (2) The six switches are settings (section 7). (3)
  Replayed offline (real graph, fake ticket table, stubbed model): five files after the
  documents request gave a reply per file (the handover line, then "Noted, I've added that for
  our agent", in the graph's output; the webhook's 90 s repeat guard drops near-identical ones,
  so how many arrive depends on the wording) and 4 ticket notes. Now the first file is answered
  and the rest within 30 minutes get nothing and add no note. Verified: baseline replay with the
  new switch off identical to 40182da; all six off identical to the pre-15-Nov baseline;
  defaults differ only by the dropped "wife" (4 flows). `selfcheck_golive` 387 (10 new),
  `smoke_nodes` 801, `selfcheck_flows` 962, `selfcheck_reset_ui` 17, `smoke_resilience` 243;
  3 faults injected, 3 red. No production read or write.

- **2026-11-19** - **Thomas's review of 15 Nov: five changes, each behind its own switch** (section 7).
  (1) The reply that thanks the client for their name no longer asks how they want the questions:
  "Thanks <name>. I'm Claire, Ming Hwee's AI assistant. I'll ask a few quick questions so we can
  match you with the right helper. I'll go one at a time, but just tell me if you'd prefer to
  answer them all in one go." then the next question (deterministic, the field's own question),
  same turn and conditions as the old offer; `question_style` is set to "one", so asking for the
  list later still switches. Purpose clause per service; every one but new hire PENDING THOMAS
  APPROVAL. A name from our records opens "Hi <name>, I'm Claire...". Claire now introduces
  herself twice (the first greeting is unchanged).
  (2) After an employer answers the help-type question: "Thanks <name>." + one sentence
  reflecting only what they said + the next question with a reason clause, in the same model
  call (`EMPATHY_ACK_NOTE`). A reply naming a spouse, a divorce, a death, an illness or being
  alone that the client did not say, or "I understand", or a model failure, gets the fixed
  fallback (`empathy_fallback`).
  (3) `special_requirements` replaces `special_duties` in new hire and employer transfer, in the
  same place (PENDING THOMAS APPROVAL wording); "Special requirements" on the ticket and as one
  line in the closing summary; a "no" moves on, a bare "yes" is asked once more (`_unfinished`,
  under the switch). The helper's own duties question is unchanged.
  (4) `update_channel` is dropped from every flow; `email` stays with its gate, which is now
  always undecided, so it is never asked but a volunteered email still reaches the extractor and
  the lead. Readers checked first: `lead.py` (email only), `_DETAIL_LABELS`, the dashboard in
  `portal-ui/` (generic captured_info, no update_channel), `call_context._NOT_FACTS` - none
  requires either field.
  (5) A job seeker's closing turn sends a document request just before her "registration is
  complete" message, via a new state key `lead_replies` (reset per turn; the webhook sends it
  before the reply). Translated through `complaint_triage._in_her_language` when she is not
  writing English. NOT built: the acknowledgement when she sends a file. Inbound media is stored
  (`wp_chat_messages.media_path` / `media_type`) and the dashboard here shows only a
  "[Media: video]" tag; whether an agent can open the file depends on the OS Portal's inbox,
  which is not in this repo. Today such a message is classified `media_received`: a ticket is
  raised (or the attachment is noted on the open one) and the client gets the handover line.
  **Verified offline only:** a scratch replay (outside the repo) of 11 flows, all 265
  `smoke_nodes` states and every node output of `selfcheck_golive`, run twice before the change
  (byte-identical), once with all five switches off (byte-identical to the baseline) and once on;
  every difference traces to the five changes. `selfcheck_golive` 377 (24 new), `smoke_nodes` 801,
  `selfcheck_flows` 962, `selfcheck_reset_ui` 17, `smoke_resilience` 243; 3 faults injected, 3 red.
  No real model run, no production read or write. Found and NOT changed: `household_follow_up`
  reads "i don't have wife" as a wife in the household ("Besides your wife and children...").
  Placed at the old offer's turn, a returning hiring client's intro line falls on the same turn
  as their help-type answer, so they get the intro and not the acknowledgement.

- **2026-11-13** - **Help: answer format.** `app/help/prompt.py` only, Claire untouched: one direct opening sentence with the key fact in bold, `### ` headings for a multi-part answer, `- ` bullets with every amount, timeline and document name in bold, numbered steps only for a process, usually under 180 words, no tables, no closing filler. All earlier rules kept. `selfcheck_help.py` 60/60; 6 golden items replayed read-only on a local server, 6/6 correct, no refusals.

- **2026-11-13** - **Help: staff-facing wording.** `app/help` only, Claire untouched: the not_found, refused, no-confirmed-fee and no-confirmed-timeline replies no longer say "knowledge base" or "records", and the answer prompt tells the model to say "our information" instead. `selfcheck_help.py` 60/60.

- **2026-11-13** - **Help: a read-only staff answer service for the OS Portal, as its own app.
  No existing code file changed.** New: `app/help/` (its own FastAPI entry point,
  `uvicorn app.help.main:app`), `scripts/selfcheck_help.py`, `scripts/help_golden.json`,
  `scripts/help_replay.py`, `docs/DEPLOY_HELP.md`, `docs/nginx_help_location.conf`. Additive
  only: a `chatbot-help` service appended to `docker-compose.yml` (the `chatbot` block is
  byte-for-byte unchanged: the old file is an exact prefix of the new one), seven empty
  `HELP_*` keys in `.env.example`, and one zone line and one location block in
  `docs/nginx_allowlist.conf` above the final 404. `git diff --stat -- app scripts kb-admin
  portal-ui reset-ui render-service` shows no changed existing file. The portal sends the
  conversation (up to 10 turns); Help plans a standalone query, searches with the existing
  `rag` code (both audiences, embed first so a failure is 500 `search_unavailable`), and
  answers from the numbered records only. Below the 0.40 floor it answers `not_found` with
  fixed text and no model call. Guards reused from `app.graph.guards` (ungrounded figures on
  the records only, degenerate with citations removed, internal reasoning, the nationality
  fee guard with staff wording instead of the client line), plus Help's own phone-number
  guard and citation check. If the records it found do not answer, the model ends with
  `[[NOT_COVERED]]`; the marker is removed and the status is `not_found` (flag
  `not_covered`) with the text and sources kept. `selfcheck_help.py` 58/58 and no_network
  clean; 35 faults injected, 35 fail by name. The existing suites passed in Phase 2 and no
  existing code has changed since. **Replay** (local Help, real model, production KB read
  read-only, 45 golden items, 50 requests): **45/45 correct**, 0 invented figures, 0 refused
  writes, p50 4,430 ms and p90 5,312 ms. Flags: `not_covered` on the 3 genuine gaps (staff
  annual leave, a Sri Lanka new hire, the Myanmar passport fee, the last also
  `nationality_fee_guard`); no refusals. `fee-passport-mm` is graded `not_found` by
  decision: the KB holds no Myanmar passport fee and the answer says so. **Follow-up pair
  verified**: "and for Indonesia?" after the Filipino transfer fee cites the Indonesian
  third-party row (transfer/ID/employer, "...an additional $60 for an ex-abroad or
  Christian helper"), not the Filipino one, so no fix was needed. Memory (Windows, not the
  container): peak 108 MB. Not deployed: `HELP_SECRET` unset on the server, nginx block not
  applied. Seen and left: answers may use `**bold**`; a candidate-facing row still says a
  transfer takes 2-4 weeks (section 9.15).

- **2026-11-05** - **The P1 suicide template, the 995 follow-up and one P1 emergency sentence reworded;
  "not a medical service" and "cannot provide police" are gone from every complaint reply.** Behind
  `WARM_P1_WORDING`, PENDING THOMAS APPROVAL, each changed line marked. His 2 Nov text stays in the file only
  behind that switch. `FORBIDDEN` now also blocks a dosage, what to take and what to do to an injury, and the two
  removed phrases; "healthcare professional" and "they can help you" pass. A plain "I'm safe" still gets
  FOLLOW_SAFE. Replayed read-only on the real model. E2E not run.

- **2026-11-04** - **The PM's test: a helper's own question, the best time, a job seeker, warmer lines.**
  See section 5 for the rules. Fixed: "how many rest days do I get" went to the P4 template only if the
  model graded it so, and "can I have my phone" and "what is my salary day" fell into the employer intake;
  "ok" after NOT-SAFE was saved as the best time; "i want a job that's why asking" kept the fee enquiry
  and raised a fee ticket (CB-2026-0170, 4443's real transcript); "my cat is sick today" got the same
  question back. New wording behind `WARM_WORDING`, PENDING THOMAS APPROVAL; the P1, P2, P3, P4 and
  NOT-SAFE bodies are checked by hash against the commit before. The replay found bold in a P4 answer,
  which no guard removes on this path. Replayed read-only on the real model, 11 scenarios rebuilt from the
  brief: the 9 screenshots were not to hand and only 4443's chat is still on production. E2E not run.

- **2026-11-04** - **Docs only: `cb_call_context_001` is applied on production.** On the user's go-word, through
  `apply_sql.py --expect-ref`: the table exists, RLS on with no policies, 0 rows, nothing for `anon` or `authenticated`.
  `CALL_CONTEXT_ENABLED` is still off, so behaviour is unchanged, and the bot's writes through PostgREST have still not run.

- **2026-11-04** - **Docs only: the test rows on production are gone (section 9.56).** On the user's go-word and approval of
  the exact SQL, `CB-2026-0160` and its one `cb_handovers` row were deleted in one guarded transaction, after a full-column
  export of both to `Minghwee_backups/`, outside the repo. Checked first, read-only: no other test row in `cb_tickets`,
  `cb_handovers`, `leads`, `wp_chat_messages`, `cb_round_robin_state` or `call_ticket_assignment_cursor`; `wp_chat_messages`
  and Whapi's history show no message to the client. After: `CB-2026-0170`, the ticket counter (170), conversation 77, the
  round robin and the call cursor unchanged. `CB-2026-0161` to `0169` went out in one LID chat from 13:50 to 14:29 UTC and
  have no rows left, which points to a phone test and a reset, not proved.

- **2026-11-04** - **An offline suite can no longer reach production (`scripts/no_network.py`).** Found while
  fault-testing the call work: one case had run outside its fake database and made a real, failed read, so the suites
  were measured. `smoke_nodes.py` was reading production (15 reads when allowed: `cb_tickets`, `wp_chat_messages`,
  `cb_handovers`), and `selfcheck_golive.py` tried the model 8 times; neither attempted a write in the current code. But
  **`CB-2026-0160` is a test row on production**: at 18:48 IST, three minutes before `7b20d23`, a draft of the
  emergency-override case raised a high-priority assault ticket and a handover on conversation 77, because that fixture
  id exists there. **This corrects the complaint-flow entry below**, which says nothing was written; that check came
  before this row. See section 9.56. The suites now hold no credentials, refuse sockets and psycopg, and fail if anything
  tried. Live tools (`selfcheck_kb_prep` without `--offline`, `e2e_services.py`, `seed_*`, `eval_suggest.py`) still reach
  what `.env` names, by design.

- **2026-11-04** - **What was said on a phone call carries into WhatsApp, behind `CALL_CONTEXT_ENABLED`, off;
  migration written, NOT APPLIED.** See section 5 and section 6 for the rules and the data. A job every 5 minutes, and a
  10-second catch-up before a turn, read `call_details`; `cb_call_context` holds the result. Off, the prompt, the
  state and the webhook's reads are unchanged, and that is asserted. `selfcheck_golive.py` gains the 14 cases plus
  guardrails. Real-model replays on fake transcripts, read-only, and the reads run against production. **Not run for
  real:** writes to `cb_call_context` through PostgREST (no table anywhere); the migration and rollback ran on PGlite.
  What needs a decision is in section 9.55. Reset clears a conversation's call context in both `reset_conversation.py`
  and reset-ui, so the next push redeploys reset-ui. Found on the way: `webhook.py` had a line of dots in place of a
  blank line in the working tree, not committed, removed.

- **2026-11-04** - **After the suicide template, only a plain "I'm safe" gets FOLLOW_SAFE.** Corrects the
  entry below: the template ends on "Is there someone safe near you?", so a bare "no" could mean she is
  alone, and it got "Thank you for letting us know". Now FOLLOW_SAFE needs the whole message to say she is
  ok or safe, or not thinking about it, with or without a leading no ("I'm ok", "no I'm fine", "not
  thinking about it"; a few Tagalog and Bahasa forms, not checked by a native speaker). Anything else gets
  the 995 line with the reference, once, by the guidelines' "if unsure, use the higher level": "no",
  "nobody", "alone", "wala", "yes someone is here", also "ok", "no thanks" and an unrelated message. The
  model no longer has a say on this reply. Assignment untouched. E2E not run.

- **2026-11-04** - **A yes to the suicide template's question gets the 995 line, and every P1 is Escalated.**
  After `P1_SUICIDE`, yes (or words meaning she is thinking of ending her life now) sends "Please call 995
  now ...", with the ticket urgent; a plain no or "I'm ok" sends FOLLOW_SAFE; "not ok" is not a no. The
  template asks two questions and ends on "Is there someone safe near you?", so a yes or no may answer that
  one instead: both are read as the first, which is the safer reading of a yes and not of a no. Every P1
  ticket now has `workflow_status` escalated, at creation or once on reaching P1, so it stands out until
  assignment is decided. **Assignment is untouched.** `selfcheck_golive.py` gains the cases; E2E not run.

- **2026-11-04** - **The single crisis reply becomes Thomas's complaint severity flow, behind
  `COMPLAINT_TRIAGE_ENABLED`.** Helper and unknown-role chats: every message graded P1-P4 beside the
  classifier, a keyword net underneath; P1 sends its template at once, P2 asks up to four questions
  one per message, P3 one, P4 answers from the KB; the wording is his, word for word. Each complaint
  raises its ticket first, on the portal's Complaints tab. **There were no new tables to write to**,
  though the brief expected some: read from production and the portal's source (`D:` checkout, a6ff47d),
  the tab is a split of `cb_tickets` on `service_type`, with the new `complaint_level` column. Fields with
  no column are on `captured_info`, so the flow needs no migration; `cb_complaint_cases_001` is prepared
  and not applied. Old complaint tickets to move: 0 (`cb_tickets` holds one row, a transfer).
  `selfcheck_golive.py` 185 (48 new, the 17 cases plus guardrails, the wait limit and the two webhook
  paths); 34 faults injected. Replayed read-only on the real model, all 17 and four controls, which found
  what the stubs could not: the model re-grading a bare "ya" and "after 9pm" as P1 from the history, and
  "she slaps me" as P1. Fixed in the prompt and in code. The portal's own predicate, read from its source,
  run read-only on production's Postgres for 15 and 16. Keyword net on 5,006 real in-scope messages of 30
  days: 0 hits, so no false alarm and also no real test of a true one; the model on 40 of them: 0 graded.
  Migration on PGlite: 11 of 11, with its rollback. **One slip, no harm:** the first run of the new
  selfcheck case for an employer emergency reached the real `handover_executor`, so it made one real model
  call and some database reads; checked afterwards, nothing was written (no ticket, handover, owner or
  round-robin change), and it is stubbed now. E2E not run (fast fix).

- **2026-11-04** - **Replaced threads can be recorded; off, SQL written and not applied, nothing
  deleted (section 9.50).** `cb_replaced_threads`, the two writes behind `RECORD_REPLACED_THREADS`,
  `scripts/backfill_replaced_threads.py`, and the reset's delete of the record. A dry run of the
  backfill on production, read-only, finds all 6 threads; 3 of them belong to conversations since
  deleted, which changes the plan (see 9.50). The migration, rollback and the backfill's own
  statements on PGlite: 23 of 23. 33 checks in `smoke_resilience.py`, through the real
  `get_or_create`, `back_to_bot` and reset function; 22 faults, 22 red, one of them by crashing the
  check rather than failing it by name. **Not run for real:** the bot's write through PostgREST
  (no table anywhere; its SQL equivalent ran on PGlite), the backfill's `--apply`, and either reset
  against a real table. reset-ui changes, so the next push redeploys it; it copes with the table
  missing, and `tsc` passes.

- **2026-11-04** - **A reply that carries on after a complete answer is read as that answer
  (section 9.54).** `try_parse_json` now takes the first complete object when more follows, from
  the first brace only, and refuses an empty one. The suggest route asks once more if it still
  cannot read the reply; the bot's `complete_json` already did. Each model reply in the replays was
  read by both parsers, so before and after are on the same replies. Suggest, read-only on
  `gpt-6-luna`, 4 failed conversations 5 runs each and 10 others 2 runs each: 3 of 40 failed before,
  0 after, all three on conversation 4622; 30 more runs on the 3 worst: 1 failed before, 0 after.
  A pass whose log was partly lost showed the other shapes, so its statuses are not counted: exact
  repeats, one reworded (word overlap 0.71), one cut-off second object, and one opening with an empty
  `{}`, the only time the retry fired, and it worked. So the objects are not always copies: where
  they differ, the first is taken, and it passes the same validation as any other reply. The rate
  swings from run to run and these conversations were picked for failing, so none of this is the
  production rate. **The bot
  was not hitting this**: 134 `complete_json` calls over all seven services on `gpt-5.6-luna` (67
  extraction, 67 classification) and 20 more extractions on the real histories of the 4 failed
  conversations, 0 failures with either parser. No server log was read, so that is replay evidence,
  not a count from production: `docker compose logs chatbot | grep -c 'JSON-mode response was
  unparseable'`. 29 checks in `smoke_resilience.py`; 15 faults, 14 red. The other changes nothing:
  adding `and parsed` to the plain path, because `_JSON_BLOCK` reads a lone `{}` anyway. E2E 7 of 7.

- **2026-11-04** - **Docs only: the deploy recorded, suggest failures diagnosed, pruning plan
  extended.** `a43aeff` was deployed to production today (stages 1 to 4 of
  `docs/DEPLOY_2026-11-04.md`, by the user): `/health/ready` reads `"status":"ok"` with checkpointer
  `postgres`, and a test WhatsApp message was answered. Measured from outside after it:
  `/kb-render/health` 200, POST `/admin/preview` 404, `/docs` 404, a forged `X-Forwarded-For` shows
  no `warnings`. Sections 9.32 and 9.33 are resolved; 2, 7 and 9.45 updated. Whether the shutdown
  test on a real stop passed was not recorded, so the drain is still unproved. nginx and the
  monitor are not done. Section 9.54 is new. Section 9.50 now plans `cb_replaced_threads`.

- **2026-11-04** - **Forwarded headers are believed only from nginx's route in.** `run.py` had
  `forwarded_allow_ips="*"`, so anyone could set the address the app saw; uvicorn then takes the
  left-most value, which the caller writes. It is now the container's default gateway, read at
  startup, with the value in the startup log. Whatever else reaches that address is on the server
  itself, because the port is bound to 127.0.0.1. Checked every other use of the client's address:
  in `app/` only `health._may_see_warnings` reads it, and nothing reads the scheme. reset-ui and
  kb-admin key their login limits on `x-forwarded-for`, which Vercel sets, so they are not affected.
  That nginx arrives from the gateway is inferred, not measured on the server: the runbook checks
  it. 26 more checks in `smoke_resilience.py`, through uvicorn's real middleware and the real
  health route; 14 faults, 14 red.

- **2026-11-04** - **Docs only: nginx allowlist, deploy runbook, decided plans, summaries
  sampled.** `docs/nginx_allowlist.conf` and `docs/DEPLOY_2026-11-04.md`, neither run yet.
  Sections 9.34, 9.50, 9.51 and 9.53 updated with the decisions. Section 2 no longer says
  render-service is undeployed: `/kb-render/health` answers publicly.

- **2026-11-04** - **`warnings` is out of the public `/health/ready` body.** It names missing
  settings. Now only a request from inside the container, or with `X-Health-Key`
  (`HEALTH_DETAILS_KEY`), sees it. "Localhost" could not be read off the peer alone:
  `run.py` has `forwarded_allow_ips="*"`, so a caller can make the peer read 127.0.0.1 with a
  header, and curl on the server arrives from Docker's gateway, the same as nginx. So any
  forwarding header means not local. The status and the monitor's keyword do not change.
  16 more checks in `smoke_resilience.py`, through the real route; 13 faults, 13 red.

- **2026-11-04** - **`/health/ready` asks Whapi whether the channel is connected.**
  `whapi_token` only proved the token is set, so a disconnected channel read as healthy.
  `GET /health?wakeup=false` (without that it tries to launch the channel), which the live
  channel answers `AUTH`; `whapi_channel` is now a critical check, so a Whapi outage now
  alerts, by decision. One call per 60s however many ask, with a 2.5s limit, because the
  endpoint is public and the healthcheck command gives up at 4s. Measured: about 350 ms, and
  one stall of over 10 s in 15 calls, so "could not tell" keeps the last good answer for one
  refresh and goes false on the second in a row; Whapi saying anything but `AUTH`, or a 4xx,
  goes false at once. Nothing from Whapi's body is used: it holds our number and IP. 28 more
  checks in `smoke_resilience.py`; 17 faults, 17 red, after 2 were green because the checks
  were too weak (a stub that never yielded, and a recovery test that could not tell).

- **2026-11-04** - **Docs only: the alert decided, what nginx exposes, two plans.** Section
  9.51: an external uptime monitor, not a cron, with the nginx rate-limit block. Section 9.34:
  nginx forwards every path, measured from outside. Sections 9.50 and 9.53: plans for
  checkpoint pruning and `client_notes`, both moved ahead of go-live, neither built.

- **2026-11-04** - **The startup scan finds fabricated rows by the number's shape (still
  off).** The name rule skipped a row named after its own number, which missed LID rows that
  had gained a name and skipped real clients with none. Length alone does not work: LIDs run
  from 11 to 15 digits, and Indonesian mobiles reach 14. Measured against Whapi's own chat
  list (read-only): 3,061 of 3,085 LIDs caught, 0 of 2,410 real phones. On the live
  conversations: 155 of 156 LID rows caught where the name caught 150. The name also skipped
  7 real phones and 21 rows Whapi's list does not hold, and those are now answered; the 21
  are all under 14 digits, and whether each is a real client could not be shown. What it
  cannot catch is a LID that could be a real number, 24 of the 3,085. 15 checks in
  `smoke_resilience.py` replace 1; 7 faults, 7 red.

- **2026-11-04** - **The startup scan batches only messages inside its window (still off).**
  It took everything since our last outbound as long as the newest was recent, so a "hello"
  could carry a days-old question back in as this turn's request. Older messages are no
  longer replied to or claimed. They stay in the transcript the model reads
  (`get_history` excludes only the batch), so the reply is not blind to them. 6 checks in
  `smoke_resilience.py` replace the 1 that pinned the old behaviour; 3 faults, 3 red.

- **2026-11-04** - **Only the checkpointer, the database and Whapi make the bot unhealthy.**
  Supersedes the line in the entry below saying any failing check shows as unhealthy: a
  missing transcription key costs voice notes, not the bot. The rest are named under
  `warnings` in `/health/ready`, and `checks` holds only the three. In production a missing
  OpenRouter, embedding or tenant setting (and the Whapi token) refuses to start anyway
  (`main.lifespan`), so the only warning production can really show is the transcription key.
  The body is public, so a check plants secrets in the settings, fails every check and
  asserts no secret and no digit in the bytes sent. Live before this change, the body held
  only booleans, confirmed against `bot.minghwee.com`. 15 more checks in
  `smoke_resilience.py`; 10 faults, 10 red.

- **2026-11-04** - **Docs only: five open items added to section 9.** The overwrite rule
  (9.48), new-thread seeding (9.49), checkpoint pruning (9.50), the alert decision (9.51)
  and the numbers on the transcript window (9.52), from a read-only query.

- **2026-11-04** - **The startup scan is written and switched off.** For what graceful
  shutdown cannot cover: a crash or kill loses the debouncer's buffer, and a message sent
  while the bot is down may reach only the portal's webhook. No behaviour changes until
  `STARTUP_RECOVERY_SCAN` is on and `scripts/sql/recovery_001_claims.sql` (written, NOT
  applied) is in. `wp_chat_messages` was read from the live database first, read-only, and
  that changed the design twice. `is_bot` is true on 790 WhatsApp auto-replies, so an
  auto-reply must be skipped by `sent_by` or it reads as our answer. And `business_number`
  disagrees with our number on 3,454 of 3,829 rows while `to_number` matched on all 6,181
  inbound rows of 30 days, so `to_number` is what keeps a message to the portal's other
  account from being answered from ours. `reply_to_whapi_id` is populated (872 of 6,181),
  so a quoted staff message still reads as one. 37 more checks in `smoke_resilience.py`,
  run over an in-memory table with the real gates; 19 faults, 19 red, after the window
  fault was first green because it only matters for a message with no Whapi id. The
  migration on PGlite: 11 of 11, including two claims at once with exactly one winner, and
  the rollback. **Not proved: the claim through real PostgREST**, because the table is on
  no database; the request's headers are checked, and its SQL equivalent ran on PGlite.
  Rows named after their own number are skipped (178 live), which catches the rows minted
  from a LID (section 9.16) and, the safe way, real clients with no push name.

- **2026-11-04** - **A restart answers the messages it is holding.** `shutdown()` cleared
  the debouncer's buffers, so a message that arrived in the seconds before a deploy was
  stored and read-receipted and then never answered, and nothing retried it. It now runs
  waiting batches at once and waits for running turns, up to 45s, with
  `stop_grace_period: 60s` in compose because Docker's default of 10s is shorter than one
  turn. Skipping the rest of the debounce can split a client's thought, accepted against
  never answering. 12 more checks in `smoke_resilience.py`, one through the real
  `process_batch`; 7 faults, 7 red. **Not proved on a real stop:** Windows cannot deliver
  SIGTERM the way Docker does, so check it on the first deploy: a message sent seconds
  before `docker compose up -d` should still get a reply.

- **2026-11-04** - **The healthcheck reads `/health/ready`, and that reports the
  checkpointer.** The container's check was `curl /health`, which says ok whatever state
  the bot is in, and `/health/ready` answers 200 even when degraded, so `curl -f` could
  not have seen it. `python -m app.healthcheck` parses the body. `/health/ready` gains
  `checkpointer` (postgres, memory or none) and `checks.checkpointer_durable`, and anything
  but postgres is degraded. **Any other failing check now also shows as unhealthy**, such
  as a missing transcription key, so look at the body if `docker compose ps` says so after
  the next deploy. Docker does not restart an unhealthy container. 15 more checks in
  `smoke_resilience.py`, including the real command against a real socket; 8 faults, 8 red.
  The real app started with a dead URL exits non-zero, and with no URL serves degraded.

- **2026-11-04** - **A database failure at startup no longer leaves the bot on memory.**
  The fallback was decided once at startup, so one short failure during a deploy kept the
  bot on in-memory state until the next restart, however soon the database came back: it
  went on replying and lost every collection on restart, with one log line to show for it.
  With `SUPABASE_DB_URL` set it now retries for 60s and then refuses to start, and
  `restart: unless-stopped` keeps trying. `start_period` goes from 20s to 90s in both
  `docker-compose.yml` and the `Dockerfile` so the retry fits inside it. New
  `scripts/smoke_resilience.py`, also run by `smoke_nodes.py`: 13 checks; 11 faults
  injected on a copy, 11 red. The alert on this is NOT wired: where it goes is waiting on
  a decision. **Check before deploying: a server with `ENVIRONMENT` left at development
  and no database URL still gets memory**, which the next change reports as degraded.

- **2026-11-04** - **Docs only: this file caught up with the code.** No behaviour changed.
  `app/suggest/` (`POST /internal/suggest`, reply drafts for the Smart Inbox, merged
  2026-10-28 in `3e4903c`) had no entry anywhere here, so it is now in §2, §7 and §10. It
  is additive: one guarded block in `app/main.py`, off until `SUGGEST_SECRET` is set. §4
  gains the `route_after_rag` branches for finished work, a finished collection and a money
  question on top of another service, plus `action_clarifier`'s follow-up exit;
  `_TURN_RESET` is 17 fields, not 12. §3 now has the gate order `handle_inbound` really
  uses. §2's line counts are removed rather than updated, because they had gone stale by up
  to five times and would again; `wc -l` answers that. §2 also stops saying "call me" is
  asked about (`CALL_REQUEST_DIRECT`), adds `internal_contacts`, and marks `allprompts.md`
  and `PROMPTS.md` as old snapshots.

- **2026-11-02** - **The helper's own home-leave summary had no cost, and the
  reference sat in step 1** (phone test 8:08 PM, Filipino, all answers in one
  message). Replayed read-only on the real model, both reproduced: the fee check
  read the nationality from the state before this turn's answers, so the
  "no fee for this nationality" note fired and $400 was deferred
  (`BRIEFING_FEE_THIS_TURN`, `briefing_fee_known`); and the urgency clean-up of
  the sooner-than-usual line dropped the whole closing line, handover included,
  so the reference anchored on step 1 (`URGENT_SENTENCE_ONLY`: only the urgent
  sentence goes). After: "The home leave fee is $400...", reference after the
  handover line. `selfcheck_golive.py` 2 new, each red with its switch off;
  smoke and flows pass. E2E not run.

- **2026-11-02** - **"i am sick i wanna go home" was asked "May I know your
  helper's name?"** (phone test 3:47 and 3:53 PM, after the deploy of the entry
  below). The second-person fix was working; the detector of a helper asking
  for herself (`_OWN_HOME_LEAVE`) did not know "wanna", so both chats ran the
  employer's flow. Now wanna / wana / gonna / gotta / "i'd like", and "go back
  to my country / village / ...", count (`OWN_LEAVE_COLLOQUIAL`); "my helper
  wanna go home" and "i want her to go home" still do not. Replayed both chats
  read-only on the real model: her questions in "you", her documents, the
  "you or your employer" ticket line. `selfcheck_golive.py` 1 new, red with the
  switch off; smoke and flows pass. E2E not run.

- **2026-11-02** - **Home leave tests (IST 2:54-3:07 PM).** Replayed read-only on
  the real model before the change, all four reproduced: (1) Meera, asking for
  her own leave, got the all-at-once list in the third person ("Which country
  is she from?") - the written questions are the employer's; now every question
  a helper is asked about herself is in "you" (home leave and passport renewal),
  and her closing documents read "your employer's NRIC / your Work Permit / your
  passport". (2) Step 1 "Please book Sneaky's air ticket now": the note told the
  model to; it now says the client books only after our agent confirms, and the
  code rewrites any ticket step to the fixed sentence. (3) "she is not well" in
  the opening message was asked again: not a reason to the check, which also
  read only the current message. (4) "this week" against an Indonesian home
  leave (~2 weeks) is said plainly, with no promise. Replayed after: all four
  right. `selfcheck_golive.py` 4 new, each red with its switch off; smoke and
  flows pass (one flows check and prompt.md entries 39 and 45 follow the new
  note wording). E2E not run.

- **2026-10-30** - **Crisis keyword list widened** (`CRISIS_KEYWORDS`): eight
  groups now force the safety reply with no model call - locked in, no food,
  passport taken, not paid for months, touched/sexual/harassed, threatened,
  hit/beaten/hurt me, suicide (no self-harm flow exists; same safety reply).
  Intake phrasing with the same words ("no food allergies", "she cannot go out
  alone", "should i keep her passport", "not paid the levy") does not match.
  `selfcheck_golive.py` 8 new, all red with the switch off; one `smoke_nodes.py`
  check now accepts a keyword escalation for its Tagalog phrase. E2E not run.

- **2026-10-30** - **Crisis reply (test 7:45 PM IST, "hey i was beaten up by
  my employer please help me").** The ticket was right: CB-2026-0143,
  dispute_assault, priority high, on conversation 3766 (read-only check). The
  reply carried no reference (`SAFETY_REPLY_SHOWS_REFERENCE` was off, waiting
  on the agency) and nothing for someone hurt. Now every dispute_assault reply
  adds "If you are injured, please call an ambulance on 995." and the MOM
  helpline (1800-339-5505, already in the KB) after the 999 sentence, the
  reference after the handover sentence, and drops any introduction.
  Replayed read-only on the real model: beaten, touched/harassed, locked in,
  no food - all dispute_assault, high, the full reply. `selfcheck_golive.py`
  1 new, red with the switch off; one `smoke_nodes.py` check now expects the
  reference. E2E not run.

- **2026-10-30** - **Replacement closing summary (test 6:57-7:01 PM IST: helper
  with the client 2 years, sent home, ASAP, wants a Filipino with 3 years).**
  The model-written summary deferred the fee with no rule, listed only the
  client's documents and four of the new helper's steps. Now built from the
  fees document: "Here is everything for replacing <first name>:", the
  timeline, one "a transfer helper already in Singapore can usually start in
  1-2 weeks" line on ASAP/urgent, the package rule (fees doc, "Fees: when a
  figure is given": $288 only when we placed her under 6 months ago; after 6
  months, not ours, or tenure unknown, the rule and "our agent will confirm the
  fee"), documents "From you" / "About your current helper", and her exit
  (Work Permit cancelled, flight home, bond discharged) before the new
  helper's six steps. Replayed read-only on the real model with the test's
  messages: as built. `selfcheck_golive.py` 4 new; switch off and the ASAP line
  removed, each red. Two `smoke_nodes.py` replacement states now read the
  built reply. E2E not run.

- **2026-10-30** - **Direct-hire intake, from the 983b006 replay.** "skip" to
  the helper's number was asked again (optional, max_asks 2): a skip / don't
  have / not sure to the optional field we last asked is now its answer. The
  helper's nationality named in the client's own words for this request fills
  `helper_nationality`, and a helper-name reply that also asks her nationality
  is replaced with the written name question. Every closing summary numbers
  each group from 1 (a label line ending ":" restarts the count). Replayed
  read-only on the real model (PH overseas, in Singapore, "I found a Filipino
  helper"): no nationality question, "skip" taken, groups numbered from 1.
  `selfcheck_golive.py` 117 (3 new); 4 switches off, each red. E2E not run.

- **2026-10-30** - **Direct-hire closing summary (test 6:41-6:46 PM IST,
  Filipino helper overseas, "available in 2 weeks").** The broken sentence
  "She cannot start in 5 to 6 weeks because ... 5 to 6 weeks after MOM
  approval" was `with_after_mom_approval` replacing the FIRST weeks span (the
  client's date) with her span; it now leaves a sentence that already has her
  span alone and otherwise corrects the last one. The summary itself is now
  built in code from the fees document: heading "Here is everything for hiring
  <first name> directly:", the client's date compared with her route's
  timeline (PH 5-6 / ID 4 / MM 2-4 weeks after MOM approval, in Singapore 1-2;
  no sentence when realistic), documents grouped "From you" / "From the
  helper", and the steps for her nationality and location. Replayed read-only
  on the real model (PH overseas, in Singapore): both summaries as built.
  `selfcheck_golive.py` 114 (16 new); both switches off, each red. Four
  `smoke_nodes.py` direct-hire states now read the built reply. E2E not run.

- **2026-10-30** - **VD transfer, all at once (3766, 12:38-12:54 UTC; the
  first run was deleted by a reset, so it was rebuilt from the screenshots).**
  The lost answers were a SWITCH: "i did not understand what is this for ?"
  carries a "?", so the answer rule did not hold the live transfer, the model's
  new_hiring won, the switch cleared every non-portable answer, and the
  new_hiring list (first-timer, how soon) came back. Now a question about our
  question or a sibling swap keeps the live flow, and a sibling switch keeps
  every shared answer. Also: follow-ups name their subject, the clarification
  re-asks the pending question, "yes" to own-room-or-sharing is own room, and
  stated experience answers hire_source. Replayed read-only on the real model:
  closing summary reached, no question asked twice. `selfcheck_golive.py` 98
  (8 new); 6 switches off, each red. E2E not run (fast fix).

- **2026-10-29** - **Xing Chain (4443, 13:54-14:09 UTC; the report's times
  were IST): style, closing summary, household, workload.** (1) The style
  answer was read only while the offer was open, so a correction after one by
  one was never read; "in one time" / "no time" were not in the pattern. That
  exchange was not stored (the thread was reset at 13:50), so it was replayed
  from the report. (2) CB-2026-0133 closed on the bare ticket line: the
  briefing's key `start_timeline` ended "not provided", which `briefing_due`
  treats as unfilled. (3) The missing-details list re-asked the household in
  full after "handle my parents". (4) The workload note asked them to choose
  "focus her duties or more than one helper" and stopped the list. Replayed
  read-only through the real graph and model: list on "in one time" and on the
  correction, the summary ($1,428, 4-6 weeks, documents, steps) before the
  handover line, "Besides your parents, who else lives with you...", and one
  gentle sentence. `selfcheck_golive.py` 90 checks (14 new); 4 switches off,
  each red. E2E not run (fast fix).

- **2026-10-29** - **Call requests answered one way; friendlier list wording;
  "hey i need a job" never ticketed on turn one.** Read from production (times
  in the report were IST). (1) Employer 4443, 13:18 UTC: "i want to talk to you
  on call, when available please call" kept `service_type=new_hiring`, hit the
  parked topic and got "...regarding hiring a new helper ... CB-2026-0131" (no
  new ticket: 0131 was the closing's). Job seeker 3766, 13:31 UTC: same words,
  `service_type=None`, so no parked topic matched; response_generator handed
  over (`bot_confused`), it folded into CB-2026-0132, and the model's "I will
  check with our team about arranging a call" had no handover sentence for the
  reference. Neither matched the "call" vague-action pattern. Now
  `CALL_REQUEST_DIRECT`: one fixed reply, the newest open ticket or one new one.
  (2) List closing and missing-details opening reworded. (3) Helper Q9 "her rest
  day" came from the employer's options copied to her side; `_matched_options`
  writes them in the second person (the only her/she on any helper field).
  (4) CB-2026-0130 and its thread were deleted by a reset, so it was rebuilt:
  the number still had an open employer lead from the 28 Oct testing, which
  `effective_contact_type` keeps, and the F3 relay rule then kept a fieldless
  `candidate_registration`. Replayed 2 of 2 ticketed before, 3 of 3 intake after.
  Replays read-only through the real graph and model (4443's checkpoint was
  reset at 13:50 UTC mid-session and rebuilt from what had been read).
  `selfcheck_golive.py` 76 checks (14 new); 4 faults, 4 red.

- **2026-10-28** - **A vague request is asked about before it is ticketed; a
  new-hire documents question gets the new-hire list.** Both reproduced from the
  production checkpoints (read-only replay) before any change.
  (A) Conversation 4443, 12:51 PM SGT: "please send the video here" went to
  `blocked_topic_responder` because her registration ticket CB-2026-0125 was
  open (no new ticket: the message was logged on it). The prompt was told
  "hiring a new helper" - the stored `service_type` of a helper's registration -
  and wrote "your placement". Now: one fixed question first (`clarify.py`,
  `action_clarifier`), the answer raises the ticket with the request and the
  answer on it, or lands on the open ticket it names; the label is the true
  topic. Replayed 2 of 2: question, then the summary added to CB-2026-0125 with
  its reference. Fresh number: question, then a new `case_enquiry` ticket.
  (B) Conversation 3766, 6:31 PM SGT: mid transfer intake the classifier kept
  `service=transfer`, and the MWO contract-verification entry (a watcher entry
  filed general/all/all) topped the search at 0.729 over the new-hire rows.
  Now: "hire a [nationality] helper" with no transfer word is `new_hiring`,
  answered not collected; service rows first; the three document rows fetched;
  grouped numbered list. Replayed 4 of 4 on 3766's state and fresh for PH/ID/MM:
  the grouped list, no transfer question, no MWO row. The first fix also made it
  an enquiry overview (12 rows, handover) and the model handed over 3 of 3 on
  "Filipino" with nationality-"all" rows; both fixed.
  (C) Watcher: all 41 published drafts audited; `kb_watch_tags_001` (13 rows) and
  kb-admin + `kb_admin_019` (proposed, shown and editable tags) - neither applied.
  `selfcheck_golive.py` 62 checks (25 new); 11 faults injected, 11 red (one was
  green first: the "talk to a human" check had no vague action in it). kb-admin
  selfcheck ALL PASS (30 new, 8 faults red); smoke, flows, recognition (45/46),
  reset_ui, suggest, kb_prep green.

- **2026-10-23** - **The human pause follows the agreed handover rule, not a
  fixed 24 hours** (corrects a6e9559). It reuses the per-chat pause that
  already existed: `handle_outbound` -> `agent_took_over` sets the chat
  `human_active`, and `maybe_return_to_bot` ends it (a portal resolve at once,
  else after `agent_pause_minutes` 10 with no human message). Now, with
  `HUMAN_IDLE_GATE` on: the pause ends when a ticket on the chat is resolved or
  closed after the last human message (`ticket.latest_closed_at`), or after
  `HUMAN_IDLE_MINUTES` (30) with no human message; a quoted staff message and a
  picked-up ticket use the same 30 minutes. `HUMAN_PAUSE_HOURS` is gone. The
  payload carries `last_human_at`, and `run_turn` drops a question pending from
  before the pause, so the next message is a new conversation. A bot-raised
  ticket still parks only its topic (unchanged). `selfcheck_golive.py` 37 checks
  (human reply -> silent, a second human message restarts the clock, 30 min idle
  -> answers, ticket closed -> answers at once, closed before the last human
  message -> still paused, pending question dropped after a pause); 5 faults
  injected, 5 red.

- **2026-10-23** - **Go-live guard: the bot inside a staff conversation, and a
  helper's rights handed over.** (1) Thomas's chat: staff wrote at 2:49 PM, he
  answered "Afternoon" and "Okay." (quoting it) at 3:20 PM, and the bot asked
  "what type of home are you in". The code path: the thread was `human_active`
  from the staff message, `maybe_return_to_bot` resumed it after the 10-minute
  `agent_pause_minutes`, the two messages arrived as one batch that matched
  neither the acknowledgement nor the greeting pattern, and the collector took
  them as an answer. That exchange is NOT in the production database (no stored
  message, no checkpoint, no bot message row for it; the thread's last stored
  message is 10:29 AM), so the state it read could not be confirmed. Fixed: a
  human pause (corrected the same day, see below), owner/staff numbers never answered
  (`INTERNAL_NUMBERS` + `cb_internal_contacts`, SQL not applied), a quoted
  staff message silent and pausing, a picked-up ticket silent, a pending
  question over `INTAKE_STALE_HOURS` dropped before the turn, and
  acknowledgement/greeting-only messages never answering an intake question.
  (2) CB-2026-0124: "Hello what are the helper rights for me? Please explain"
  got a clarifying question (unknown sender), and "yes" was searched on its own
  (0.000), so the weak-retrieval rule handed it over; the KB entry "What are my
  rights as a domestic helper in Singapore?" was there all along. Now a "yes" to
  our question searches the question before it, confirms she is a helper, and
  sends the rights list; "helper rights for me" does so on the first message.
  Replayed through the real nodes and model: both turns send the list, no
  ticket. `kb_audience_001` (not applied) opens 8 employer-tagged MOM rule rows
  to helpers (rest days, room, food, salary date, insurance, levy, 6ME).
  `scripts/selfcheck_golive.py`: 24 checks; 9 faults injected, 9 red.
  **Follow-up the same day: the 3:25 PM reply was not sent by this bot or on
  this channel.** Read-only: the text is in no `wp_chat_messages` row of any
  conversation (any chat-id shape) since 22 Oct, the bot stored 2 messages all
  day (both CB-2026-0124, 4:02 PM), no checkpoint was written 06:40-07:30 UTC,
  and Whapi's own history for the SG channel (`GET /messages/list`, 635
  messages over 22-23 Oct) holds neither it nor the 2:49 PM staff message -
  Thomas's chat there has 0 messages. So that conversation is on another
  WhatsApp number; the only copies of our code subscribed to anything are the
  server and an unknown cloudflared tunnel (section 9.46). LIDs: both
  directions already resolve `@lid` to the phone before any lookup
  (`_resolve_lid`, since 2026-09-10/14); the 2 LID-keyed rows created since are
  `created_source='webhook'`, which our code never writes (the portal). Added
  the chat kind to the receipt log (`RECEIPT_LOG_CHAT_KIND`); 29 checks, the
  fault red.

- **2026-10-16** - **KB watcher: the salary/fee lock fires only on a CHANGED sentence** (an added, replaced or removed sentence carrying a money figure and salary/fee wording); an unchanged "Her salary is S$650." no longer locks a new rest-day line. Fees-document rows, agency-fee wording and non-government money are unchanged. kb-admin `feeLock.SENTENCE_SCOPED_SALARY_LOCK` + migration `kb_admin_018_fee_lock_sentences.sql` (wraps 015's function, renamed `_015`; PGlite over 001-017: 13 cases agree with kb-admin, rollback clean; WRITTEN, NOT APPLIED - until it is, the database still blocks such drafts).

- **2026-10-16** - **Migration 017 applied to production** (go-word). The first run failed
  with "permission denied for schema public" and rolled back whole (every table identical to
  the export): the file changed four functions' owner without the temporary
  `grant create on schema public to kb_admin_fn_owner` that 015 and 016 carry; PGlite runs as
  superuser, so its test could not see it. Added (granted for those four lines, revoked after),
  re-applied: its check printed PASS. After: 31 editor functions, the seven columns at their
  defaults, every column of every row of the nine tables identical to the export
  (`Minghwee_backups/kb_admin_017_2026-10-16/`).

- **2026-10-16** - **KB watcher: all five client sites.** No bot change; migration 017 is
  WRITTEN, NOT APPLIED; render-service NOT deployed; the schedule stays off.
  Probed first with the watcher's own fetcher (read-only): MOM, the Philippine embassy and ICA
  read by plain fetch; the Indonesian embassy (kemlu.go.id) is a JavaScript app (0 characters
  plain, 2,262 rendered, in Indonesian); the Myanmar embassy's https certificate is
  self-signed for another site and its https address serves a different site, so its pages are
  only on http; the OEC / Balik-Manggagawa / contract pages are on MWO Singapore's knowledge
  portal (`services.mwosingapore.online`, static) - the embassy's MWO page is an empty stub.
  (A) **Render per source** (`RENDER_PER_SOURCE`): an editor marks a page "Render with
  browser"; a plain page with ~0 text fails with a suggestion and the button is offered; a
  renderer that is down or not set up is a visible failure. render-service now uses system
  Chrome (Playwright's Chromium failed locally) and renders only `RENDER_ALLOWED_HOSTS`
  (default kemlu.go.id), checked for the page and where it ends up; healthcheck in its compose.
  (B) **Non-English pages** (`NON_ENGLISH_PAGES`, `lib/watcher/language.ts`, the bot's own
  word lists): quotes kept in the page's language, proposals in English, "Translated from
  Indonesian" on the review page. Live check on kemlu's passport page: 2 proposals, both
  quotes Indonesian and verbatim (passed the page check), both answers English.
  (C) **Unverified connection** (`UNVERIFIED_SOURCES`): approver only, with a reason, per page;
  http:// or https without a certificate check on that host only (robots.txt too), never a
  redirect off it; red "Unverified source" badge on the page, the queue and the proposal.
  (E) **Failed drafts retried** (`RETRY_FAILED_DRAFTS`): the snapshot is marked `draft_failed`,
  the page shows "Drafting failed", the page is due on the next run, diffed against the last
  drafted snapshot; a success clears it.
  **Verified:** dry run of `checkSource` over the 20 pages (real fetcher, local render-service,
  fake database and model): 20 of 20 read. kb-admin selfcheck 461 (27 new); 6 faults injected,
  6 red. Migration 017 on PGlite over the real 001-016: 22 checks, 012 passes with 31; 1 SQL
  fault red; rollback refused once used, clean on an unused copy. `npm run build` passes.
  **Pages to add** (after 017 and render-service): MOM `.../work-permit-for-foreign-domestic-worker/`
  apply-for-work-permit, transfer-to-a-new-employer, transfer-to-new-employer-through-ea,
  renew-a-work-permit, cancel-a-work-permit, eligibility-and-requirements/{security-bond,
  insurance-requirements, employers-orientation-programme-eop, medical-examination,
  six-monthly-medical-examination}, employers-guide/rest-days-and-well-being; the Philippine
  embassy `/consular/passport/`; MWO Singapore articles 158000406332 (OEC), 158000317536
  (contract verification), 158000239914 (returning OFWs / Balik-Manggagawa), 158000413037 (OEC
  appointment); kemlu `.../layanan-imigrasi/layanan-paspor` (render); Myanmar
  `http://www.myanmarembassy.sg/consular.html` (unverified); ICA `entering-singapore` and
  `entering-singapore/visa_requirements`.
  **Schedule** (not switched on): Vercel kb-admin Production `WATCHER_ENABLED=true`,
  `CRON_SECRET` (32+, `openssl rand -hex 32`), `KB_WATCHER_ACTOR_ID` (an active editor's
  user id; a dedicated watcher account needs a reviewed `kb_admin_users_*.sql`),
  `WATCHER_INTERVAL_DAYS=7`; the cron entry is already in `kb-admin/vercel.json` (daily
  01:00 UTC), redeploy.

- **2026-10-16** - **Job-seeker phone test (3766, 4:04-4:12 PM IST).** (1) "all
  question" (singular) was read as one by one: `_STYLE_ALL` wanted a plural.
  Any form of "all question(s)", "ask/send/give (me/them) all" now means all at
  once. (2) "how would you like your rest days ... and what monthly salary are
  you hoping for?" got the rest days only, and the registration closed with
  the salary "not provided": both halves of a pair are counted as asked and
  both are `max_asks=1`. `last_question` now records the pair's partner, and
  the `exhausted` rule spares it once, so it is asked on its own
  (`REASK_PAIR_PARTNER`, every flow). Replayed read-only: 3 of 3 ask the
  salary; switch off, 1 of 1 closes as live. One assertion each, both faults red.

- **2026-10-16** - **Phone-test fast fixes (items 1-9).** Today's test
  conversations had been cleared by a reset, so each was rebuilt from the
  report and replayed through the real nodes and model. (1) An unknown
  number's "my friend's maid is looking for a new employer" ran the candidate
  intake ("May I know her name?", then "Thanks, Siti" to the sender):
  `relays_another_helper` reads any relay of someone else's helper wanting work
  as a partner and hands it over with a ticket (`THIRD_PARTY_RELAY_ANY_SENDER`).
  (2) A one-word first line in a reply to the home-leave list ("pingpong") is
  read as the helper's name when the extractor leaves it empty
  (`LIST_LINE_NAMES`; 3 of 3 replays already extracted it, so this is the
  fallback). (3) "my vd growwstacks" got "didn't catch your name", then "Thanks,
  my.": the lead-in takes the typo forms of myself / my self / my name is, and
  the typed name is taken when the extractor misses it (`NAME_FROM_REPLY`).
  (4) "on go" / "one go" now mean all at once. (9) The email question no longer
  opens "Perfect —" (it is the field's own text, so it reached the numbered
  list); now "What email should I send the updates to?". Replayed on current
  code and already right: (5) no removed questions, (6) "all at once" gives the
  list on transfer (4 phrasings), (7) a Myanmar transfer closes on the transfer
  summary ($1,288, 1 to 2 weeks) with numbered and plain answers, (8) no "how
  soon" or first-timer question on a transfer, (9) the missing list asks only
  what is missing. Five faults injected, five red (the first run's "green" was
  the copy crashing on a missing portal-ui file).
  Added to the batch: (10) "all at ones" was read as one by one; typos of
  "once", "all questions", "ask all" and "send me all" now mean all at once.
  (11) A direct hire opening "I found a Filipino helper in the Philippines" was
  asked "Is she currently in Singapore?"; where the client says she is now
  answers it (`transfer_case_from_words`). (12) The model's "Perfect —" lead-in
  is taken off collector replies and "Perfect" is out of the acknowledgement
  examples. Replayed: the list goes out on "all at ones" and neither the list
  nor the one-by-one flow asks the Singapore question. Three faults, three red.

- **2026-10-16** - **KB watcher: a point an approver's Edit removes is a tick, not a block.** "Can I hire a second helper?": the approver edited out the wrong live "standard levy rate (S$300/month)" (the $450 is on the paying-levy page) and Approve vanished. `factDiff.removalsByOrigin` compares against the watcher's own draft (the first `watch_edited` audit row): a point the model kept and the Edit removed shows under "Points removed" with a notice, and Approve needs "I confirm these points are wrong or outdated" plus the reason (page and action); a model drop still hard-blocks. `EDIT_REMOVAL_CONFIRM = false` restores the block. Self-check 434; fault injected, red.
- **2026-10-16** - **KB watcher: a replacement carries only facts on its sentence's subject; facts placed once per run.** Off-subject sentences in a replacement are split out and placed as additions, dropped when another offered live entry already says them (the levy rates rode along in the start/stop replacement and tripped the fee lock); changes that replace go before add-only ones and own their facts, so the "ends" line no longer also lands on the work-permit-expiry entry (`additive.parseUpdate` `elsewhere`/`spill`, `drafting.parseDrafts`). Dry run: the FDW replacement has no figures. Self-check 433.

- **2026-10-16** - **KB watcher: a contradicting addition replaces the live sentence; one fact, one proposal.** Additions on the subject of a live sentence (its distinctive words; begin/start, end/stop alike) that the page justifies become one replacement of it, folded into the model's own replacement if there is one; undecided -> "Possible conflict with live sentence: ..." and the conflict tick (`additive.mergeConflictingAdditions`, conflict note in `pipeline`). New entries are parsed first and an addition a new entry in the same run states is dropped (`drafting.parseDrafts`). Paying-levy dry run (read-only): the start/stop sentence replaced by the begin + end lines, no separate addition. Self-check 431.

- **2026-10-16** - **KB watcher: the live existing-entry search was returning nothing usable.**
  No bot change, no database change. Production, 3:34 pm SGT: "MOM - FDW levy - Paying levy"
  produced five proposals, all "New entry", four of them duplicating live entries, every one
  with `similar_entries = []`. Cause: `kb_admin_match_live` (014) returns `id, chunk_type, ...,
  similarity, preview` and never `question`/`answer`; `pipeline.liveQa` kept only rows with
  both, so every match was dropped without a word. The model was shown "(none)" as the
  existing entries and the overlap check had nothing to compare. Every dry run and self-check
  stand-in returned question/answer, which is why none caught it. Fix: the matches are joined to
  their live text through the reader (`watchQueries.liveEntryTexts`), and drafting never runs
  without the search. A search error, a match whose text cannot be read, a failed embedding or no
  search account throws `OverlapCheckError`; nothing is proposed and the person sees "Couldn't
  check existing entries ... use Re-draft from latest snapshot". A re-draft runs a probe search
  before `kb_admin_source_redraft`, so a broken search never supersedes the open proposals. The
  self-check fakes now return the function's real shape, plus 12 new checks (the SQL's return
  columns read from 014, each failure mode stopping with no proposal). 428 checks pass; of 9
  faults injected, 8 go red. The ninth (dropping the early no-searcher guard) stays green
  because `liveSearch` refuses it too. Dry run through the REAL `kb_admin_match_live` (production,
  read-only, as the approver's account), paying-levy, 3 runs: 3, 3, 2 proposals; "What is the FDW
  levy?" changed in 3, the monthly-levy entry in 2; the only new entry is the late-payment rule
  (best live match 0.61-0.64), with its similar entries listed. The five open proposals were not
  touched.

- **2026-10-16** - **KB watcher: changes to live entries are additive.** No bot change, no database
  change; the schedule stays off. In the dry runs the model rewrote whole entries and every change
  dropped live facts, so every one was blocked at Approve. Now, for an existing entry, both prompts
  (`lib/watcher/changeRules.ts`) ask only for `add` (each new fact, its page passage, the live
  sentence it follows) and `replace` (a live sentence, its correction, the page words that
  contradict it); a whole new answer is refused. `lib/watcher/additive.ts` builds the proposal:
  the live answer character for character, accepted replacements swapped in place, additions
  inserted where they belong, the live question unchanged, additions taken in order up to 1,200
  characters; the stored source passage is the page span covering every passage used (the
  database's verbatim check still holds). A replacement needs a contradiction
  (`factDiff.replacementJustification`: a figure, a bare number such as 15th/17th, or a rule the page
  states differently - page supports the new sentence, does not say the old one, same subject, old
  figures kept); "already says" for an addition is strict (80%), after the first runs dropped the
  Work Permit revocation rule as said. The review page shows added (green), replaced (old -> new
  with the page line) and unchanged (grey); the "Points removed" safety net uses the same test.
  The passage matcher moved to `lib/watcher/passage.ts`.
  **Dry runs** (paying-levy, 6 runs, real model and live search read-only, writes faked): 3, 3, 3,
  3, 1, 1 proposals; 11 changes, **0 blocked**; "What is the FDW levy?" changed in all 6 (the
  start/stop sentence replaced by the page's "ends when the Work Permit is cancelled or expires", the
  5th-day start rule and the 17th-of-the-month deadline added, every other sentence unchanged), the
  monthly-levy entry in 3 (the deadline added). Self-check 416 (20 more); 27 faults injected, 27 red
  (2 green first, both tests too weak: a model-written question and a sentence the page also says
  - tightened); build passes.

- **2026-10-16** - **KB watcher: migration 016 on production; quote matching, no lost facts, no
  rewording-only changes.** No bot change; the schedule stays off.
  (0) **016 applied to PRODUCTION** on the user's go-word: read-only pre-check (24 editor
  functions, no 016 objects), full-column export of the nine tables it touches or reads, then
  `apply_sql.py --expect-ref qizcnyuzgylzoyfvymfo`: its check printed PASS. After: 27 editor
  functions, the six columns at their defaults, and every column of every row of all nine tables
  identical to the export (`Minghwee_backups/kb_admin_016_2026-10-16/`).
  (1) **Quote matching** (`drafting.locatePassage`): MOM writes "Normal (1 st helper)", "the 17 th
  of" and "apply for GIRO ." (inline links); the model copies "1st", "17th", "GIRO.", and the
  old whitespace-only rule dropped a correct passage in 2 of 6 dry runs. Spacing of every kind is
  now ignored where it separates no two words or numbers; words and figures must still match
  exactly, and the page's own span is stored (the database's check finds it verbatim).
  (2) **No lost facts** (`lib/watcher/factDiff.ts`): each live sentence a change no longer carries
  is listed in red under "Points removed"; one the source passage does not contradict blocks
  Approve with "This update drops existing information" (review page and `approveWatchDraft`;
  Edit still works). Both prompts now say to keep every fact.
  (3) **No rewording-only changes**: a change that adds no new figure and no new sentence with an
  actionable fact (or 3+ new content words) is dropped before it is proposed.
  **Dry runs** (paying-levy, 6 runs, real model and live search read-only, writes faked): 4-6
  proposals each, **0 passages dropped** (the old whitespace-only rule would have dropped 2 of them, both
  found now); every run proposes changes to "What is the FDW levy?" (drops 7 live points ->
  blocked) and the monthly-levy entry (drops "The Ministry of Manpower charges employers a monthly
  levy." -> blocked); run 5 also the concession entry (drops one sentence -> blocked); no change
  was rewording-only. Self-check 396 (19 new); 15 new faults red (2 were green first: the checks
  did not see whether the panel was rendered or the refusal returned - tightened); the earlier 18
  red; build passes.

- **2026-10-16** - **KB watcher drafting: overlap check, no low-value proposals, index pages
  suggest their sub-pages, approver re-draft.** No bot change; the schedule stays off; nothing
  written to any database. Production showed MOM's levy INDEX page drafting four "new entry"
  proposals that only pointed elsewhere, none checked against the KB (all rejected).
  (1) **Low-value drafts dropped** (`lib/watcher/quality.ts`, in `parseDrafts` and the prompt):
  a question asking where to find information, or an answer that - pointer sentences aside -
  states no amount, rule, deadline, eligibility condition or step.
  (2) **Index pages** (`lib/watcher/indexPage.ts`): mostly links to pages below it, labelled by
  lines of its main text (a card link by its heading) - no model call, nothing drafted; the
  sub-pages are recorded on the source and shown as "Suggested pages to watch" with one-click
  "Watch this page" (parent's category, only a suggested address accepted).
  (3) **Overlap** (`lib/watcher/overlap.ts`, `draftFromSnapshot`): each draft's text is searched
  with `kb_admin_match_live`; a NEW draft at 0.72+ becomes a change to that entry (one more
  model call writes its full text; nothing if it already says it); entries at 0.60+ are stored
  on the proposal with the differing figures; a conflict = two figures of the same kind, period
  (day/month/year) and subject (the words around each figure in its clause) that disagree, or a
  near-duplicate kept new. The review page shows "Similar existing entries" and the conflict
  banner; Approve needs the tick (action + `kb_admin_watch_approve` KB009).
  (4) **Re-draft from latest snapshot** (approver, reason, audit `source_redrafted`).
  (5) The drafting call now switches thinking off as the bot does (`reasoning: {enabled:false}`,
  6,000 tokens) and refuses a cut-off answer: the first dry run on paying-levy came back as
  invalid JSON and drafted nothing.
  **Migration `kb_admin_016_watcher_overlap.sql`** (+ rollback): written and NOT applied; kb-admin
  detects it (`watcherSchema16`) and until then behaves exactly as with 015. Approve is 015's
  body plus the KB009 check (asserted character for character). PGlite (real Postgres, real
  001-009 + 015 + 016): 32 checks, 4 SQL faults red, rollback clean, re-runnable. 012's editor
  check follows it (27).
  **Measured:** thresholds read off the live KB (read-only). Dry runs on the saved MOM pages
  (real model, the bot's embeddings, the production search inside READ ONLY, writes faked): the
  levy index -> 0 model calls, 0 proposals, 3 suggested sub-pages (paying-levy, levy-concession,
  apply-for-levy-waiver); paying-levy -> 4-6 proposals over 6 runs (changes to the levy-rate,
  concession and "What is the FDW levy?" entries; new entries for the 17th-of-the-month due date,
  late-payment penalties and GIRO deduction), no false conflicts after the clause-level subject
  rule; a quoted table passage is still occasionally dropped as not on the page (model variance).
  kb-admin self-check 377 (47 new); 18 faults injected, 18 red; the earlier 16, 16 red; build passes.

- **2026-10-15** - **The Ming Hwee logo in the three Vercel apps (UI only).** From
  `assets/minghwee-logo.png`: favicon.ico (16+32), favicon-32x32, apple-touch-icon (180)
  and icon-192/512, transparent, in each app's own `public/` (`favicon.ico` at the root,
  the rest in `public/brand/`) and wired into its head/metadata. The logo sits beside
  "Ming Hwee" in kb-admin's sidebar (30 px) and on its login page (64 px, in place of the
  book icon), above reset-ui's header (64 px; that page is also its password screen), and
  in portal-ui's demo wrapper (30 px; the `ticket-system/` module that ships to the main
  portal is untouched). kb-admin's middleware lets `/brand/` through without a session,
  so the login page can show it. No bot, database or env change.

- **2026-10-15** - **KB watcher: "the page has no readable main text" on the MOM levy
  page.** No bot change; the watcher is still off; no database change.
  **Diagnosis (read-only, the watcher's exact headers):** MOM answered HTTP 200,
  `text/html`, 50,981 bytes, no redirect, real content - cause (d), our extractor.
  mom.gov.sg is ASP.NET WebForms: the whole page sits inside one `<form id="mainform">`
  and the extractor dropped every `<form>`. The Philippine embassy (`/consular/passport/`,
  200, 570 KB) read fine. The Indonesian embassy (`kemlu.go.id/singapore`, 200, 1,916
  bytes) is cause (a): a Vite app shell (`<div id="app">`) that builds its text in the
  browser. Neither page is bot-protected or redirected.
  **Fix:** (1) a form that wraps the page's main content is unwrapped, any other form still
  dropped; a listing page with several `<article>`s is read whole (the PH homepage gave one
  teaser); "Loading..." lines are not content. Real MOM fixtures (the levy index and the
  paying-levy page with its $300/$450/$60 table) and the kemlu shell are in
  `scripts/fixtures/watcher/`. (2) `emptyPage.ts` says why a page has no text: a
  bot-protection page is "Blocked by site" (never retried, rendered or worked around, with
  a suggestion), a maintenance redirect "under maintenance", a JavaScript shell "needs the
  page renderer". (3) `render-service/`: headless Chromium in its own container on the
  bot's server, behind a secret, the watcher's user-agent, one page at a time, a 10 s
  per-host gap, public addresses only for the page and every sub-request; kb-admin calls it
  only after the plain fetch had no text, through `PoliteFetcher.renderPage` (address,
  robots.txt, per-host gap). It waits for the page's text to settle, because "network idle"
  never comes on a page with a live map. Off until deployed and `KB_RENDER_*` are set.
  **Verified:** end to end through kb-admin's real fetcher + pipeline with the service run
  locally: MOM 438 chars (plain), PH passport 2,098 (plain), kemlu protection page 561
  (rendered), kemlu home 1,455 (rendered); without the renderer kemlu is reported as
  needing it. Service refusals checked live (localhost via DNS, 127.0.0.1, http, a
  metadata-resolving name, credentials in the URL, a wrong key -> 404). Self-check 330 (32
  new); 16 new faults injected, 16 red (two were green first, both the tests: articles too
  short to reach the region, and an input-stripping line that did nothing - removed); the
  earlier 19, 19 red. `next build` passes.

- **2026-10-15** - **KB watcher: government figures approvable with a tick, and
  migration 015 applied to production.** No bot behaviour changes; the watcher is
  still off (`KB_SOURCES_ENABLED` unset).
  (1) **The fee lock was too strict** (user decision): a levy or security bond from a
  MOM page could never be approved. Agency fees stay fully locked exactly as before -
  the fees document's 23 rows and 7 corrections, any agency-fee wording, and now
  explicitly a money figure beside a helper's salary (the `cb_kb_rules` floors). A
  money figure from a page in the "government rule" category is approvable: the draft
  carries `figure_check`, the review page shows "This changes a figure: check it against
  the source before approving", and Approve needs a tick that the action and
  `kb_admin_watch_approve(..., p_confirm_figure)` both enforce (KB008). "MOM processing
  fee" / "work permit fee" are government fees, not agency fees. From any other
  category a money figure stays locked. The tick is recorded (`figure_confirmed`) and
  audited with the page category.
  (2) **Migration 015 on production** (`qizcnyuzgylzoyfvymfo`, user's go-word):
  read-only pre-check first (editor 16 functions, no 015 objects, audit CHECK the 009
  list), full-column export of the six tables 015 touches or reads, then
  `apply_sql.py --expect-ref`: its checks printed PASS. After: editor 24 functions, the
  three tables empty, and every column of every row of `cb_knowledge_base_updated`
  (412), `cb_kb_audit` (54), `cb_kb_entry_versions`, `cb_kb_rules`, `cb_kb_admin_users`
  and `cb_kb_canary` identical to the export
  (`Minghwee_backups/kb_admin_015_2026-10-15/`). `apply_sql.py` now prints a file's
  NOTICE lines. `kb_admin_012`'s editor check expects 24 once 015 is there (block run
  read-only on production: PASS, 24).
  **Verified:** kb-admin self-check 298 (9 new); 19 faults injected, 19 red (8 new).
  PGlite with the real migrations: 51 checks; 7 SQL faults, 7 red (3 new). `next build`;
  bot suites unchanged (smoke 557, flows, recognition 45/46, kb_prep, reset_ui).

- **2026-10-15** - **The knowledge-base watcher, stages 1-3 ("watch, review,
  publish"; Thomas's Phase 3 item 5). Built, switched off, migration NOT applied;
  no bot reply behaviour changes** (the bot's code is untouched).
  (1) **Watched pages** in kb-admin (`/sources`, `KB_SOURCES_ENABLED`): add, label,
  remove a public page with a category; **Fetch now** fetches it politely, extracts
  the main text (nav, header, footer, breadcrumbs, cookie banners, scripts dropped),
  stores a snapshot, and drafts proposals with OpenRouter and the bot's model. Each
  proposal carries the source URL and the exact passage it came from.
  (2) **The schedule** (`WATCHER_ENABLED`, default off; `vercel.json` daily, each page
  every `WATCHER_INTERVAL_DAYS`, default 7): re-fetch, compare the normalised hash
  with the last good snapshot, diff the paragraphs, and draft only on a real change.
  Polite: user-agent, robots.txt and Crawl-delay, timeouts, retries with backoff, a
  per-host gap. A failed fetch is a snapshot row shown on the page, never silent.
  (3) **The review queue** (`/watch`): source, old vs new page text, old vs proposed
  entry; Approve (approvers) / Edit / Reject. Approve goes through
  `kb_admin_save_draft` / `kb_admin_create_entry` and then the existing
  `kb_admin_publish` with a canary-checked embedding; provenance (URL, fetched_at,
  approved_by, approved_at, entry, version) stays on the proposal. **The fee lock**:
  money figures, agency-fee wording and the fees document's 23 rows / 7 corrections
  are blocked ("needs agency confirmation", KB007), in the database and in the UI.
  Every action is audit-logged in `cb_kb_audit` (nine new actions).
  **Data:** `scripts/sql/kb_admin_015_watcher.sql` (three new cb_* tables, RLS on,
  nothing for the portal roles, eight SECURITY DEFINER functions) and
  `rollback/rollback_kb_admin_015_watcher.sql` (refuses while watcher data exists).
  **Verified:** on PGlite (real Postgres in WASM) the real migrations 001-006, 008,
  009 and 015 over a stub KB table, 43 checks (every function, the fee lock, approve
  -> save_draft -> publish -> live, stale refusal, audit rows, access) and the clean
  rollback / re-apply; 4 SQL faults injected, 4 red. kb-admin self-check 289 (74 new,
  saved HTML fixtures, no network); 12 faults injected, 12 red. Two real defects the
  fixtures caught while building: a line wrap inside `<p>` split a paragraph, and a
  "Reviewed on <date>" stamp survived as a change. `next build` passes;
  `selfcheck_kb_prep --offline` gains the fee-lock drift check; the bot's suites
  unchanged (smoke 557, flows, recognition 45/46, reset_ui).

- **2026-10-15** - **Thomas's wording decisions on the low-value yes/no
  questions.** Each behind its own switch in `ticket.py` (section 7). A helper's
  own transfer no longer asks "Is this the best number to reach you on?"; the
  WhatsApp number she writes from is used (`CONTACT_NUMBER_FROM_WHATSAPP`).
  Extra duties asks WHICH on both sides ("Which of these would she need to do
  / are you willing to do: window cleaning, car washing, gardening, grocery
  shopping, hand-washing laundry, or none?") and a bare "no" counts as none
  (`WHICH_DUTIES_WORDING`, `_OFFERS_NONE`). Salary asks for a figure ("What
  monthly salary are you budgeting for her?" / "...hoping for?"), with the
  nationality-floored bands as examples (`SALARY_AS_A_FIGURE`). Nationality
  is a choice of the three or no preference (`NATIONALITY_AS_A_CHOICE`). The
  candidate pets question is unchanged. The all-at-once list follows the same
  wording. prompt.md entry 70. smoke 557, flows 948; each switch off turns its
  own check red (4 of 4).

- **2026-10-15** - **Four questions removed on Thomas's instruction; do not
  reintroduce unless he asks.** "A generic yes tells us nothing useful for
  matching." Languages (`languages`, `languages_spoken`), religion
  (`helper_religion`, `religion`), cooking (`cooking`, `cooking_ability`) and
  house rules (`additional_notes`) are dropped from every flow by four switches
  in `ticket.py` (`ASK_LANGUAGES`, `ASK_RELIGION`, `ASK_COOKING`,
  `ASK_HOUSE_RULES`), applied after all the lists are built, so the transfer
  take-on copies, the candidate side and the all-at-once list follow. The
  cooking + special_duties pair is unwired, and special_duties is asked alone
  ("Beyond the usual housework..."). The replacement question no longer names
  languages; her duties question no longer lists cooking. Stop asking only: no
  column dropped, collected values stay, and an unasked field puts no line on a
  ticket. new_hiring 26 -> 22 fields, transfer_employer 26 -> 22,
  candidate_new_hiring 15 -> 13. The extraction prompt's multi-answer example no
  longer names languages or cooking; prompt.md entry 70. Self-checks: the
  removed fields' own wording is still checked against
  `ticket.FIELDS_BEFORE_REMOVAL`; new checks assert the four are asked by no flow
  and not in the all-at-once list, and each switch turned on turns them red
  (4 of 4). The e2e grades "asks none of the questions Thomas removed".
  Consequence noted: a volunteered house rule is acknowledged but no longer
  filed in a field.
  **Found while measuring, and fixed (`guards.LIST_ANSWER_IS_AN_ANSWER`):** in
  all-at-once mode a transfer client's answers to the numbered list were not
  read as answers (the list's first line, the only one marked "You:", has no
  "?"), so the turn moved to new_hiring, asked new-hire questions and closed
  with the new-hire briefing ($1,428, 4-6 weeks) - the same with the removals
  undone, so it dates from Step 6c. Also fixed in the e2e harness: it numbered
  its all-at-once answers per field, so a paired line shifted every later
  answer by one.
  **Turns** (real model, read-only, scripted client; "before" = this code with
  the four switches on): one at a time - new_hiring 20 -> 17, transfer_employer
  18 -> 15, replacement 9 -> 9 (one question reworded, none removed); all at
  once - 4 -> 4, 4 -> 4 (6 before the list-answer fix), 4 -> 4, the list itself
  shorter (new hire 17 -> 14 lines, transfer 15 -> 12, replacement 6 -> 6).
  E2E 7 of 7.

- **2026-10-15** - **The agency's approved fees and process document, applied.**
  `docs/Minghwee bot fees and process final structure.docx` (kept out of git,
  `docs/*.docx` ignored) is the source of truth, with the client's decisions
  A-G on its own conflicts. Comparison and backups:
  `Minghwee_backups/fees_doc_2026-10-15/` (comparison.md, before/after exports,
  rollback_fees_doc.py).
  **KB (production, re-embedded):** 23 rows - 21 corrected, 2 added (ID and MM
  salary). Replacement & documentation fee $288 everywhere (A; PH new hire was
  $238, MM $328). Direct hire 1-2 weeks in Singapore (B) and, from overseas,
  PH ~5-6 / ID ~4 / MM ~2-4 weeks after MOM approval (E). The +$60 lines in
  the document's words (D; the MM transfer said $80; the MM new hire gains the
  $55 bond waiver). Salary ID S$550 / S$600 on, MM S$500 / S$550 on (C).
  "Falls under her package (2 replacements within 6 months)", never
  "guarantee period" or "no additional agency service fee" (G, phone test 3).
  The transfer-by-nationality row was reworded so the fee guard reads $1,288
  as Myanmar's: "...$1,588 for an Indonesian one and $1,288 for a helper from
  Myanmar" gave it to Indonesia and cut a Myanmar client's own fee (3 of 3).
  **cb_kb_rules:** salary floors ID 550, MM 500 (`kb_rules_003`; DEFAULTS and
  the 002 seed match; DRIFT check green). The budget question offers no band
  below the basic (phone test 4: MM "below $500").
  **Code:** `guards.guard_unheld_timeline` - no lead time on a Myanmar home
  leave (phone test 2); `guards.with_after_mom_approval` - an overseas direct
  hire says "after MOM approval", and with her nationality known the span is
  the document's (the replay gave MM "2 weeks"); the collector states a fixed
  fee plainly from a briefing's OWN records (phone test 1: "approximately
  $400 ... our agent will confirm"); REPLACEMENT_COST_BLOCK and the package
  note follow G; welcome back at 6 hours OR MORE (F, `STRICTLY_AFTER_BREAK =
  False`).
  **Verified:** replay (real model, read-only, 33 cases: every service x
  PH/ID/MM, helper-for-herself, job seeker, own passport, "Singapore") 31 of
  33 then the direct-hire spans 15 of 15 after the span fix; the one left is a
  judgement (a direct "replacement fee for a Filipino new hire?" is answered
  with the rule and no figure, per G). Loader idempotent (two runs, 0 edits).
  E2E 7 of 7. smoke 555, flows, recognition 45/46 (0 code), kb_prep (offline
  and live DRIFT), reset_ui, kb-admin green.

- **2026-10-15** - **One question mark per collector message (section 9.44).**
  The approved cooking + extra-duties pair went out as two questions ("...what
  type? Also, would she need to...?") and the household question as "...apart
  from your two children? Who are the other household members?".
  (1) `info_collector.one_question_mark`, after `with_the_question_asked`:
  two questions at the end are merged into one sentence ("A, and b?"); if they
  will not merge, the text before the first question is kept and only the
  first field's written question is asked. Overviews and numbered lists are
  left alone. `PAIRED_QUESTION_NOTE` now asks for exactly one question mark.
  (2) The Step 6 rule-8 wording ("one topic per message ... names two
  closely related details") let a single field's multi-part question be split
  into two. Rule 8 and the style line now say one question, one question mark,
  and that only an instruction to ask a second detail together may combine two.
  prompt.md updated. `ONE_QUESTION_MARK = False` restores the reply as written.
  **Verified:** `smoke_nodes.py` 544 (10 new checks), flows, recognition 45/46
  (0 code), reset_ui and kb_prep green; E2E "one question per message": new hiring
  and transfer 4 of 4 runs each (3 dedicated + the full run), all 7 services
  7 of 7 in the full run (was 5 of 7). One unrelated grade missed once: new
  hiring's opening said "recommend someone suitable", which the
  _COLLECTION_PURPOSE word list does not contain (the opening is not touched
  here).

- **2026-10-15** - **Batch G G1-G7: crashes, and recognising a returning client
  or helper.** Each behind its own switch (section 7).
  (G1) The 12 "crashes" were 8 crashes and 4 ordinary handovers; the 8 failed at
  the checkpoint on an idle thread, before the 2026-10-08 pool fix (section
  9.43). A checkpoint call that loses its connection is retried once; a crash is
  now `bot_error`.
  (G2) The welcome back and a known-helper or candidate-name confirmation come
  first; the question-style offer waits a turn and needs 4+ questions left.
  (G3) Welcome back only after MORE than 6 hours.
  (G4) A reply never reads out an internal case number; the CB reference stays.
  (G5) A helper on our candidates file is asked "Am I speaking with <name>?"
  once, which updates the 2026-09-10 decision to always ask her name (agency's
  instruction); a yes files it, a no asks her name. (G6) After a yes her country
  on file is filed, not asked. (G7) She is welcomed back like an employer.
  A placement with no candidate name is left as it is (missing data, section 9).
  **Verified:** `selfcheck_recognition.py` 45 of 46, 0 code, 1 missing data
  (was 31 of 39); each switch off turns at least one check red (6 of 6).
  `smoke_nodes.py` 534 (was 524, 10 Batch G checks); flows, reset_ui, kb_prep
  and kb-admin unchanged and green. E2E: 5 of 7 OK; new hiring and transfer fail "one question per message", which fails the same on the pre-G commit (section 9.44).

- **2026-10-15** - **Step 8: existing-customer recognition harness, no behaviour
  change.** `scripts/selfcheck_recognition.py` runs four contacts (employer with an
  active case and a named helper; employer with one past placement naming no
  candidate; a candidate; a new number) through the real `contact.identify`, the
  webhook's own `_process_locked` (stopped at `run_turn`), the real collector,
  retriever, response generator and `run_turn` post-guards, on an in-memory fake DB
  of production-shaped rows, with the model stubbed and its prompt captured.
  Non-loopback sockets are refused and counted. 39 checks: 31 pass, 7 code, 1
  missing data (section 9.42). Four faults injected (record name dropped, always
  welcome back, no helper confirmation, push name in the prompt), four runs with
  more failures. No data seeded.

- **2026-10-15** - **Step 7: escalation audit, read-only, no code change.** 30 days of
  production inside `app/readonly.py` (0 refused writes). Report outside the repo:
  `Minghwee_backups/step7_escalation_audit_2026-10-15.md`. 202 handovers (145
  agent_takeover, 12 bot_confused on 9 days, 3 media, 3 ticket_raised); 8 tickets left
  after resets; 5 holding lines in 87 bot messages. The bot's own misses are too few to
  rank, so 1,161 real inbound questions were run through its KB search: 742 under the
  floor, mostly case-specific or staff chat. KB-fixable gaps, in order: timeline and
  next steps after confirming, fee breakdown, medical results, refund/cancellation/
  exchange terms, financial proof and payment methods. Caveat: the test/other split
  used the local `.env` allowlist (11 numbers), not the server's.

- **2026-10-14** - **Batch G F3 and Step 6 parts 4, 6c and 6b.** Each behind
  its own switch (section 7), each its own commit.
  (F3) The agency's decision on section 9.41: anyone who is not the helper
  herself is a third party. An employer on file relaying "my friend's maid is
  looking for a new employer" is handed over, never asked "your name" as the
  helper (`THIRD_PARTY_EMPLOYER_RELAY`); prompt.md entry 53 rewritten. Replayed
  3 of 3 handed over; a helper herself is still collected.
  (Part 4) Only the approved pairs are wired (`APPROVED_PAIRS`), per service so
  a shared Field never pairs elsewhere. Direct hire replayed 8/7/9 turns.
  (6c) One question at a time or all at once, offered once in the reply that
  thanks the client for their name. All at once: new hire in 4 turns and 23
  fields (3 of 3). Fixed English wording, so not offered in other languages;
  the numbered list carries no "why we ask" reasons (the e2e grades for those
  and for one question per message fail in that mode, by design).
  (6b) Extraction starts beside the classifier when the client answers our
  question: classifier + extraction p50 3.46 s -> 2.01 s (6 runs each).
  **e2e** (the client picks one at a time, so every service has the offer
  turn): new hire 21 -> 20, direct hire 9 -> 8, replacement 8 -> 9, transfer
  19 -> 18, renewal 5 -> 6, home leave 6 -> 7, passport 6 -> 7. 7 of 7 pass,
  0 refused writes, no row count changed. `smoke_nodes.py` 524 (was 507),
  `selfcheck_flows.py` 928 (was 924); 4 faults injected, 4 red.

- **2026-10-14** - **Step 6 parts 1-3: the combined-question mechanism, no
  pair wired.** `Field.ask_with` names the field asked in the same message
  (`group` already exists and names a topic for the transition line, so it is
  a new key). `ticket.paired_field` returns it only when it is the next
  outstanding field and both gates are decided, never a chain of three; the
  collector adds `PAIRED_QUESTION_NOTE`, counts both fields asked, offers both
  fields' options as grounding, falls back to both written questions, and
  words entry 26's closed note for two details. Rule 8 and the style guide now
  say one topic per message (two closely related details in one natural
  sentence when the instruction names them). With no `ask_with` set, every
  message still asks one field (asserted). Part 3, checked with one pair
  patched in through the real collector: both counted (max_asks is still per
  field), the instruction names the second, entry 26 adjusts, an undecided
  gate or the switch off gives one field. Multi-answer extraction is
  unaffected (every applicable field still goes to the extractor), and the
  half-answer case (section 9.21) is unchanged. `smoke_nodes.py` 507,
  `selfcheck_flows.py` 924; 2 faults, 2 red.

- **2026-10-14** - **Step 5 Batch F: items 1, 2, 4, 5, 6; item 3 stopped.**
  Each behind its own switch (section 7), each its own commit.
  (1) "immediately" is filed and echoed as said: the extraction prompt no
  longer buckets it as "as soon as possible - within 2 weeks", and the
  collector rewrites an added timeframe on a when-field. Live 6 of 6.
  (2) A repeated "Thanks," no longer leaves a bare name ("Vaidik.") opening
  the reply. (3) STOPPED, section 9.41: an employer relaying someone else's
  helper is collected, not handed over; nothing changed. (4) The safety reply
  addresses nobody by name; live 9 of 9 (Burmese, Bahasa, English) on a thread
  with a record name. (5) Bahasa Indonesia is answered in Indonesian: the
  replay of (4) gave Malay 3 of 3 before ("polis", "sesiapa", "ejen") and
  Indonesian 3 of 3 after. (6) The ticket reference is inline code
  (`` `CB-2026-0100` ``), which WhatsApp does not linkify; 19 existing
  reference checks moved to that form. Not replayable read-only (no ticket is
  issued), so the rendering is a phone test.
  Section 9.40 resolved: the salary bands are kept, nationality-based by design.
  **Verified:** `smoke_nodes.py` 501 (was 494), `selfcheck_flows.py` 921 (was
  914); 5 faults injected, 5 red.

- **2026-10-14** - **Step 5 Batch E: fixes from the 14 Oct phone test, items
  1-11.** Each behind its own switch (section 7), each its own commit.
  (1) Employer home leave asks the reason again: the opener was filed as
  leave_reason. (2) "Why this much?" never repeats the price, on every path:
  the B2 fix ran on the parked path only and read just the first line of a
  multi-line message. (3) An urgent home leave still asks the dates
  ("urgently" was filed as "as soon as possible - within 2 weeks") and is
  flagged as urgent once. (4) A side question no longer closes the
  collection: update_channel (max_asks=1) was filed "not provided" and the
  briefing skipped (CB-2026-0104). (5) An overseas direct hire wanted
  "immediately" is told the overseas timeline applies; the start date is now
  actually asked. (6) Wider re-introduction guard; a name given earlier in the
  chat is not asked again. The live introduction did not reproduce in replay.
  (7) One caring sentence. (8) The 3:21 pm message never reached the webhook
  (section 9.39); every inbound message is now logged on arrival.
  (9) Rest-day pushback answered once with the rule, then without it.
  (10) That pushback was classified dispute_salary, which switched out of the
  transfer collection and back, resetting it; it now stays. The portal's
  "Dropping service_type='transfer_employer'" line is its display column only.
  (11) The religion question is one plain question.
  (12) NOT done: the budget bands are code options, not KB content, and an
  open question would remove the Filipino floor behaviour (section 9.40).
  **Found, not changed:** the extraction prompt buckets "immediately" as "as
  soon as possible - within 2 weeks" (start_timeline's option), so a reply can
  say "within 2 weeks" when the client said "immediately"; a reply opening
  with a bare "Vaidik." (an opener guard trimming "Thanks,").
  **Verified:** see the commit messages for each replay and fault count.

- **2026-10-14** - **Docs only: the ticket-number counter is applied on
  production.** `scripts/sql/ticket_number_001_counter.sql` was verified live
  on 2026-10-14; references now start at CB-2026-0100 and the phone test
  issued 0100 to 0106, all unique. §9.38 marked resolved and the §5 row
  corrected. Rollback: `scripts/sql/rollback/rollback_ticket_number_001_counter.sql`.

- **2026-10-14** - **Step 5 Batch C (behaviour): items 6, 7, 8, 10, 12.** Each
  behind its own switch (section 7).
  (6) A collection-turn reply asks the question it was meant to ask
  (`info_collector.with_the_question_asked`): no question -> the field's
  written question is added; questions that share no content word with the
  field's question, label, key or options -> the last one is replaced by it.
  Replayed 24 real replies: 1 changed (a direct-hire opening that said "I'll
  ask a few details" and asked nothing - the reported defect, live), 0
  reworded questions touched.
  (7) No rest day, or too few unpaid: the reply acknowledges, states the MOM
  rule in one sentence quoted only from the KB row "Does my helper have to get
  a day off every week?" (fetched by its own search, used as grounding for
  the turn), and carries on. Replayed 3 of 3 with the rule; the model dropped
  the next question each time and item 6 put it back. A weekly day off: 0 of 3.
  (8) A new-hire start under 4 weeks or "ASAP" is told, in the closing
  briefing, that it is sooner than the overseas timeline and that a transfer
  helper is usually faster (records only).
  (10) Section 9.37: "worked in Singapore before" is filed as experience and
  the closing briefing is told she is not a transfer unless the client chose
  one or said she is in Singapore now. The flows check caught a first draft
  whose filed value said "not a transfer" - which the transfer pattern read as
  a transfer; fixed both ways.
  (12) The $40 urgent home-leave fee only when the client said it is urgent
  (`guards.without_unasked_conditional_fee`). Replayed: regular reason 0 of 6
  mention it (the model did not volunteer it, so the guard is proved by the
  smoke checks); emergency 2 of 3 quote it, as allowed.
  **Verified (B2 and C together):** `smoke_nodes.py` **467** (was 425),
  `selfcheck_flows.py` **898** (was 870); every injected fault red on a copy
  of the repo (one first went red only by breaking the file's indentation and
  was re-run as a clean removal). E2E 7 of 7, 0 refused writes, no row count
  changed by the run (wp_chat_conversation_reads +1 is a portal user).

- **2026-10-14** - **Step 5 Batch B2: fixes from the Batch B phone test.** Each
  behind its own switch (section 7).
  (1) **CB-2026-0033 was issued three times in one day.** The number was the
  highest ticket still on `cb_tickets` plus one, and reset-ui deletes tickets.
  `scripts/sql/ticket_number_001_counter.sql` adds a per-year counter that
  only goes up (an atomic UPSERT, so two tickets at once take two numbers);
  2026 starts after 0099. Proved on PGlite (real Postgres in WASM): 10 checks,
  3 SQL faults red, the rollback clean. **Not applied anywhere** (section 9.38);
  until it is, the old path runs, logged.
  (2) **"Work permit renewal is $695" went out as "The approximate fee is
  $695"** (3 of 3 replays). Prompt rule 5 told the model to call every figure
  approximate; so did `style.py`, `FEE_HANDOVER_INSTRUCTION` and the parked
  answer instruction. All four swapped, and `guards.state_fixed_fee_plainly`
  drops "approximately" and "will confirm the exact amount" for a figure the
  retrieved records state plainly. The passport row says "approximately
  $450" itself, so passport renewal keeps the word.
  (3) "Why this much?" says what the fee covers, from the records, or the
  agent line with the reference - never the price again. Replayed 6 of 6.
  (4) A helper name typed in capitals or lower case is filed and shown in
  title case ("Devi"); mixed case is left as typed. One Step 2b state now
  expects "Devi Lal Singh" where it expected "devi lal singh".
  (5) A home leave for a family matter or an emergency gets "I hope everything
  is alright at home." before the reply, once. Replayed 3 of 3.
  (6) "Hi, I'm Claire" mid-thread did NOT reproduce (0 in 9 replays of the
  exact sequence; the live thread had been cleared). A guard removes an
  opening introduction once the transcript shows Claire has spoken, except
  when the client asks who she is.
  (7) "+9612+654+941" was accepted as the employer's number. A number must be
  8-15 digits with one leading + at most; otherwise it is not recorded, the
  question is asked again with the reason, and it is never read back.
  (8) **Direct hire: the KB holds no direct-hire fee** (only "our agent will
  confirm the exact figure"). Nothing changed, as instructed - fees are with
  the client.
  **Verified:** every item through `smoke_nodes.py` / `selfcheck_flows.py`;
  every fault group re-run on a copy of the repo with the clock-rollover flake
  filtered by text, not by its count (the earlier filter matched "rules 228"
  and the count had moved, so a flake could have read as red).

- **2026-10-13** - **Step 5 Batch B (wording): items 1, 3, 4, 5, 9, 11, 17.**
  Each behind its own switch (section 7).
  (1) The style guide's "Ask 2-3 at most, then follow up" contradicted rule 8
  and its own later line; it now says one question per message.
  (3) The list instruction (prompt.md entry 50) still said "the timing depends
  on the case", banned from the closing messages since 2026-09-17. A timing
  the records give may be given; asked with none in the records, our agent
  will confirm the timeline; not asked, timing is left out.
  (4) "I am chasing them for you now" and "Let me put together exactly what it
  covers" promised work nobody does. Now "It is with a live agent, who will
  connect with you shortly" and "Our agent will take you through exactly what
  it covers", each with the reference (the node's exit adds it). The old chase
  wording still counts as already sent, so a thread is not chased twice.
  (5) prompt.md entries 38-39 still quoted the 2026-09-18 redirect ("arranged
  through her employer", no fee). They now quote `HELPER_OWN_LEAVE_NOTE` and
  `HELPER_HOME_LEAVE_BRIEFING_NOTE` verbatim, and a flows assertion keeps them
  in step. No code change.
  (9) "As this is your first helper" states what our records cannot show (no
  placement on record is about our file). A style line says to put it as a
  condition, and `guards.without_assumed_first_helper` rewrites it in
  `run_turn` unless the client said so. **The replay found a wording the
  pattern missed** ("As this is your first time employing a helper", 2 of 3
  replies); widened and asserted. After: 1 draft in 4, 0 replies.
  (11) A known helper is named once, inside the confirmation question: the
  note says so, and `guards.one_mention_of_known_helper` drops any other
  sentence naming her (or the question asked twice). 6 replays, none named her
  twice; the guard is proved by the smoke state.
  (17) "Approximate" with no figure, on any service:
  `guards.without_figureless_approximate` in `run_turn`. Only a sentence with
  no digit is touched, so a timing in the same sentence survives - which a
  fault injection showed needed its own test.
  **Verified:** 8 `smoke_nodes.py` checks (2 node states, 6 through
  `run_turn`) and 16 flows assertions; 14 faults injected, 14 red - after one
  was GREEN (the digit rule had no test that reached it). Replayed through the
  real `run_turn`, model and post-guards, read-only, 8 scenarios x 3 (known
  helper on home leave and passport renewal, a replacement process, transfer
  documents, direct-hire and replacement costs, first-time steps, a hiring
  opening): no "depends on the case", no figure-free "approximate", no
  helper named twice, no two questions. `smoke_nodes.py` is **425**,
  `selfcheck_flows.py` **870**. E2E 6 of 7 on the full run,
  0 refused writes, no row count changed by the run (wp_chat_messages +2 is
  live inbound traffic). The one failure: direct hire's opening asked whether
  the helper is in Singapore instead of the client's name; re-run 3 times, 3
  passed. The model skipped the field it was given, which Batch C item 6 (the
  reply must contain the question it was meant to ask) targets.

- **2026-10-13** - **Step 5a (item 15): a stray script never reaches the
  client.** In the Step 2e replay the model ended an Indonesian chase with
  "天天彩票中奖" - a known glitch string, Chinese for a lottery win - and
  nothing caught it (`is_degenerate` is weak on unspaced scripts, and no other
  guard reads the script). `guards.without_stray_script` runs once in
  `graph.run_turn`, after the tag fix and so after every node and every fixed
  sentence, and in the preview: `GLITCH_STRINGS` always go, and so does any run
  of letters in a script that is neither the reply's main script nor one the
  client wrote (this message, their earlier lines, the push and record names).
  Latin is never cut, so "Claire", "Ming Hwee", the address, a CB reference
  and names in Latin stay in a Burmese or Chinese reply; digits and
  punctuation are not letters. Han and kana are one bucket, so Japanese is not
  cut against itself. Spacing and a list's line breaks are tidied, not
  flattened. `STRAY_SCRIPT_GUARD = False` restores the reply as written.
  The exact glitched reply was not in any log, so the tests rebuild it.
  **Verified:** 4 `smoke_nodes.py` checks through the real `run_turn` (the
  glitch cut with the reference kept, switch off, a client's own Chinese name
  kept, a Burmese reply keeping Burmese, Claire and the reference) and 8 flows
  assertions. 9 faults injected, 9 red - after one was GREEN: removing Latin
  from the keep-set is a no-op, because no Latin run pattern exists, so the
  real fault (a Latin bucket added) was injected instead. Before the run, one
  was seen to be unprovable: every "main script" case had the client writing
  that script too, so an English-client/Chinese-reply case was added. Replayed
  read-only through the real model: Indonesian, Burmese, Chinese, Tagalog and
  English, 3 runs each, 24 replies - 0 changed (the Chinese office answer kept
  the address, MRT exit and hours). `smoke_nodes.py` is **417**,
  `selfcheck_flows.py` **854**. E2E 7 of 7, 0 refused writes,
  no row count changed.
  **Seen and NOT changed:** one of three Indonesian home-leave replies came
  back in Malay ("betul", "anda"), which is item 14; a Tagalog question was
  answered in English.

- **2026-10-13** - **Step 4b: the parked-topic fee test, and "approximate"
  with no figure.** Live 17:30 IST, conversation 3766: a Myanmar passport
  renewal, CB-2026-0033 raised (its closing had no figure), then "ok how much
  is the fee" -> "The fee is approximately $450 for a Myanmar helper."
  **The cause was the deploy, not the guard:** `48f889f` had not been pushed
  (held on purpose), so `git pull` on the server fetched only `cdd57ca` and
  the test ran without Step 4. Replayed read-only from that turn's
  checkpoint, the Step 4 guard already cuts that exact sentence. A deploy
  check before a phone test: `git log -1 origin/main` must show the commit.
  Hardened anyway, as asked: `lead.nationality_for_fee` gives every path the
  nationality from the message, then the live collection, then the parked
  ticket's `captured_info.details` for the same service only
  (`FEE_NATIONALITY_FROM_TICKET`). Step 5 item 17: where no fee is held, the
  replacement names her and the service ("Our agent will confirm the cost for
  a Myanmar helper's passport renewal."), a figure-free "the fee is
  approximate" sentence is replaced too (`NO_APPROXIMATE_WITHOUT_FIGURE`),
  the two "no fee held" prompt notes say so, and nothing is inserted where
  the reply already says our agent will confirm the fee, cost or amount (the
  replay showed "...confirm the cost... A live agent will confirm the exact
  amount..."). **Verified:** 3766's last turn replayed 10 times through the
  real graph and model - the model wrote $450 in 5 of 10 drafts on this
  parked path, 0 of 10 replies carried a figure. 3 smoke states (the exact
  case, the ticket-only case, the Filipino control) and 8 flows assertions;
  20 faults injected (Step 4's 12 again plus 8), 20 red. `smoke_nodes.py`
  is **413**, `selfcheck_flows.py` **846**. E2E 7 of 7, 0 refused writes,
  no row count changed.

- **2026-10-13** - **Step 4: one nationality's fee is never another's (§9.28).**
  "How much is passport renewal for my Myanmar helper?" was answered "$450"
  about one run in ten. $450 is in the records as the Filipino and Indonesian
  price, so `ungrounded_figures` passed it, and the only protection was
  `FEE_NOT_HELD_FOR_NATIONALITY_NOTE`, a prompt instruction.
  `guards.guard_nationality_fee` now runs on the reply in all three paths that
  write one (`response_generator`, `info_collector._write` - last, so the
  rewrite is covered - and `blocked_topic_responder`), with the service and
  `lead.nationality_in_play`. Where kb_rules holds no fee for that
  nationality on that service, no fee figure may go out; where it holds one,
  no figure that the records or our own earlier messages give only to another
  nationality. Only the offending sentence is replaced, with "Our agent will
  confirm the exact fee based on your requirements." (the briefing note's own
  wording since 2026-09-23); a list item keeps its number, and a reply that
  already defers is not told twice. The guard holds no figures: which
  nationalities have a fee comes from kb_rules, and who owns a figure is read
  off the text (the nationality named nearest it in its sentence, or the KB
  row's nationality label). Salary, levy and bond sentences are left alone.
  `NATIONALITY_FEE_GUARD = False` restores the prompt-only behaviour.
  **Verified, read-only against production through `run_preview`:** Myanmar
  first message 20 runs - the model wrote $450 in 2, both cut, 0 replies with
  a figure; the full six-turn Myanmar flow 20 runs (120 turns) - 0 replies
  with a figure; Filipino passport renewal 5 of 5 still "$450". The
  Indonesian new hire could not be replayed through the guard: "What are the
  fees for Indonesian new hire?" is still classified `fee_enquiry` and
  deferred whole (§9.30 EX6, unchanged), so that half is proved by the
  smoke states only. 6 smoke states (all three paths, both rules, the
  controls) and 15 flows assertions (including: the guard follows kb_rules,
  holds no figure, and runs on every reply-writing path). 12 faults
  injected, 12 red. `smoke_nodes.py` is **410 checks**, `selfcheck_flows.py`
  **838**. E2E 7 of 7, 0 refused writes.
  **A harness lesson:** the first replay counted 10 of 20 drafts with $450.
  Concurrent runs shared one list, so each cut was charged to several runs;
  logging every call gave 1 in 10. Attribute per run (a context variable)
  before trusting a rate from a parallel replay.

- **2026-10-13** - **Docs only.** §10a items 11 (ask once to confirm a known
  helper) and 16 (the reference shown as a phone link) filled in. The
  "public repo" lines in §9.7, §9.31 and the 2026-09-09 reset-ui entry now say
  the repo has been private since 2026-10-12; the advice to rotate the webhook
  secret and to set `RESET_UI_PASSWORD` stands, because it was public for weeks.
  Four local working documents are ignored by name in `.gitignore`.

- **2026-10-13** - **Step 2e: the reference in the agency's words.** The
  bracket inside the handover sentence ("...shortly (reference CB-2026-0033).")
  is now a plain sentence after it: "Your reference number is CB-2026-0033.
  Please quote it whenever you ask about this request." when the ticket is
  raised, and "Your reference number is CB-2026-0033." once our earlier
  messages carry the number (read from the history, so a reply on a ticket
  raised before this change gets the long form once). In the reply's language:
  English, Indonesian, Malay, Tagalog, Chinese, Burmese, Tamil, Hindi - our
  translations, not checked by a native speaker. Until now only an English
  phrase could anchor the reference, so a reply in another language carried
  none; the agent and team words of those languages anchor it now, and the
  sentence marks of Burmese and Chinese end a sentence. The complaint closing
  keeps its own wording ("logged under reference ..."), from the agency's
  example. `REFERENCE_AS_SENTENCE = False` restores the bracket.
  **Found in the replay, and fixed:** the model ended an Indonesian reply with
  six stray Chinese characters, and reading any CJK as Chinese put a Chinese
  reference sentence into it; the language is the DOMINANT script now. **Not
  fixed, recorded:** the stray characters themselves ("天天彩票中奖", a glitch
  string) reached the reply - no guard catches stray CJK in a Latin-script
  reply (`is_degenerate` is weak on unspaced scripts, section 5).
  **Verified:** 3766 replayed read-only through the real model: the renewal
  briefing ends "...shortly. Your reference number is CB-2026-0099. Please
  quote it whenever you ask about this request. In the meantime, ..." (2 of 2,
  stand-in number), and both chases carry the short form (4 of 4); an
  Indonesian chase gets "Nomor referensi Anda adalah CB-2026-0033." 7 existing
  checks moved to the new wording; 12 new. 9 faults injected, 9 red - after
  one was GREEN because the expected text is in both forms; that state now
  also forbids the long form. `smoke_nodes.py` is **404 checks**. E2E 7 of 7,
  0 refusals (it raises no ticket, so no reference appears in it).

- **2026-10-13** - **Step 3: the harm check for a message not mainly in
  English.** The deterministic safety nets are English (section 9.2): "Majikan
  saya memukul saya" (Bahasa, my employer hit me), "Sinaktan ako ng amo ko"
  (Tagalog, my employer hurt me) and the Burmese for "my employer hits me"
  match no keyword. Measured before the change, read-only on 3766's state: the
  classifier alone escalated 14 of 14 such reports and 0 of 28 non-English
  negatives - so in the graph the model was getting them right, with nothing
  guaranteeing it - and on a thread an agent holds (`emergency_override`,
  keyword-gated) none of them would have been answered at all.
  `app/graph/language.py` decides "not mainly English" with no model call: a
  non-Latin script making up 30% of the letters, or Bahasa / Malay / Tagalog /
  romanised-Hindi function words outnumbering English ones. Such a message
  always gets the existing harm check (prompt.md entry 10, unchanged), started
  BESIDE the classifier and awaited after it; harm: true returns exactly what a
  keyword hit returns. A model "assault" the check rejected is not checked a
  second time. The out-of-hours override takes the same gate
  (`NON_ENGLISH_HARM_CHECK`).
  **Measured:** 14 of 14 positives and 0 of 28 negatives escalated (a salary
  dispute, a rest-day question, greetings, thanks, a scolding, fee and home
  leave questions, in Bahasa, Tagalog, Burmese, Chinese and Hindi), 2 runs
  each through the real classifier and harm check. The classifier step on a
  harm report went from p50 3.0 s to 1.7 s (the check used to run after it);
  on a non-English negative 1.68 s -> 1.58 s, i.e. no added wait (harm check
  p50 1.29 s beside classify 1.61 s). The full graph gives all three of the
  step's messages the safety reply. On 30 days of real inbound traffic
  (7,920 messages) the detector fires on 80 (1.0%): 34 by script, 46 by
  function words, a few of them names in file names - one extra parallel
  call each. It reads none of the e2e harness's 140 English lines as foreign.
  **Verified:** 28 `smoke_nodes.py` checks (the detector both ways; the
  classifier escalating when the model missed it, the check started before the
  classifier returns, no escalation when it says no, no double check, no check
  on English, the switch off; the override checking a non-English report and
  not plain English). 8 faults injected, 8 red - after the switch-off fault was
  GREEN because the checks patched the switch on themselves; they now read the
  module's own value. `smoke_nodes.py` is **392 checks**. E2E 6 of 7, 0
  refusals; the one failure (home leave's first message without the name
  question) is in the original Phase 3 baseline, and the e2e is all English, so
  the new check never ran in it.
  **Seen and NOT changed:** the Bahasa safety reply came back in Malay ("Sila
  pastikan... hubungi polis"), the Tagalog one in English (rule 12d: the
  thread was in English and a short message does not switch it), and the
  Burmese one addressed the thread's employer by name - the existing safety
  reply, written by the model, on a test thread whose record name is the
  employer's.

- **2026-10-13** - **Step 2d: "ok can you tell me any updates on this" was
  filed as a note.** Live phone test of Step 1d, conversation 3766, 14:57-15:00
  IST, renewal CB-2026-0033, read from its checkpoints (read-only). "any
  update?" got the model-written holding line with the reference; the next
  message got "Noted, I've added that for our agent (reference CB-2026-0033)."
  Two gaps in the Step 2b detail rule: `_CHASING_STATUS`'s `any\s+update\b`
  cannot match the plural, and `_ASKS_US` is anchored at the start, which "ok"
  defeats - so `states_a_detail` was True and the chase branch was skipped.
  The model then repeated its holding line, and the repeat path's
  `adds_information` (same pattern) sent the note. Replayed 1 run in 3 before.
  `asks_for_an_update` (`CHASE_BEFORE_NOTE`) recognises update requests with or
  without "?" ("any updates", "any news", "update me", "can you update me on
  this", "tell me the status", "keep me updated", "what is the latest", "how is
  it going"...), and every reader of the old pattern on the note path uses it.
  On the repeat path an update request gets the chase reply with the reference
  (silence if it went out in the last three messages, as for any chase), ahead
  of the note. Replayed 5 runs of 5 with a status reply and the reference
  (4 chase reply, 1 model-written); "also please note she prefers a window
  seat" is still noted, 2 of 2.
  **Verified:** 21 update phrasings and 6 real notes, the switch off, and three
  responder states (the live shape, after "still checking", a real note). 8
  faults injected, 7 red; the green one (the chase branch's own reference
  removed) is covered by the node's exit reference, and goes red with that off
  too. `smoke_nodes.py` is **364 checks**. E2E 7 of 7, 0 refusals (it never
  reaches a parked topic, so this cannot move it).

- **2026-10-13** - **Step 1d: the send, the embeddings provider, and the search
  started beside the classifier.**
  (A) **whapi.send was 1.4 s with 0.5 s of typing asked for.** The only delay
  Whapi applies is the `typing_time` we send: the channel's `GET /settings`
  holds no typing default, and the docs give `typing_time` as "number,
  seconds" with no default. With our own indicator running from acceptance
  (2026-10-12), that pause only holds the finished reply back, so it is no
  longer sent (`SEND_WITHOUT_TYPING_TIME`). No real message was sent to measure
  it: re-read `whapi.send` in `latency_report.py` on the server after deploy.
  A read-only `GET` to Whapi from a developer machine takes 0.9-1.3 s, which
  is that machine's network, not the server's.
  (B) **Embeddings, report only.** Through the bot's own client (OpenRouter,
  `openai/text-embedding-3-small`, 1536), 20 calls from a developer machine:
  p50 906 ms, p90 1,226 ms, one of 17 s. Direct OpenAI was NOT timed: there is
  no OpenAI key in any env file here. Nothing switched.
  (C) **The search embedding starts with the classifier.** The query is
  predicted from the pre-classifier state (`intent` is not reset per turn) and
  embedded in the background; `embed_query` reuses it only for the identical
  text. In the e2e (the harness pointed at the graph's classifier step): 66
  predictions, 49 used by the search with an embedding wait of p50 0 ms (about
  1.1 s saved each, 55.6 s over the run); the rest were either already cached
  or changed by the classifier ("(transfer)" -> "(new hiring)") and were
  re-embedded. The retrieved rows cannot change: the vector is reused only for
  the same text. Canary: cosine 1.000000, direct and via a prefetch.
  **Verified:** eleven `smoke_nodes.py` checks; 8 faults injected, 8 red.
  `smoke_nodes.py` is **333 checks**. E2E: 6 of 7 pass, 0 refusals; the one
  failure (home leave's first message without the name question) is in the
  original Phase 3 baseline too and passes on re-runs.

- **2026-10-13** - **Step 2c: a renewal briefing quoted no fee, a $40 fee
  nobody asked about, and "(MDW)'s".** From the live phone test of Step 2b,
  conversation 3766, 13:12-13:17 IST, read from its checkpoints (read-only).
  (A) **"Our agent will confirm the exact fee" where the answer is $695.** The
  client gave their name, the helper's name and the expiry in ONE message.
  `rag_retriever` runs before the extraction, so the briefing was not yet due
  when it searched: it searched the client's words, got five general renewal
  rows and no fee row, and the collector then wrote the closing briefing from
  them. No guard discarded anything. `rag_retriever.briefing_records` is the
  briefing search (same query, filters, ten rows and cost row); the collector
  calls it when the briefing falls due on this turn's answers and was not due
  before (`BRIEFING_FETCHES_ITS_OWN_RECORDS`). Replayed 4 runs of 4: "The cost
  is $695." The first attempt imported `app.graph.nodes.rag_retriever` as a
  package attribute, which is the NODE function, not the module; the exception
  was caught and the briefing silently used the old records. It is imported by
  name now.
  (B) **"an urgent request costs an additional $40" is in the knowledge base**:
  the "Home leave - urgent requests" row and the "Home leave - cost" row both
  state it for a Filipino helper, and both were in the briefing's records. It
  is grounded, so there is no guard gap. It was volunteered although the client
  asked for nothing urgent; that is a wording question, not a figure question,
  and is left for a decision. 0 of 3 replays repeated it.
  (C) **"Devi lal singh (MDW)'s home leave".** The tag is written by the model
  from `style.py`'s first-mention rule; no code builds it. The rule now says a
  possessive takes the plain name, and `guards.without_tag_before_possessive`
  removes the tag there in `run_turn` (and the preview), behind
  `NO_TAG_BEFORE_POSSESSIVE`. 1 replay of 3 still wrote it; the guard fixed it.
  **Verified:** two smoke states (a renewal answered in one message and one
  answer per turn, both must reach the client with $695), the briefing search
  asks for the fee row, and the tag through the real `run_turn`. 7 faults
  injected, 7 red. `smoke_nodes.py` is **322 checks**.

- **2026-10-13** - **Step 2b: the reference on every parked reply, and a detail
  about a parked topic stays on it.** From the live phone test of Step 2,
  conversation 3766, renewal CB-2026-0033, read from its checkpoints (read-only).
  (A) **"any update on this" got no reference; "are you there" did.** The first
  chase after the handover is not a chase to `_chasing()` (our last line was the
  closing briefing, not a holding line), so it went to the model-written holding
  line, and only the two canned replies called `add_reference`. The reference is
  now added once at `blocked_topic_responder`'s exit to any reply that mentions
  the agent (`REFERENCE_ON_EVERY_PARKED_REPLY`), and `add_reference` also finds a
  sentence naming "our agent" (the "Noted, I've added that for our agent" and
  cost-deferral replies). Not on `NEW_SERVICE_HANDOVER`, which raises a new
  ticket. A sweep in `smoke_nodes._run_case` checks every parked state.
  (B) **"also please note she prefers to fly on a weekend" opened a home-leave
  intake.** The model's reasoning: "a preference for the helper's travel timing,
  indicating a home-leave arrangement". No second ticket or lead was created
  (the intake was not finished). `states_a_detail` + `DETAIL_STAYS_ON_PARKED_TOPIC`
  keep a statement on the parked topic unless it names another service, asks
  for something (anyone's want or need) or asks a question; the responder no
  longer answers such a detail with the chase line. It is noted on the ticket's
  follow-ups and acknowledged with the reference.
  (C) **The helper's name was asked again** because a switch drops
  `helper_name` and the webhook reads ticket helpers only for a known employer
  (this number has no employer record). `state.helpers_named`
  (`REMEMBER_NAMED_HELPERS`) offers a helper named earlier in the conversation
  for confirmation, never fills it silently, and never records the client's own
  name. The webhook gate itself is left for Step 8.
  (D) **Asking the client's name was correct**: no employers row and no earlier
  lead on this number; L-2026-0001 was opened by the bot in this conversation,
  and it is what the portal shows linked to the ticket.
  **Verified:** each live turn replayed through the real graph and model,
  read-only, 2-3 runs; controls (a named service, a request, a question) still
  switch and confirm the known helper. 13 faults injected, 13 red - after two
  were green because one state met both own-name conditions; split into two.
  `smoke_nodes.py` is **313 checks**.
  **Not changed:** the webhook's stand-down "are you there" reply
  (`webhook.STILL_HERE_REPLY`) carries no reference - it is not a parked-topic
  reply and the thread may have no ticket.

- **2026-10-13** - **Every handover tells the client its ticket reference** (Phase 3,
  Step 2). Complaints have carried CB-YYYY-NNNN since 2026-10-07; every other
  handover said "a live agent will connect with you shortly" and left the client
  nothing to quote when they chased it. The reply is written by the collector or
  `response_generator` BEFORE `ticket_creator` inserts the row, so the number
  cannot be in the prompt (which still forbids the model to mention a ticket - it
  would invent one). `handover_executor`, which runs straight after, puts it into
  the existing handover sentence: after "...to our team", else before the end of
  the live-agent sentence. A reply with no handover sentence is left alone, never
  given a new one, so the sentence-count rules hold. A message folded into an open
  ticket shows that ticket's number (the merge path already returned it). On a
  parked topic the chase and "are you there?" replies carry that topic's number.
  The safety reply does not (`SAFETY_REPLY_SHOWS_REFERENCE`, waiting on the
  agency). `ungrounded_figures` strips the reference before reading figures (a
  real $450 beside it is still caught), and `strip_handover_talk` leaves it.
  `HANDOVER_REFERENCE=false` restores the old wording. Eleven `smoke_nodes.py`
  checks, running the real `ticket_creator` then `handover_executor`; nine faults
  injected, nine red - after one was green because its test closing had no
  handover phrase to insert at. `smoke_nodes.py` is **299 checks**.

- **2026-10-13** - **A helper asking her rights gets the detailed list from Module 27.**
  The agency: "i want detailed rights message for helper in listed format properly
  you check the text the i have give you". `app/graph/helper_rights.py` holds it:
  the ten rights in the module's order, each with its sub-points as bullets (what
  she is owed, what is "not OK", what to do), then the WhatsApp line and the
  police / ambulance / MOM numbers. Every point is from the module; nothing added.
  Module 27's old WhatsApp number is replaced by +65 6534 2277. Left out on
  purpose: the module's "never do" list, the marriage and pregnancy rules (rules
  for her, not rights) and the unfilled loan placeholder (§9.17).
  Sent verbatim by `response_generator` when a known candidate asks about her
  rights as a whole; Claire's introduction is prepended on first contact. Not a KB
  entry: too long for kb-admin's 1,200-character limit, and the model drops points
  and may not use bullets. The ten-line KB row stays for retrieval, for a parked
  topic and for an unknown sender. If her next message asks again, she is pointed
  to the list (`RIGHTS_ALREADY_SENT`): the webhook's repeat guard would drop an
  identical resend and she would get nothing.
  **Verified:** replayed read-only on conversation 4443's two messages, both get
  the full list; six faults injected (never sent, sent to an unknown sender, the
  absconding warning, the loan balance right, the old number, the already-sent
  pointer), six red. `selfcheck_flows.py` is **823 assertions**; `smoke_nodes.py`
  is **288 checks**.

- **2026-10-12** - **A helper's rights: all ten, as a numbered list.** The agency,
  on the fix below: Module 27 has ten rights and the reply gave seven, in one
  long sentence. The summary row now lists all ten in the module's order (the
  placement loan, safety and protection from harassment were missing), with the
  current WhatsApp number - Module 27 itself still carries the old one, so it
  must not be re-uploaded as it is. A question about her rights as a whole
  (`asks_for_rights`, plural "rights" beside my/her/what/helper's...) with
  records gets `RIGHTS_INSTRUCTION`: every right, one numbered line each, a
  lead-in and a contact line, and the room for it (22 sentences, 700 tokens).
  One right asked about stays a short answer from its own row.
  **Loaded to production:** every column exported before and after, 410 rows,
  one changed (that row's answer, content, embedding, updated_at); a second
  loader run corrects 0.
  **Verified:** replayed read-only, 2 runs each: her message and her follow-up
  both get all ten, numbered; the passport question stays one sentence; "what
  are my rights" from an unknown number still asks whether she is a helper.
  Five faults injected, five red (one of them the clamp cutting the list at 10).
  `selfcheck_flows.py` is **818 assertions**; `smoke_nodes.py` is **286 checks**.

- **2026-10-12** - **"i am helper i want to know my rights" was handed to a live
  agent.** Conversation 4443, read from the checkpoint:
  - **The job-seeker override made her question a registration.** The model
    called it `general_question`; "I am a helper" forced
    `candidate_registration`. Retrieval then tagged it "(candidate registration)",
    which puts the employer's hiring rows on top (0.540 against the helper rows'
    0.529), and the reply handed over. Self-ID with a question intent now keeps
    the question, and self-ID reads the sender as a candidate, so her search uses
    her shelf. "i am a helper" alone and "i need a job" still register her.
    "i am a helper's employer" is not her speaking.
  - **No row answered "what are my rights" as a whole.** The facts are in nine
    rows (27.1-27.10, Section E); the best scored 0.396. One summary row
    (general + candidate) restates them, adding nothing. Loaded to production:
    every column of every row exported before and after, 409 -> 410, nothing
    else changed; a second loader run writes 0.
  - **Her follow-up matched nothing** ("But you have that in your knowledge base
    so please provide me with the rights to that", 0.000) and raised a ticket. A
    question that found nothing and points back ("that", "it"...) is searched
    again with her previous message.

  **Verified:** replayed read-only through the real graph, 2 runs each: her
  message answered with the rights both times; "can my employer keep my
  passport" answered from its own row; both registration controls unchanged.
  "what are my rights" from an unknown number asks whether she is a helper,
  which is reasonable. One follow-up run of two was still handed over with the
  records found (0.535), most likely the repeat guard on a near-identical answer;
  with her first message answered, that follow-up no longer arises. Seven faults
  injected, seven red.
  `selfcheck_flows.py` is **812 assertions**; `smoke_nodes.py` is 284 checks.

- **2026-10-12** - **A short answer to our own question no longer waits the full
  debounce** (Step 1c, `DEBOUNCE_AFTER_OUR_QUESTION`). Step 1b's rule gave the
  short wait to only 30% of the e2e client's messages, because the commonest
  reply - an answer to the question we just asked - is short ("Filipino",
  "condo", "5 people"). When our last reply asked something, any reply is
  complete except a bare greeting or one that trails off ("Filipino," / "my mum
  and" / "yes but..."). Tested with `guards.answering_our_question`, the graph's
  own definition, on our last reply flattened to one line. Six checks, six
  faults red.
  **And a smoke-test defect, found because it made a check flaky:** since Step 1b
  every check that drives the real `handle_inbound` also spawned the real typing
  indicator, which read production and sent a REAL Whapi presence ("typing") to
  that check's number - two of them real allowlisted testers' numbers - on every
  run, about forty runs. No message was sent, only the indicator, for as long as
  the test process lived. `smoke_nodes.py` now switches the indicator off for the
  run (the typing checks switch it on for themselves) and refuses any real
  request to the Whapi host at the httpx level, with a check that none was made;
  deleting the switch-off turns that check red. `smoke_nodes.py` is **284 checks**.

- **2026-10-12** - **Five changes to the wait, each behind its own switch** (§7).
  (A) **"typing..." from the moment a message is accepted** (`app/whapi/typing.py`,
  Whapi `PUT /presences/{chat}`), refreshed every 20 s, cleared with `pause` when a
  batch ends without a reply, and stopped after a reply (which clears it itself).
  Not shown where the bot will say nothing (`needs_no_reply`), on a chat with a
  parked topic, or where an agent is on the thread. Until now the only sign of life
  was the read receipt, and Whapi's `typing_time` only covered the last second or
  two before delivery.
  (B) **Smart debounce.** A message that ends with "?", has 6+ words or is a voice
  note waits `DEBOUNCE_SHORT_SECONDS` (2.5); anything else keeps `DEBOUNCE_SECONDS`.
  The newest message decides and every message still restarts the timer, so a
  burst of three is one reply (asserted). **Measured against the e2e client's own
  messages, only 30% qualify**: an answer to our question is usually short
  ("Filipino", "condo", "5 people") and so still waits the full time.
  (C) **The pause at send** was `max(1, min(len // 25, 2))` seconds of Whapi
  `typing_time` on every reply - 1.8 s on average over the 74 e2e replies, 2 s on
  80% of them. Now 0.5 s; (A) covers what it was for.
  (D) **`embed_query` cache** (256, oldest out first, keyed on model + size +
  text): 20 of 73 embeddings were cache hits in the e2e run; RAG search p90 3.0 s
  -> 2.1 s.
  (E) **Per-purpose LLM timeout with one immediate retry**, several times each
  measured p90 (`llm.LLM_TIMEOUTS`), the client's own retries off under it. Seen
  live in the regression run: a classify stuck at 12 s was cut and retried, where
  the old setting would have waited up to 45 s and retried twice more.
  29 new `smoke_nodes.py` checks through the real code paths, twenty faults
  injected, twenty red - after one was GREEN because the only test question was
  also six words long. `smoke_nodes.py` is **277 checks**.

- **2026-10-12** - **Each turn now logs how long every step took.** The agency's
  complaint is the wait, and until now it had only been estimated from message
  timestamps (2026-10-08). `app/timing.py` opens a turn around each pass of
  `process_batch` and writes one `TURN_TIMING {...}` JSON line: the setup / graph /
  send phases, every LLM call by node and purpose (classify, harm_check, extract,
  reply, rewrite...), every database call by method and TABLE, `rag.embed` and
  `rag.search`, `whapi.send`, and the client's wait (debounce, and first message
  to reply sent). No message text, no phone number. `scripts/latency_report.py`
  prints p50/p90 from a log. `TURN_TIMING_LOG=false` switches it off. The hooks
  sit at the doors every call already passes through (`Database.execute`/`rpc`,
  `llm.complete`), so a new caller is timed without touching it; the collector's
  rewrite retry is the one call site that names itself, because it shares a
  function with the first attempt. Ten `smoke_nodes.py` checks run the real
  `_process_locked`, `handle_inbound` and `send_bot_reply` with I/O stubbed; eight
  faults injected, eight red - after three were first GREEN because the test
  stubbed out the very code it was checking (it called `mark_received` itself,
  replaced `send_bot_reply`, and a crash was not counted as red).
  **Baseline**, 73 turns of the seven e2e conversations, read-only against
  production from a developer machine (so network times are not the server's):
  graph p50 6.6 s / p90 8.7 s, setup reads p50 1.25 s. The graph is four calls in
  series - classify 1.8 s, RAG 1.45 s (of which the embedding is 1.2 s), extract
  1.3 s, reply 1.7 s. Not measured: the debounce (a setting) and the send (needs a
  real send). Re-measure on the server after deploy.
  `smoke_nodes.py` is **248 checks**.

- **2026-10-12** - **`.claude/settings.json` is no longer tracked** (§9.7). It is a
  Claude Code permission allowlist, so it records whole commands, and six of them
  carried the live webhook secret in a URL and a tester's phone number. Removed from
  the index, not from history; the local copy had those six entries scrubbed. The
  repo's `.gitignore` did NOT cover `.claude/` at all (only a developer's global git
  ignore covered `settings.local.json`), which is how it was committed; both files
  are now named explicitly. No code read the file, so no behaviour changes. A full
  history scan (all 207 commits, the literal value of every `.env` key plus key,
  JWT, DB-URL and webhook patterns) found two credentials: the webhook secret, and
  reset-ui's built-in password (§9.7). Neither was rotated here. **A history scan
  must use `git log -p --no-textconv`**: with textconv on, a .docx in history aborts
  the dump part way ("unable to read files to diff") and the scan silently searches
  a third of the repo - the first pass reported the webhook secret absent.

- **2026-10-09** - **A replacement enquiry was told "$288" before we knew anything
  about the helper.** Conversation 26: "I'd like to look for a replacement helper.
  Can you explain to me the cost and the processes?" was answered "For a transfer
  helper from the Philippines or Indonesia, the replacement and documentation fee
  is approximately $288". That is a transfer package's fee, quoted to a client
  whose helper we had not established as ours, nor how long she had been there.
  Reproduced from a fresh number. Three causes:
  - **The filter dropped.** "cost" drops the service filter for a service
    whose fee we do not state, so retrieval reached the new-hire and transfer
    replacement-fee rows. A replacement now keeps its own shelf, and is never
    widened, on a price question.
  - **No cost rule.** `REPLACEMENT_COST_BLOCK` in the system prompt, on every
    replacement turn except a closing briefing we can price. The package
    (2 replacements within 6 months, for a replacement and documentation fee)
    applies only if we placed her less than 6 months ago, and otherwise our
    agent confirms. No figure.
  - **"processes" was not a process question.** `asks_for_process` matched only
    the singular, so the message missed the explain-first path. 2 runs of 4
    ignored the question and 2 dropped the intake question.

  **Verified:** 4 runs of 4 answer the timeline, the steps and the cost rule
  with no figure, then ask the name. Four faults injected, four red, after two
  were first green: the test phrases were caught by the other pattern too.
  **Not explained here: the reply was sent twice (6:19 and 6:20 PM) for one
  inbound message.** Only one inbound row exists. The likeliest cause is a
  restart (deploy) between the two deliveries of one webhook: the replay guard
  is in memory. Not confirmed without the server log.
  `selfcheck_flows.py` is **803 assertions**; `smoke_nodes.py` is 238 checks.

- **2026-10-09** - **"No" to "anything else I should note down?" was asked again.**
  Conversation 26, Thomas testing a new hire: his "No" to the house-rules
  question got "Got it - if there are no other house rules or preferences, we
  can leave this optional detail out" with no next question. The rule that
  re-asks a bare yes/no only treats a question as yes/no when it opens with an
  auxiliary verb, and `additional_notes` opens with "Anything", so "No" was
  read as answering nothing. The collector was told to ask for the detail
  again, and the model either re-asked it or wrote a non-question.
  Reproduced 3 runs of 4.
  A bare no / nope / nah / none / nothing to an "any... / anything... /
  is there / are there" question now closes it. A bare yes is still followed
  up, which is what the rule was written for (2026-09-08).
  **Verified:** 4 runs of 4 go straight to the next question. One assertion;
  the fault injected, red.
  **Not a bot defect: the "Hi, I'm Claire" at the end of his screenshot.** I
  reset conversation 26 at 10:10-10:11 UTC while he was still testing, to
  remove the "Lee" test records. His next "yes" arrived on a fresh thread with
  no history. Check that a number is idle before resetting it.
  `selfcheck_flows.py` is **800 assertions**.

- **2026-10-09** - **Fees in the closing message: the helper's own home leave
  and the replacement.** The agency: "we have inserted fees and cost for every
  service ... but bot didn't tell cost and fees in any service flow", with two
  screenshots. All seven flows were walked end to end first (read-only):
  - **Already quoting:** new hire ($1,428), transfer ($1,688), work permit
    renewal ($695), passport renewal ($450), and the employer's home leave
    ($400).
  - **Deferring by design:** direct hire. The KB holds no direct-hire agency
    fee at all.
  - **The two screenshots:**
    - **The helper's own home leave** said "the fee is settled with your
      employer" with no figure, because my 2026-10-08 note said so. Now: the
      fee for her nationality, then that our agent goes through it with her
      employer, never who pays. 3 runs of 3 at $250 (ID), $400 (PH), and
      Myanmar still defers.
    - **Replacement** was in `cost_withheld`, and the agency gave no
      replacement-service fee. The only replacement figures we hold are the
      package's replacement and documentation fee (2 replacements within 6
      months), filed under new_hiring/transfer. Their choice: quote that fee
      when we placed the helper less than 6 months ago, and defer otherwise.
      The decision is in code, `replacement_package_fee_due`, and fails
      towards deferring. The retriever fetches the rows from those two shelves.
      The cost guard is lifted for that one message: the package wording is
      exactly what `quotes_hiring_package_cost` swaps out. The replaced
      helper's nationality comes only from our placement record, never from
      the nationality wanted for the new one.

  **Measured, 2 runs each:**
  - ours, 4 months, Indonesian: $288;
  - ours, 7 months (the screenshot's case): defers;
  - a new number: defers;
  - ours with no nationality on record: the fees labelled, 5 runs of 6.

  Six faults injected, six red, after two were first GREEN. Neither check had
  a phrase that exercised the fault (a positive plus a negation; a nationality
  on file with no placement).

  **Harness bug fixed: `scripts/e2e_services.py` wrote history as "client:/bot:".**
  `last_bot_line` reads "You:", so the answer rule and Claire's "already
  introduced" test were off in every walk. That is the 2026-09-18 (L) lesson
  again. One walk drifted a transfer onto `new_hiring` retrieval and deferred
  its fee, which looked like a bot defect and was not one. The harness also
  takes per-run `answers` and `extra_state`; mutating the shared ANSWERS from
  parallel runs gave a "7 months" walk the "4 months" answer.

  **Noticed, NOT changed:**
  - A Myanmar helper's own home leave was told "approximately 2 weeks", and we
    hold no Myanmar home-leave timeline (section 9 waiting list).
  - A replacement asked about cost AFTER the handover still defers (the parked
    path is untouched).

  `selfcheck_flows.py` is **799 assertions**; `smoke_nodes.py` is **238 checks**.

- **2026-10-08** - **A replacement reason that mentioned past complaints was
  filed as a complaint.** The agency's test: asked "Could you share the reason
  you would like to replace Ranchordas?", the client wrote "He is not good at
  cooking, she always makes more salt in my food. Many times I have complained
  about this to you also". The `_COMPLAINT` keyword override (2026-10-07) fires
  on the word anywhere, and `_named_service` used the same pattern, so the
  answer rule that keeps an answer on the live collection saw a named service
  and stood aside. Complaint ticket CB-2026-0031 was raised and the replacement
  was abandoned at its fourth question.
  `_LODGES_COMPLAINT` recognises a request to complain: want / like / need to
  complain, lodge / file / make / raise a complaint, "I have a complaint", "this
  is a complaint", "I am complaining". It has the same negation guards plus
  "don't want to complain". `_NAMED_SERVICE` now uses it, so a mere mention
  names no service and the answer rule returns the turn to the collection. The
  override itself is unchanged: unprompted, the bare word still opens a
  complaint, and "I want to lodge a complaint" mid-intake still does
  (conversation 26).
  **Verified:** the whole five-turn conversation replayed read-only from a fresh
  state (the thread had been reset). Before the fix, 1 run of 1 raised the
  complaint ticket. After, 3 runs of 3 stay on replacement, file the reason
  ("not good at cooking; adds too much salt"), raise no ticket and ask the next
  question. Five faults injected, five red. A first version also guarded the
  override; that guard stayed green when broken, because the answer rule already
  covers it, so it was removed.
  `selfcheck_flows.py` is **793 assertions**; `smoke_nodes.py` is **235 checks**.

- **2026-10-08** - **A helper asking for her own home leave is served, and her
  employer's number is taken.** Conversation 4551, the tester as a helper:
  "Hey I need leave for 1 month" was read as an employer (the 2026-09-18
  detection knew only "go home" / "home leave"), so she was asked "your
  helper's name" and "which country is Vaidik from"; "Singapore" was filed as
  the nationality; once she said "I am the helper" the 2026-09-18 branch sent
  her back to her employer and the next four replies improvised - "our agent
  can speak with your employer directly" (no number) and then "your employer
  needs to contact Ming Hwee". The ticket had no way to reach the employer.
  The agency chose (asked, 2026-10-08) to serve her, as passport renewal does.
  The redirect branch and its two notes are gone. Now: a first-person request
  for leave counts; `requested_by` (helper/employer) is written every home-leave
  turn and opens two gated fields, her employer's name and phone number; her
  own name fills `helper_name`; `HELPER_OWN_LEAVE_NOTE` puts every question to
  her and says why we need the employer; her closing briefing
  (`HELPER_HOME_LEAVE_BRIEFING_NOTE`) gives the lead time for her nationality,
  no fee, only her documents and "do not buy the ticket until your employer has
  confirmed". "Singapore" as a home leave's nationality is dropped and asked
  again with the reason.
  **Verified:** her conversation run 5 times through the real model on a fresh
  state: asked about herself throughout, Singapore questioned, employer's name
  and number collected, ticket complete. The first two runs asked an Indonesian
  helper for her ORIGINAL passport; the note now says which nationality needs
  the original, and 3 of 3 after ask for a copy. Eight faults injected, eight
  red (the briefing note had no check until a smoke state was added).
  **Not changed:** asked about cost after the ticket, the parked path quotes
  "$250, paid by your employer"; she said she travels in 7 days and the 2-week
  lead time was not flagged as too short.
  `selfcheck_flows.py` is **791 assertions**; `smoke_nodes.py` is **232 checks**.

- **2026-10-08** - **After the new-hire handover: a changed requirement got no
  reply, and the holding reply started asking questions.** The rest of
  conversation 4551 (before the entry below was deployed). "I need another child
  care rather than a house help so my budget for this is only 300 to 400" got
  nothing; the client wrote "Hello are you there or missed something?". Not the
  rationing rule - `_is_asking` already answers anything that is not an
  acknowledgement - but the repeat guard: the generated reply was another "a
  live agent is handling..." and was swallowed as a repeat. New information now
  gets a fixed `NOTED_REPLIES` line in that case (two wordings, vetted at
  import); an acknowledgement still gets silence. The holding instruction no
  longer asks questions of its own ("What is your child's main care routine?"
  went out on the parked hire). And "okayy" is now an acknowledgement: its two
  letters were too few for the elongation readings, so it was answered with the
  holding line (here and on 3766); `_DOUBLED_LAST` adds the reading.
  **Verified:** the five turns replayed 3 times on the rebuilt state: every
  message carrying information answered, the requirement change acknowledged
  each time, "ok" silent. Three faults injected, three red - after the first
  attempt showed the rationing change was redundant (it was reverted) and that
  the prompt line had no check.
  `selfcheck_flows.py` is **788 assertions**; `smoke_nodes.py` is **227 checks**.

- **2026-10-08** - **A new hire, tested end to end (conversation 4551): faster
  replies, an invented rest-day answer, and the talk after the handover.**
  (A) **Latency.** Read from the message timestamps and checkpoints: about 22 s
  per reply - 8 s debounce (the server `.env`, see section 7), 3-6 s of setup
  before the graph, ~7.5 s in the graph (classify ~2, search ~2, collect ~3.5),
  ~2.5 s to send. The setup's ten independent reads now run together
  (`asyncio.gather`): measured 1.3-1.6 s one by one, 0.2-0.6 s together. The
  debounce is the server's to lower.
  (B) **rest_day "no preference", never said.** Asked about rest days, he
  answered the budget question before it ("You can find someone between 500 and
  700"); the extractor filed rest_day "no preference" as well, the ticket stated
  it, and the question he had not understood was never put again. An extracted
  no-preference is now kept only if the message says something like it
  (`_SAYS_NO_PREFERENCE`); rest_day may be asked twice; and its options are
  plain words - he later asked what the "relaxation point" question meant, after
  "compensation in lieu".
  (C) **After the handover.** "What is that [relaxation point]?" got a question
  back; his "ys" got the holding line; his rest-day explanation got "Of course -
  which service can I help you with?" (`_NEW_SERVICE_REQUEST` read "I need help
  with everyday life" as a request for other work). Now: a question about what
  WE meant is explained; an answer to a question we asked (`answers_our_question`,
  which ignores the standing "anything else?" offer) is noted for the agent
  (`BLOCKED_TOPIC_DETAIL_INSTRUCTION`); and the loose "need ... help" reading
  counts only in a short bare request (`asks_for_other_work`).
  **Verified:** the budget turns replayed from the live checkpoint (no invented
  value, the rest day collected when he gives it); the post-briefing turns
  replayed twice on a rebuilt state (the conversation had been reset): the
  question explained, the detail noted, "okayy" silent, no "which service".
  Seven faults injected, seven red. The smoke rules comparison failed once on
  the clock-rollover flake and passed 2 of 2 after.
  **Not changed:** asked for "the cheapest cost", the bot still defers the
  salary to an agent; the WhatsApp Business auto-replies ("next following
  working day") are still on the agency's handset; "one set of lion" was filed
  as a pet without comment.
  `selfcheck_flows.py` is **784 assertions**; `smoke_nodes.py` is **226 checks**.

- **2026-10-08** - **A resolved request was filed again from memory, "hello" got
  a status, and the bot denied knowing a helper's nationality it held.** The
  agency's retest of the fix below, conversation 3766, read from the checkpoints
  step by step (the first reading paired each message with the previous reply
  and blamed the wrong turn).
  (A) **Duplicate tickets CB-2026-0028 and 0030.** No ticket was raised by a
  status question. "Tell me about your agency" (agency_info) and "can you tell
  me the nationality of choral" (general_question) both fell through to the
  collector on the in-flight service, which found the finished answers still in
  memory and filed them again. Nothing has ever cleared a collection: an open
  ticket parks the topic, and resolving it unparked the stale answers.
  `finished_collection` recognises them (topic completed, nothing unasked, not
  already restarted for that ticket); the router answers any turn that does not
  name or ask for the service (`asks_for_service_again`, because "okayy" came
  back intent=renewal); a real new request restarts the collection like a
  switch, dropping a helper-specific nationality, and records
  `restarted_topics` so its own questions are not mistaken for the old ones.
  The first version matched the ticket's details against memory and failed on
  3766 itself: the extractor had reworded `leave_dates` after the ticket.
  (B) **"hello" -> "Our team has completed Yoyo's home leave request".** The
  classifier called it case_enquiry. `completed_request` now ignores a
  greeting, and replayed without that, the status instruction repeated "I'm
  checking the latest update" and the repeat guard raised a ticket - so a
  greeting-only case_enquiry is answered with `greeting_back`.
  (C) **"We don't have Choral's nationality confirmed yet".** It was on
  CB-2026-0023 ("Filipino"), but `known_helpers` kept only the newest entry per
  name, CB-2026-0029, a renewal, which never asks it. Merged now, and given to
  the answering model (response_generator only; on the collector it cost the
  closing briefing its heading 2 runs of 6). Replayed: "Choral is Filipino."
  (D) **The renewal briefing deferred $695.** All ten briefing rows were
  process and timing; a separate one-row cost search adds the fee row. Not for a
  nationality we hold no fee for (section 9.28) nor a withheld service.
  **Verified:** the whole evening replayed read-only in sequence through the
  real model, each turn seeing the tickets as they stood: one ticket raised (the
  real renewal), none duplicated, every reply right; then a new renewal for
  another helper restarted, confirmed Yoyo, asked the expiry and filed once.
  Briefing alone 12 runs of 12 with $695. Eleven faults injected, eleven red.
  **Not changed:** CB-0029 was resolved one minute after it was raised, so
  "completed" at 5:48 was correct. A second request for the same service gets
  the short closing line, not the full briefing, because `briefed_services` is
  once per conversation. "okayy" after a handover still gets the holding line.
  `selfcheck_flows.py` is **778 assertions**; `smoke_nodes.py` is **222 checks**.

- **2026-10-08** - **Resolving a ticket in the dashboard wiped the bot's memory,
  and asking for an update on finished work started it again.** The agency
  resolved CB-2026-0026 (Yoyo's home leave) in the dashboard and kept testing.
  Read from the checkpoints, three separate defects:
  (A) **The dashboard closed the whole conversation.** `TicketDetailDrawer`
  set `wp_chat_conversations.status = 'resolved'` whenever any ticket was
  resolved, with CB-0023 and CB-0025 still open. A resolved conversation makes
  `conversation.get_or_create` mint a fresh LangGraph thread on the next
  message, so the thread changed at 11:04 and again at 11:06, each time losing
  everything collected. It now resolves the conversation only when no other
  ticket on it is open or in progress, and treats a failed check as "others may
  be open".
  (B) **A status question about finished work re-ran the intake.** "is there
  any update on yoyos home leave" (`case_enquiry`, `home_leave`) fell through to
  the collector, which asked the nationality again and raised **CB-2026-0027**
  for the same request. Asked again on the next fresh thread, it got "I'll check
  the latest update with our team and come back to you", which nobody would.
  `completed_topics_for_conversation` reads, per topic, the LATEST ticket on
  the conversation; a status question on a topic whose latest ticket is
  resolved/closed goes to `response_generator` with
  `COMPLETED_REQUEST_INSTRUCTION`. The bot does not know WHAT was done, only
  that it is finished, so that is all it says. It is exempt from the
  weak-retrieval handover, which would otherwise replace it with a holding line.
  (C) **CB-0027 recorded the leave reason as "not provided" though the client
  never saw the question.** It WAS written, at 11:05:14, while the client was
  still typing ("from indonasia" then "sorry from myanmar"). The webhook holds
  such a reply so the next pass answers both, and the ask had already been
  counted. `leave_reason` is asked once, so the next turn filed it unanswered
  and closed. The collector now remembers what it asked (`last_question`). If
  that question is not in the transcript, the ask is uncounted on the next
  turn; `asked_field_counts` is summed, so a -1 persists.
  **Verified:** the real status question, replayed read-only on 3766's own
  state with its real tickets, 4 runs of 4 (*"Our team has completed Yoyo's
  home leave request. If anything is still outstanding or has changed, please
  tell me what it is and I'll pass it on."*), with no ticket and no write. Seven
  new checks; five faults injected, five red. The dashboard builds.
  **Noticed, NOT changed:**
  - "hey my worker want to go home" while Yoyo's ticket was open got the
    holding line about Yoyo, but it may be a different helper. That is the
    parked-topic shape of §9.10.
  - The away message at 4:31 PM is the WhatsApp Business setting (§9 waiting
    list).
  - The smoke suite's defaults-vs-table comparison can show "N states differ"
    when the clock's minute rolls over between its two passes. Seen once, then
    3 of 3 clean.

- **2026-10-08** - **An existing client is welcomed back and asked to CONFIRM
  their helper; home leave asks the reason.** The agency, after the home-leave
  test above: *"if user is existing ... it should firstly greet welcome back
  ... it should firstly check that the employer have the helper before then
  bot should confirm like by asking by name - you want home leave service for
  this employee or someone else ... also in home leave bot not asking for the
  reason for the leave"*. Two choices were theirs and were asked: welcome back
  only after a break (6 h), and the confirmation on every helper service.
  (A) **Known helpers.** `contact.get_placement_helpers` (every live placement
  naming a candidate, not just exactly one) and `ticket.helpers_on_conversation`
  (helpers named on this number's earlier tickets), merged in the webhook
  (placements first, deduped, three at most) as `known_helpers`. Read live:
  `placements` has **0 rows** today, so the tickets are what makes this work.
  (B) **Confirmed, not assumed.** On `HELPER_CONFIRM_SERVICES` the first
  helper_name ask is *"Is this home leave for yoyo, thrity degree or choral, or
  for another helper?"*. The note requires the "another helper" ending, which
  run 1 of 2 dropped before that line was added; after it, 3 of 3.
  `confirmed_helper` reads the reply in this order:
  - a known name in the reply wins;
  - then the extractor's value, if it IS a known name;
  - an unknown name is the other helper ("it is for maria" must not confirm
    Yoyo);
  - a lone yes counts only when one helper was offered.

  The confirmed helper's name goes OVER the extractor's value (which may be
  "yes") and her nationality UNDER the client's own words. A single placed
  helper is no longer silently filled on these services.
  (C) **Welcome back** for `existing_client` (on file, placed, a lead, an
  earlier ticket, or a known helper) when `hours_since_last_message` >= 6, on
  the opening turn. `RETURNING_HIRED_NOTE` carries the "never ask if they hired
  before" half only for a placement client. And a client whose message already
  says what they want is not asked "follow-up or something new?".
  (D) **`leave_reason`** on home leave, asked once, after the dates, with a
  `_COLLECTION_PURPOSE` line now that it is five questions.
  **Verified:** replayed read-only through the real model on 3766 with its real
  known helpers and a 10-hour gap:
  - "Welcome back, VD", the overview, then the confirmation;
  - "for thrity degree" fills her name AND Indonesian (from her ticket);
  - the dates, then *"is this her regular home leave or is she travelling
    because of a family matter?"*;
  - the Indonesian closing with $250, and "I'm sorry to hear that her father is
    unwell".

  Eight smoke states; six faults injected, six red.
  **Noticed, NOT changed:** `helper_from_us` still says "placed by us" off a
  single placement before the client confirms which helper. It cannot fire
  while `placements` is empty.
  `smoke_nodes.py` is **216 checks**; `selfcheck_flows.py` is 758.

- **2026-10-08** - **A home leave for one helper was answered with another
  helper's name and nationality.** Conversation 3766: a passport renewal for
  "thrity degree" (Indonesian), then *"i want to know about home leave service
  because my helper want to home"*.
  - The overview quoted the Indonesian route ($250, about 2 weeks).
  - "yoyo" was answered *"when is thrity degree planning to travel"*.
  - The closing briefing used the Indonesian route for a helper whose
    nationality nobody had asked.

  Read from the checkpoint, three causes:
  (A) **`nationality` is portable across a service switch**, right for a
  hiring client (2026-09-02) and wrong where it is ONE helper's. It is now
  dropped on a switch into or out of `passport_renewal`/`home_leave`
  (`nationality_carries`). Asking costs one question; the wrong route is the
  wrong price, the wrong lead time and the wrong documents (a Filipino home
  leave needs her ORIGINAL passport).
  (B) **`rag_retriever` runs before that reset**, so its nationality filter and
  `_known_nationality` still saw "Indonesian". `nationality_for_turn` is now
  the one reader for both nodes.
  (C) **The extractor got the full history on every turn after the switch.** Only
  the switch turn was blanked (the 2026-09 "Mui Hui" fix), so on "yoyo" it found
  "my helper name is thrity degree" and filed that. `collected_since`, the
  client's first line on the switch turn, persisted like `collected_service`,
  cuts the extractor's history to the current request. If the marker is not in
  view, the old request is out of the window anyway, so the whole history goes.
  (D) **And my own 2026-10-07 overview change cleared the route note.** Even
  with retrieval unfiltered (Filipino and Indonesian rows both in), the overview
  wrote "For an Indonesian helper", because the passport renewal was a few
  messages up. `OVERVIEW_ROUTE_NOTE` brings the rule back in the overview's own
  words: every route labelled, never a nationality from earlier in the
  conversation.
  **Verified:** the four turns replayed read-only from the checkpoint saved
  before them, twice.
  - The overview gives Filipino 4 weeks/$400 and Indonesian 2 weeks/$250,
    labelled.
  - "yoyo" is filed as yoyo, and the nationality is asked.
  - After "philippines" the closing uses the Filipino route: 4 weeks, original
    passport, itinerary.

  Eleven assertions; five faults injected, five red. One of the five was added
  after the first pass: the cut was asserted as a function and not as CALLED.
  **Noticed, NOT changed:** that Filipino closing briefing says "our agent will
  confirm the exact fee" although $400 is held - the §9.27 shape on home leave.
  `selfcheck_flows.py` is **758 assertions**.

- **2026-10-08** - **A dead pooled database connection silenced the bot on a
  greeting.** Conversation 3766: idle from 09:38 to 10:06 UTC, then "hey there"
  went unanswered twice. The server log: the checkpoint read
  (`aget_tuple`) got a pooled connection the database had already terminated
  ("terminating connection due to administrator command"). The graph raised,
  `_fail_over_to_human` set `human_active`, and the second message was dropped as
  "still with a human". Not reproducible from the saved state alone: the same
  turn replayed fine, which is what pointed at infrastructure.
  The checkpoint pool now has `check=AsyncConnectionPool.check_connection`. Each
  checkout runs a `SELECT 1`, and a dead connection is replaced instead of
  handed out.
  **Reproduced, not reasoned:** `pg_terminate_backend` on a pooled connection
  gives the server's exact error without the check and a normal query with it.
  The bot's own `_build_checkpointer()` pool reads the 3766 checkpoint after the
  kill, and fails again with the check removed. (Cutting the socket client-side
  was tried first and is not a faithful test: psycopg never marks that
  connection BAD.) The pool's own discard log fired AFTER the failure, which is
  why the default pool did not save the turn. `selfcheck_flows.py` is **747
  assertions**.
  **Not changed:** a connection dying in the MIDDLE of a turn still fails over.
  Retrying a turn is unsafe once a node has written (a ticket, a lead).

- **2026-10-08** - **The portal inbox shows the ticket's salesperson, and the bot
  never takes a chat off someone the portal team assigned.** The second half of
  the round-robin change below, finishing §9.1.
  (A) **The link lives in our own table.** The bot assigns a PROFILE; the portal
  shows a PORTAL USER. The portal's `wp_chat_users.profile_id` was built for that
  link and is empty on all 16 rows. Filling it would have meant writing to their
  table, and adding a column would have altered it, which is worse: their
  migration tooling could drop it. `cb_agent_portal_users` (`assignment_002`)
  links each active salesperson to the portal login with the same email: Dan #8,
  Geraldine #3, Shirley #5. It has foreign keys to their tables with ON DELETE
  CASCADE on our side only, and RLS on. `map_to_portal_user` reads it first and
  `wp_chat_users.profile_id` only as a fallback. Admins are deliberately not
  linked.
  Checked on the live database before deciding: no trigger, function, view or
  policy reads `wp_chat_users.profile_id`, and portal login does not use it. The
  portal app's own source is not in this repo.
  (B) **The ordinary ticket path never set an owner at all.** Only `to_human`
  (the bot-failure path) wrote `assigned_user_id`; `log_escalation`, which every
  ticket goes through, did not. So even a perfect mapping would have changed
  nothing in the inbox. Both now call `claim_portal_owner`.
  (C) **...and `to_human` set it UNCONDITIONALLY**, so with any mapping it would
  have moved a hand-assigned chat to whoever the round robin picked. 213
  conversations already have a portal owner, and the portal team assigns by hand
  ("How come Gurdeep and I (Geraldine) have the same lead?", 2026-10-08).
  `claim_portal_owner` only fills an empty owner: the IS NULL is a filter on the
  PATCH itself, so a person assigning the chat at the same moment cannot be
  overwritten either. `assignment_rule` on the conversation moves with it.
  (D) **The portal's owner decides the ticket.** `resolve_agent` reads the chat's
  portal owner after the employer's salesperson and before the earlier-ticket
  rule and the round robin. An owner with no linked profile (an admin, Gurdeep)
  does not block the round robin, and stays the owner in the inbox.
  **Verified:** `assignment_002` dry-run then applied twice, with no change on
  the second run. Both directions resolve with the real client. The real client
  builds `PATCH ... assigned_user_id=is.null` with `return=representation`. Ten
  new assertions against a fake database; four faults injected (overwrite
  allowed, portal owner ignored, ticket path claiming nothing, `to_human`
  overwriting again), four red. `selfcheck_flows.py` is **746 assertions**.

- **2026-10-08** - **Tickets get an owner: the round robin is every active
  salesperson.** The agency's rule: all salespeople in `profiles` take leads and
  complaints in turn, and one salesperson handles one client's whole conversation.
  `cb_round_robin_state` had been EMPTY since launch, so `cb_get_next_agent()`
  returned nothing and 7 of 8 chatbot tickets were unassigned (only the assault
  ticket, which goes to the admin, had an owner). No code change: the stickiness
  half already exists (`assignment._conversation_agent`, fed `conversation_id` by
  `ticket_creator`).
  `scripts/sql/assignment_001_round_robin_sales.sql` is a re-runnable SYNC rather
  than a seed:
  - an active sales profile with no row gets one;
  - a row whose profile stopped being an active salesperson is switched off, never
    deleted;
  - it refuses to commit an empty rotation;
  - the tenant is read from branch `CT`, so no tenant id sits in this public repo.

  The table has no unique constraint on (tenant, profile), so the insert uses
  NOT EXISTS rather than `ON CONFLICT`.
  Dry-run on production in a rolled-back transaction, then applied: Dan,
  Geraldine, Shirley, sort order 1-3, next agent Dan. A second run changed
  nothing. **Re-run it whenever the sales team changes.**
  The portal half is still open: §9.1.

- **2026-10-08** - **kb-admin: Thomas (Ming Hwee) is an approver, and the docs now
  say editing is ON in production.**
  (A) **`scripts/sql/kb_admin_users_thomas.sql`** adds one `cb_kb_admin_users` row:
  his Supabase Auth id, `approver`, active. It finds the account by id (the email
  is kept out of this public repo), refuses unless that id is one `@minghwee.com`
  auth account with no access row yet, and touches no other row. Applied on the
  user's go-word via `apply_sql.py --expect-ref qizcnyuzgylzoyfvymfo`. Before it,
  a read-only check: the id matched the email, there was no row, and the three
  Growwstacks rows were Vaidik viewer, Mahin approver, Ratna editor. After it the
  same read shows his row as an active approver and the three others unchanged.
  Rollback: `rollback/rollback_kb_admin_users_thomas.sql` sets `active = false` on
  his row only.
  (B) **Correction: kb-admin on Vercel production is not read-only.** The three
  editor env vars have been set since 2026-09-30, and Mahin published a Q&A that
  day and published and retired a document on 2026-10-05 through the live site.
  Several entries said otherwise (the repo map, 2026-09-30 (E), and session 3
  (F)); the map now states it, and the two log lines carry a correction note.

- **2026-10-08** - **The direct-hire overview left out "what if she fails the
  medical", which the agency had asked for by name.** Read from the live
  checkpoint after the 2026-10-07 deploy (conversation 3766): the enquiry
  routed and answered correctly, but the medical row was not among the 12
  retrieved.
  (A) **The first fix (3046c2a, count 12 -> 14) was built on a wrong
  measurement and did nothing.** The row was read as ranking 13th. Measured
  properly, it ranks **21st** (0.369). The two extra rows were documents rows,
  and the retest still left the medical out. That fix shipped unmeasured
  because the probe ran from the scratchpad: `APP_ENV_FILE` is relative to
  the working directory, so the settings came from somewhere else, and the
  embedding key read as 401. **Run probes from the repo root.** The count is
  back to 12.
  (B) **Adding the medical to the shared query was measured and rejected.** It
  brings the row in for direct hire but drops the in-Singapore timeline row
  there. Across the other overview services it swaps the transfer fees and
  the home-leave and passport timelines for generic six-monthly-medical rows.
  (C) **`ENQUIRY_OVERVIEW_EXTRA_QUERIES`**: per service, a question the agency
  named, searched on its own with the same filters. Its best row is added to
  the set if not already there. Only `direct_hiring` has an entry, so every
  other service's retrieval is byte-for-byte unchanged. Replayed 3 runs of 3
  through the real graph: the row is in the records every time, and every
  reply addresses the medical, two stating the application does not go ahead
  and one deferring it to our agent.
  The self-check now runs `rag_retriever` itself with the search stubbed.
  Switching the extra search off makes it fail.
  `selfcheck_flows.py` is **736 assertions**; `smoke_nodes.py` is 208 checks.

- **2026-10-07** - **Conversation 26: a direct-hire enquiry answered with our own
  intake questions, and a complaint that went nowhere.** The agency's two screenshots,
  both from the same thread (Thomas, a real client whose agents had been messaging him
  all week). Both read from the live checkpoint before anything was changed, and both
  reproduced through the real graph.
  (A) **Claire never introduced herself, because our team's messages were hers.**
  `format_history` rendered every outbound line "You:", agents included, so a thread
  full of "Good afternoon Thomas, require to submit MOM application" read as a
  conversation Claire was already in, and every first-contact test (`not history`)
  said no. Agent lines are "Agent:" now, `guards.claire_has_spoken` is the one test,
  and the prompt says who those lines are from. The stage line has a new branch for
  "our team has spoken and you have not".
  (B) **The direct-hire answer was the intake, presented as the process.** "Hi I will
  like to find out more about direct hire process and costs" was classified
  `fee_enquiry` (or, on a re-run, `process_question`). Two causes stacked: "costs"
  matched `_MONEY_TALK` and DROPPED the service filter, and the query was tagged
  "(cost of direct hiring)" - so the six-step row, all three timeline rows and the
  bond row never came back, and a no-agency comparison row ("With direct hire you
  handle the Work Permit application, insurance, security bond... yourself") did. The
  reply listed "Share the helper's full name..." as step 1 and "You will handle or
  arrange the Work Permit application" as step 6, said the timing "depends on the
  case", and asked nothing. On the `process_question` labelling the collector skipped
  the answer entirely.
  (C) **`enquiry_overview_due`**: an employer opening a service by asking how it works
  or to know more about it gets it answered in full before the first question - the
  agency's list: timeline, eligibility, government and third-party costs kept apart
  from our fee, contract/replacement/refund terms and the medical, then a follow-up.
  Read by the router (to the collector even when called a fee turn), the retriever
  (`ENQUIRY_OVERVIEW_QUERY`, filter kept, 12 rows, never widened) and the collector
  (`ENQUIRY_OVERVIEW_NOTE`, stepped, which replaces the short-answer, purpose and
  route notes). The closing question is moved onto its own line in code: asked for in
  the note and ignored 2 runs of 2.
  (D) **Knowledge base**: four direct-hire rows (government and third-party costs,
  who can hire, failing the medical, contract/replacement/refund terms) - every fact
  already elsewhere in the KB, refiled where a direct-hire search reaches it, and NO
  replacement or refund policy stated, because we hold none (§9 waiting list). Two
  corrections: the no-agency comparison row now says our direct-hire service does
  those things, and "What is the process for a direct hire?" describes the process and
  the two timelines instead of our intake questions. Verified first by merging them
  into the real search in the replay (TEST has no service-role key), then **loaded to
  production the same day**: every column of all rows exported before and after
  (`Minghwee_backups/kb_export_PRODUCTION_2026-10-07_{before,after}_dh.json`) - 405 ->
  409, the four rows added, the two corrected in answer/content/embedding/updated_at
  only, nothing else; a second loader run changed 0. The enquiry replayed on the live
  search alone retrieves all four.
  (E) **A complaint is its own flow** (`ticket.COMPLAINT`). Live, the model kept the
  direct-hire intake ("the client only greets and announces a complaint... the active
  direct-hiring service remains in progress"), the reply came from clause 10.1 of the
  Service Agreement ("share your complaint in writing"), promised "a live agent will
  pick it up shortly" with no ticket raised, and offered "anything else?". Re-run, the
  client's description of the complaint was then answered with "which country is
  Rowena from?". Now: a keyword override like the missing-helper one, a hold while it
  is being taken down, three fields (name from our records, case or helper details,
  what happened), the opening and closing in the agency's own words from
  `app/graph/complaint.py` - sorry, what we need, "a senior team member will contact
  you within one working day", "for urgent matters, you can call us on 6534 2277" -
  and the closing carries the ticket reference, which `ticket_creator` writes in once
  the row exists. High priority, never merged, filed under `dispute_salary` with the
  true key in `captured_info`.
  (F) **Verified.** Both screenshot turns replayed against production data, read-only:
  the enquiry now opens "Hi Thomas, I'm Claire, Ming Hwee's AI assistant", gives 2 to
  3 / 4 to 6 weeks labelled, six real steps, the levy/bond/insurance/medical apart from
  our fee, who can hire, the terms deferred honestly, and a question. The complaint
  matches the agency's example. A transfer enquiry from the same thread labels each
  nationality's fee (3 runs of 3, every figure checked against its row). Controls
  unchanged: a plain "I want to hire a helper" goes straight to the intake, a bare
  price question gets the bare price, and "no complaints" is not one. Eleven faults
  injected, eleven red. `smoke_nodes.py` gained a `ticket_creator` runner.
  **Noticed and NOT changed:** the extractor reads the agents' lines too, so "Thomas"
  from "Good afternoon Thomas" fills `full_name`, and once `update_channel` came back
  "WhatsApp" from nothing the client said. Both are pre-existing behaviour, and both
  were harmless here.
  `selfcheck_flows.py` is **733 assertions**; `smoke_nodes.py` is **208 checks**.

- **2026-10-05** - **kb-admin login: show/hide password toggle.** UI only;
  sign-in itself is unchanged (same field name, autocomplete, action).
  An eye button inside the right edge of the password field
  (`app/login/LoginForm.tsx`) switches it between `password` and `text`. It is
  a `type="button"`, so it never submits, with `aria-pressed` and the labels
  "Show password" / "Hide password". The field starts hidden and is hidden again
  after every sign-in attempt. The icons are inline SVG, with no new dependency.
  **Verified:** 5 new selfcheck checks, 5 injected faults all red, and
  `npm run build` passes.

- **2026-10-05** - **kb-admin speed: Vercel region icn1, parallel queries,
  loading states.** Code only; no database change, nothing written.
  (A) **The cause was the region.** The functions ran in iad1 (Washington)
  while the database pooler and Supabase Auth are in Seoul, so every round trip
  was about 0.19 s. A page made 7-10 of them: Supabase Auth, the access row,
  then the page's queries. Each query costs 3 round trips (BEGIN READ ONLY,
  the query, COMMIT). The project's Function Region is now **icn1**, set in
  Vercel's settings; the login page's `X-Vercel-Id` reads `bom1::icn1`.
  (B) **`requireViewerWith(load)`** (`lib/auth.ts`) starts a page's queries at
  the same moment as the sign-in check. The data is returned only after
  `requireViewer()` has confirmed access. A refused request redirects first,
  and its query error is swallowed. Six pages use it: Knowledge base, Browse,
  entry detail, Pending, Activity and document history.
  - **Browse** reads the filter lists and the entries together, re-reading only
    if a filter in the URL names a value that does not exist (as before, it is
    ignored).
  - **Entry detail** reads the entry, its draft and (history tab) its versions
    together. The id guards mean a bad id is still a 404.
  - **Document history** reads its versions by source name (`batchesOfSource`)
    in the same round, not after the document lookup.
  (C) The pool's `idle_timeout` is **300 s** (was 20), so a reader's pause no
  longer costs a fresh TLS and login handshake.
  (D) **`loading.tsx`** for the main routes (`components/LoadingPage.tsx`): the
  same sidebar frame, title and placeholder blocks. It holds no session data,
  no viewer and no query.
  (E) Sign-in and the nav already went straight to `/documents`; nothing links
  `/`. **Not done (#2a, for later):** `default_transaction_read_only` on
  `kb_admin_reader`, which would make each query one round trip instead of
  three - a database change.
  **Verified:** selfcheck all pass, with 8 new checks; 7 injected faults, 7 red;
  `npm run build` passes.

- **2026-10-05** - **kb-admin small fix pass (UI and chunker only).** No SQL
  behaviour changed, nothing was written to any database, and the bot is
  untouched.
  (A) **Namespace "Usual for the service" is a fixed map**
  (`lib/documents.ts` `USUAL_NAMESPACE`):
  - general → `services_general`;
  - new hiring, direct hire, transfer and replacement → `hiring_process`;
  - fee enquiry → `fees`;
  - salary enquiry and both disputes → `mdw_rights`;
  - renewal, passport renewal and home leave → `mom_regulations`;
  - anything else → `services_general`.

  The database default was "most rows of the service", and the loader stamps
  every row it inserts with one sample row's namespace (all 134 Service Notes
  rows are `mom_regulations`). So General came out as `mom_regulations`, and
  the rule first asked for would have too. The form shows the resolved value.
  Prepare sends it explicitly for each chunk, from that chunk's own service.
  It is a label only: `RAG_NAMESPACE` is unset.
  (B) **A document with one heading** uses it as every chunk's
  `section_heading`, text before it included. A Markdown heading is now read
  when indented by up to three spaces, when written `#Title` with no space, or
  as a bare `#`, so no `#` marker is left in a chunk. `#1 priority` stays text.
  Word's Title style is mapped to a heading. On all seven source documents and
  the test document the chunker's output is byte-identical to before (none of
  the .docx files uses the Title style).
  (C) **Highlighting** takes the currency as part of the figure (S$, SGD, $,
  RM, Rp, PHP, ₱) and no longer takes a trailing comma. Display only: the
  database numbers helper and `figures_present` are unchanged.
  (D) **Every count goes through `lib/plural.ts`.** "1 chunks switched off"
  came from the Retired, Restored, Prepared and Activity texts. The self-check
  fails on a count written before a fixed plural noun.
  (E) **007's messages and header say it checks the Phase 2 functions only.**
  It cannot see column-level grants; **012 is the full check**. Wording only,
  every check unchanged, and it was not re-run anywhere.
  **Verified:** 12 new self-check assertions, each turned red by its own
  injected fault (12/12); selfcheck all pass; `npm run build` passes.

- **2026-10-05** - **kb-admin Phase 3 scope B, session 4: 009-014 applied to
  production.** Applied on the user's go-word, each via
  `apply_sql.py --expect-ref qizcnyuzgylzoyfvymfo`. No document has been uploaded
  or published on production, and no existing row was touched. The bot reads none
  of the new tables.
  (A) **Order: 009, 010, 011, 013, 014, then 012.** 012 asserts that the editor
  executes exactly 16 functions, including `kb_admin_match_live`, which only 014
  creates. Run fourth, it would fail by construction. It writes nothing (it ends
  in ROLLBACK), so running it last loses nothing. **Anyone rebuilding a database
  from these files: run 012 after 014.**
  (B) **Pre-check, read-only:**
  - 007 10/10.
  - 404 rows, 0 from `Ming Hwee KB Admin`.
  - None of the 009-014 objects existed.
  - Export of every column of all 404 rows, identical to the 2026-10-01
    after-008 export.
  (C) **During the apply:**
  - Every file's own checks passed: 009 2/2, 010, 011, 013 (42 probes), 014,
    and 012 7/7 (16 editor functions).
  - 007 was 10/10 after every file.
  (D) **After the apply:**
  - `kb_admin_match_live` matched `cb_match_knowledge_base_updated` row for row
    and score for score on 10 query/filter sets. Eight of them used a pool-wide
    match_count, so every row floor was exercised. This ran in a READ ONLY
    transaction, and the audit count was unchanged.
  - A second full-column export of all 404 rows: **0 differences**, including
    `updated_at` and `embedding`.
  - The four document tables are empty apart from the 42 probes.
  Exports are in `Minghwee_backups/`, `*_before009.json` and `*_after014.json`.
  (E) **Vercel is unchanged by the apply.** The document UI reaches production
  when main is pushed.

- **2026-10-05** - **kb-admin Phase 3 scope B, session 3: the document UI, and 014.
  TEST only; production and Vercel untouched.**
  (A) **`kb_admin_014`** (agreed mid-session, TEST only), for two gaps found while
  building:
  - **No kb-admin login could run the bot's live search**: neither may read
    `embedding`. `kb_admin_match_live` is that search, read-only, owned by
    `kb_admin_doc_owner`, executable by `kb_admin_editor`. Proved identical to
    `cb_match_knowledge_base_updated` on 10 query and filter sets over the whole
    pool, so every row floor is exercised.
  - **Publishing over an imported document left its rows unrestorable**: they
    were in no batch. Publish now first records them as a superseded
    `is_baseline` batch.
    - To fit, the staged-chunk length CHECK exempts baseline chunks (imported
      rows run to 5,512 characters), and one INSERT policy admits them.
    - The publish body is 011's verbatim plus that one call; its result and
      audit entry gain `baseline_batch_id`. Restore is unchanged.
  - Behaviour test (rolled back): **25/25**. Five injected faults, five red.
  - The rollback dry-run puts 011's publish back byte-identical, and refuses
    while a baseline exists. 012 now expects 16 editor functions; 012 is 7/7
    and 007 is 10/10.
  (B) **UI**: Knowledge base (latest version, Upload / Replace / History /
  Retire), Upload (preview, then prepare), the batch page (edit a chunk,
  discard, publish), the impact check, history (restore, retire), and Pending
  and Activity. `lib/write.ts` WRITE_FUNCTIONS is 16.
  - **The preview saves and embeds nothing.** It warns about:
    - lost facts, and stale facts brought back (both from `lib/facts.ts`);
    - staff wording;
    - Q&A entries left alone;
    - an imported document being re-split.
  - **Prepare** sends the file again; the server chunks it again and refuses if
    the choices no longer match. Chunks are embedded as heading + newline +
    content, in batches of 64.
  - **The impact check** embeds the probes once per process. It compares top-5
    lists (fetch 10, then the bot's filter and rerank) and flags rows entering
    and leaving, best scores under 0.40, and new rows carrying figures.
  (C) **Found while testing.** postgres.js serialises a bound value by its
  database type. A JSON string sent as `jsonb` was encoded a second time, and a
  hex string sent as `bytea` would have stored the hex *text* as the file. Now
  a Buffer and real arrays are sent; stored files are verified byte-for-byte
  against disk.
  (D) **Limits.**
  - Next 14's `serverActions.bodySizeLimit` (4.5mb) covers form fields, not file
    parts, so a 5 MB file reached the action. Its own 4 MB check refused it; on
    Vercel the platform's ~4.5 MB limit is in front.
  - `maxDuration = 300` is set on the upload and impact pages.
  - Retire needs a kb-admin document row, so a source never uploaded through
    kb-admin cannot be retired from the UI.
  (E) **Verified on TEST**, in a real browser (Playwright, throwaway accounts,
  removed afterwards):
  - **Full test-document flow:** upload, preview, prepare, edit, impact check,
    publish, retire, restore. The bot's own search then ranks the test
    document first.
  - **Checklist replaced:** 13 chunks published, 10 imported chunks switched
    off, then the baseline restored.
  - **Refusals:** viewer, editor, internal and reserved names, a 4 MB+ file and
    a PDF, all in the UI and again by calling the actions directly with real
    sessions.
  - **HTTP suites:** 28, 73 and 13 checks.
  - **Full-column diff of the live table:**
    - 16 rows added: the test document's 3, live; and the replacement's 13,
      switched off.
    - 10 rows changed: the Checklist's imported rows, in `metadata` (managed_by
      loader to ui, plus restored_by_batch) and `updated_at` only.
    - No external_* audit row.
  - **Selfcheck:** all pass; ten injected faults, ten red.
  - **Rerank parity:** exact on 5,000 cases; two injected faults break it.
  The stale-facts warning flagged the Checklist source's old WhatsApp number,
  which the live rows had already corrected.
  (F) **Where scope B stands after sessions 1-3, in one place.**
  - **SQL:** `kb_admin_009`-`014` (+ a rollback file each), **applied to TEST
    only**. Production has 001-008 and none of 009-014. Applying them needs an
    explicit go-word, the same pre-check/export/re-export routine as 008, and
    Vercel's editor env vars stay unset until then. *(Wrong when written: the
    editor env vars had been set on Vercel since 2026-09-30 - see 2026-10-08.)*
  - **Sixteen editor functions** (`kb-admin/lib/access.ts` `WRITE_FUNCTIONS`):
    - the six Q&A ones (004, 008);
    - the nine from 011: doc upload, stage, edit_chunk, mark_checked, publish,
      restore, discard and retire, plus `kb_admin_match_with_batch`;
    - `kb_admin_match_live` from 014.
    012 and the selfcheck both assert exactly this list.
  - **Baseline-batch rule (014):** the first publish over a source with live
    rows that belong to no batch (the imported originals) records them first as
    a superseded `is_baseline` batch. Same ids, text and vectors. That is what
    lets `kb_admin_doc_restore` switch them back on.
  - **Embedding method:** every chunk is embedded as
    `section_heading + "\n" + content` (`lib/documents.ts` `embeddingText`).
    It is checked against the canary model before staging.
  - **Chunker and facts check:** `lib/chunker.ts` (session 2, above) and
    `lib/facts.ts`. The preview shows lost facts (in live, missing from the
    upload) and stale facts (in the upload, corrected out of live) side by side.
  - **Decision: the six original source documents are NOT re-uploaded until
    their files are corrected.** They are:
    - `minghwee FAQs and Overview.md`
    - `27-helper-rights-simple-english.md`
    - `BEHAVIOUR CODE FOR DOMESTIC HELPERS.docx`
    - `MOM_MDW_Eligibility_Hiring_Guide.docx`
    - `MingHwee Hiring Pipelines Brief.docx`
    - `Ming_Hwee_Client_Service_Agreement_SOURCE.docx`

    The files predate the live corrections (S$570, the old transfer spans, the
    old WhatsApp number, the retired Form A fees, the staff pipeline wording of
    §9.25). Uploading them as they are would publish those back. The Checklist
    was replaced only as a test and restored to its imported baseline. Whoever
    does this later: fix the file first, then upload it and expect the preview
    to show zero stale facts.
  - The browser, HTTP and account test scripts are kept outside the repo, in
    `Minghwee_backups/kb-admin-handover/test-scripts/` (with a README).

- **2026-10-05** - **kb-admin Phase 3 scope B, session 2: the document chunker and
  the lost-facts check. Code only; nothing calls them yet, and no database row,
  SQL file or production setting changed.**
  (A) **`kb-admin/lib/chunker.ts`** (mammoth for .docx; .md; .txt; never PDF).
  Passages are at most 1,200 characters and tables at most 3,000, the bot's own
  limits. `[cite:N]` markers are removed. A table is written in the import's
  "column: value | column: value" format.
  - `section_heading` is "parent — nearest", two levels only, and never the
    document title.
  - Consecutive small sections under one parent are packed into one chunk headed
    by the parent, each keeping its own heading as its first line.
  - A short question paragraph stays with its answer.
  - Four of the five .docx sources use no heading styles, so a short all-bold
    line, or a one-cell box, counts as a heading.
  (B) **`kb-admin/lib/facts.ts` `findLostFacts`** lists every phone number,
  amount, time span, percentage and number that the live rows state and the new
  chunks do not. Equivalent forms are compared as one ("1 to 2 weeks" =
  "1-2 weeks", "S$650" = "$650").
  **Why it exists:** the source files predate the live corrections. Re-uploaded
  as they are, the FAQ file would bring back S$570, "2-3 weeks" and "6-8 weeks",
  and the helper-rights file the old WhatsApp number. Run against TEST, it
  catches all of those.
  (C) **Embedding parity.** The import's document-chunk vectors cannot be
  reproduced from their stored text by any concatenation (cosine 0.79-0.98).
  The method is proven, because the canary and two calibration rows score 1.0.
  The import embedded Q&A rows as `question + ' ' + answer`. There is therefore
  no convention to preserve. On the Checklist, heading + `\n` + content and
  content alone retrieve the same probes, with heading + content marginally
  ahead.
  (D) **Read-only TEST scripts:** `scripts/check_embedding_parity.mjs`,
  `verify_chunker.mjs` (chunk counts, row-by-row comparison, lost facts) and
  `compare_embedding_methods.mjs`. They share `kb_test_readonly.mjs`: the TEST
  ref is required, the production ref is refused, and everything runs in
  BEGIN READ ONLY.
  `npm run selfcheck` gains the chunker and lost-facts checks; three injected
  faults all went red.

- **2026-10-01** - **kb-admin Phase 3 scope B, session 1: the database layer for
  document upload. SQL only, on TEST only; production waits on a go-word.** No bot
  code and no kb-admin code changed. The bot reads none of the new tables.
  (A) **`kb_admin_009`**: `cb_kb_documents`, `cb_kb_batches`, `cb_kb_staged_chunks`,
  `cb_kb_probe_questions`. RLS on; nothing for anon / authenticated / service_role;
  `kb_admin_reader` reads every column except `file_bytes` and `embedding`. A
  passage is at most 1200 characters and a table 3000 - the bot's own
  `rag_max_chunk_chars` / `rag_max_table_chars`. At most one staged and one
  published batch per document. The audit CHECK gains seven document actions.
  (B) **`kb_admin_010`**: `kb_admin_doc_owner`, NOLOGIN. On the live table it
  holds 15 INSERT columns and 2 UPDATE columns (`is_active`, `metadata`), under
  three RLS policies. `kb_admin_fn_owner` is unchanged; the new role gets EXECUTE
  on four of its helpers (require_actor, refuse_nric, check_routing, numbers), so
  the NRIC pattern and the role rule keep one definition.
  (C) **`kb_admin_011`**: upload, stage, edit_chunk, mark_checked, publish,
  restore, discard, retire, and `kb_admin_match_with_batch`. The last is read-only
  and returns what the bot's search would return if the batch were published.
  `kb_admin_editor` now executes 15 functions.
  (D) **Departures from the brief, agreed before writing:**
  - `passage` is published as `document_chunk`, since the live CHECK has no
    `passage`.
  - The owner may switch off imported (`managed_by: loader`) document chunks,
    not only `ui` ones. All 270 imported chunks are `loader`, so the first upload
    of an imported document could otherwise never retire its old version.
  - A ninth function, `kb_admin_doc_mark_checked`, records the impact check.
    Nothing else could, without making the simulation write.
  - `source_name` is the exact live `source_document` string (the imported rows
    use file names), plus an optional `display_label`.

  Smaller ones:
  - stage and edit take `p_model_name`, and staged chunks store `model_name`;
  - no `cb_kb_entry_versions` grant, since no document function writes one;
  - publish gives each live row its staged chunk's id, so restore needs no
    lookup;
  - 012 ends in ROLLBACK rather than READ ONLY, because its CHECK and
    invisibility tests need real rows.
  (E) **Verified on TEST**:
  - 009-013 applied, each file's own checks PASS; 012 passes 7/7.
  - 007 is still 10/10, and 013 is idempotent (42 probes).
  - Every column of all 403 live rows is unchanged, and audit/version counts are
    unchanged.
  - Behaviour test, one transaction ending in ROLLBACK, on a real imported
    source: **76/76**. Covered: every refusal code; upload, stage, simulate,
    check, edit, publish, a second version, restore, discard and retire; a mixed
    source (the FAQs document) whose Q&A pairs stay byte-identical; and direct
    writes as the owner, refused by RLS.
  - Eight injected faults: seven red. The eighth stays green by design, because
    the second lock (RLS) holds; removing both locks is caught.
  - Rollbacks 012 -> 009 dry-run in one rolled-back transaction, and 009's
    refusal proved with a document present.

- **2026-10-01** - **kb-admin Phase 3 scope A: add a new Q&A entry. On TEST and,
  since the same day, production.** No bot code changes: the bot still reads only
  active rows with an embedding.
  (A) **`scripts/sql/kb_admin_008_create_entry.sql`**: a sixth SECURITY DEFINER
  function, `kb_admin_create_entry`, owned by `kb_admin_fn_owner` and executable
  by `kb_admin_editor`. Same rules as 004: an editor or approver, an NRIC/FIN
  refused, 1200 characters, routing checked. It also widens the audit CHECK with
  `entry_created`. Rollback: `rollback/rollback_kb_admin_008_create_entry.sql`.
  It refuses while any `Ming Hwee KB Admin` row or `entry_created` audit row
  exists. Verified on TEST: it refused, because one entry exists there.
  (B) **Two departures from the brief, both forced by the unchanged
  `kb_admin_publish`.** A lone version-1 draft cannot be published: publish needs
  a `published` version to base the draft on. And a live row that already held
  the text would publish with "wording unchanged", keeping a NULL vector the bot
  can never retrieve. So the row starts empty and switched off, version 1 is its
  baseline, and version 2 is the draft. `cb_kb_entry_versions` has no
  `is_draft`/`published_at`/`published_by` columns; a draft is `status='draft'`.
  `namespace`, `page_or_section`, `rag_score_floor` and `source_document` are
  columns, not metadata keys. Metadata carries the import's real six:
  `managed_by`, `keywords`, `priority`, `figures_present`, `table_column`,
  `date_valid_from`. `rag_score_floor` is 0.420 when the text has a number; it is
  set at creation and not revisited, because the owner cannot update it.
  (C) **kb-admin**:
  - an "Add Q&A" button (editor/approver) on the Knowledge base page, and
    `/rows/new`, which reuses the edit form in a create mode;
  - a "Draft" badge in the entries list, which shows a new entry by its draft
    question;
  - the entry page explains a not-yet-published entry and hides "Switch on"
    there;
  - `saveDraft` keeps a never-published entry's later drafts switched on.
  `WRITE_FUNCTIONS` and `selfcheck.mjs` expect six, checked against the grants in
  005 and 008.
  (D) **Verified on TEST**:
  - 008 dry-run, then applied; 007 is still 10/10.
  - Behaviour test, one transaction ending in ROLLBACK: 24/24, covering all ten
    asked for plus the RLS refusals.
  - End to end through the running UI on 5177: create as editor, held for an
    approver, published by the approver. Three throwaway TEST accounts were used
    and removed; TEST has no service-role key.
  - The bot's own `embed_query` + match function + post-filters returned the
    entry first at 0.694.
  - selfcheck 127/127, with five injected faults all red. Build passes.
  - Phase 1 and Phase 2 HTTP suites all pass.
  (E) **Applied to production 2026-10-01**, on the user's go-word. Before it, a
  read-only check and an export of every column of all 404 rows. 007 is 10/10.
  A read-only check then confirmed the function is owned by `kb_admin_fn_owner`,
  EXECUTE is held by `kb_admin_editor` only, `entry_created` is in the audit
  CHECK, and there are 0 `Ming Hwee KB Admin` rows. Re-export against the pre-008
  export: **0 differences**, `updated_at` and `embedding` included. Against the
  2026-09-30 Phase 2 export, one row differs (content, embedding, metadata,
  updated_at). That is an approver's own kb-admin draft, publish, restore and
  publish on 2026-09-30, all four in `cb_kb_audit`, with no `external_*` write.
  The bot still sees no new row: nothing has been created on production.

- **2026-09-30** - **kb-admin Phase 2: the agency can edit Q&A entries, and the
  database is what stops them editing anything else.** No bot behaviour changes: the
  bot still reads only `cb_knowledge_base_updated` through the same search function.
  (A) **Database, `scripts/sql/kb_admin_001` - `007`.** 001 records the Phase 1
  read-only setup, which had been made by hand and was described nowhere; applied to
  production it changes nothing. 002 widens `cb_kb_admin_users.role` to viewer /
  editor / approver. 003 adds `cb_kb_entry_versions` (drafts and history) and
  `cb_kb_audit` (append-only by trigger, even for postgres). 004 adds the five
  SECURITY DEFINER functions and their NOLOGIN owner. 005 adds the `kb_admin_editor`
  login, created with an already-expired placeholder password. 006 adds a validated
  1536-dimension CHECK, `cb_kb_canary`, and a trigger that audits every write to the
  live table that did NOT come through the functions (`external_*`: the loader,
  hand-run SQL). 007 checks all of it, read-only.
  (B) **Which changes need an approver**: anything touching a number, the service,
  the audience, the nationality or on/off. An editor's such change waits under
  Pending approval.
  (C) **The canary is why kb-admin cannot drift from the bot's embeddings.** The bot's
  own `embed_query` embeds a fixed sentence once (`scripts/seed_kb_canary.py`).
  kb-admin must reproduce that vector (cosine >= 0.999) before it may store one, and
  takes the model name from the row. TEST and production seeded the identical vector
  (sha256 `6dde444b7f02d832`).
  (D) **Applied to production 2026-09-30.** Pre-check read-only first. Then an export
  of every column of all 404 rows before and after: **0 differences**, `updated_at`
  included (the 2026-09-24 lesson). The bot's search function returned its probe row
  at similarity 1.0 in SQL and through `db.rpc`. Access rows: Mahin approver, Ratna
  editor, Vaidik viewer (unchanged).
  (E) **Vercel stays read-only until the editor env vars are set there.** With none
  set the editor is off. With some set it is still off, and the start-up log names
  what is missing. *(They were set the same day; editing has been ON in production
  since 2026-09-30 - see 2026-10-08.)*
  (F) **A rollback file exists for each of 001-006**, dry-run on TEST in one
  rolled-back transaction. 001's only verifies that Phase 1 is intact. 003's refuses
  while history exists, and 002's while any editor/approver row exists. **They are
  never run without an explicit go-word from the user.**
  (G) **Found in local testing:** every server action ends in a same-route redirect,
  after which Next 14 hands `useFormState` an `undefined` state, so switching an
  entry off and back on crashed the page. All four forms now default it, and the
  self-check fails on a form that does not.
  (H) `apply_sql.py` no longer prints psycopg's connection error, which can quote
  part of the URL, password included.

- **2026-09-29** - **Nine points from the agency's testing (Thomas and the
  agency's own staff), across screenshots from conversations 36, 1687 and a
  reset number.** Every one read from the live checkpoint or reproduced through
  the real graph before it was touched; the KB changes are loaded.
  (A) **A helper who has run away got the 999 script.** *"my helper has run
  away and is nowhere to be found ... i have called her 10 times"* ->
  *"please make sure everyone is safe right now, and call the police on 999 if
  anyone is in immediate danger"*, with no introduction. Not the model:
  `run away` and `police report` were in `ASSAULT_PATTERNS`, the one net that
  escalates WITHOUT a second opinion. Both moved to the verified
  `HARM_SIGNALS`. The report is now its own flow, `missing_helper`: the first
  steps from the records (police and MOM within 24 hours, we guide them), then
  the agency's own questions - her name, when last seen, anything different
  before she left, a police report yet. High priority, filed under
  `dispute_salary`. The client's answer *"yes I made a police report"* would
  have force-escalated too; it now stays in the flow.
  (B) **...and the guard then deleted the steps.** `strip_handover_talk` read
  *"within 24 hours"* as a promised callback and cut the sentence, leaving
  *"May I know your helper's name?"* - found on the first replay, not by
  reading. A police/MOM reporting sentence keeps its time now.
  (C) **"Hi 👋" the morning after a handover** -> *"I'm here! This one is
  with a live agent ... anything else?"*. The classifier glued the parked
  direct-hire topic onto a greeting; `blocked_topic_responder` answered it as
  a ping. Greeted back now, with the record name. The wave emoji had also
  defeated `greeting_only`.
  (D) **The transfer fee was never retrieved for an employer - the root of
  three separate complaints and of §9.30.** Traced by wrapping `rag.search`
  inside the graph: the classifier hands retrieval the bare `transfer`, which
  is a CANDIDATE key until the collector resolves it to `transfer_employer`,
  so `_retrieval_audience` searched the helper's shelf - *"If You Want to
  Stop Working"*, *"Your Placement Loan"* - and the $1,688 row, 0.821 on the
  right shelf, never came back. It resolves first now, as the collector does.
  An existing assertion pinned the defect ("a helper's own transfer" with an
  EMPLOYER contact expected the candidate shelf) and was corrected, not
  deleted. Three smaller causes stacked on it: "package" was not a price
  word; a price question labelled `transfer` was tagged "(transfer)" rather
  than "(cost of transfer)"; and in conversation 36 a Myanmar home leave on
  file filtered out the FILIPINO row the client named - a nationality named in
  the message now wins for that turn (strictly: "window" contains "indo").
  (E) **The transfer question offered two versions of "release".** *"Is the
  helper currently working for you, or are you helping her find a new
  employer?"* is the model's paraphrase of a two-option question. Thomas asked
  for a three-way check - take one on, release theirs, return her to us - and
  each option is now in the question word for word, which is what makes
  `_field_guidance` name them all. Returning opens the releasing branch.
  (F) **The take-on employer was asked for the current employer's release.**
  Agency: *"can exclude the 4th point"*. Off the take-on half of the row;
  the releasing half still asks the person who gives it.
  (G) **Minimum income S$2,000 -> S$2,500** (the agency's figure). A new row,
  and six imported rows corrected, one of them in its HEADING -
  `TEXT_REPLACEMENTS` now reaches `section_heading`.
  (H) **"$60 if your household qualifies" said to a PR.** Agency: *"PR levy
  $300, no $60 levy for concession"*. A row saying so; a Singapore Citizen
  household is still offered the $60 rate (verified as a control).
  (I) **Pregnancy: "how do i inform MOM" -> "I'll check with the team".** The
  records said we guide them through the MOM report and nothing answered HOW,
  so the model gave up. A row now does, from that row's own facts. And
  *"please speak with her calmly and avoid any threats or punishment"* is
  forbidden (rule 3b): unasked, it accuses the client.
  (J) **"not listed in our records"** reached clients on three paths (the
  collector, the parked answer, the fee-not-held note). Rule 3a: say what our
  agent will do. The Myanmar home-leave fee and timing are still genuinely
  missing - that is content only the agency can send (§9 waiting list).
  (K) **Pets:** the reason now reads the agency's way, *"match her with a
  suitable house"*; live it had come out *"match her with someone comfortable
  in your home"*.
  **Verified:** 12 screenshot scenarios replayed through the real graph
  (read-only preview path), twice for the main ones; EX1 -> $1,588, EX5 ->
  $1,688, *"packages fee"* -> all three; the documents question lists the
  take-on documents; runaway 2 of 2 give the steps then ask the four
  questions; income S$2,500; PR $300 without the concession. Fifteen faults
  injected, fifteen red - after one came back GREEN: deleting the third
  transfer option passed, because the checks only tested that the options
  PRESENT were named and opened a branch. The loader was run twice (second
  run: 0 rows).
  **Found and NOT changed:** §9.36 (a price question naming another service
  mid-collection stays on the live one); the name *"May"* for a home-leave
  helper was re-asked in replay (read as a month), not seen live.
  `selfcheck_flows.py` is **709 assertions**; `smoke_nodes.py` is **194
  states**.

- **2026-09-28** - **kb-admin/: a read-only viewer for the knowledge base, built
  and run locally only.** No bot behaviour changes; nothing deployed.
  (A) **Standalone Next.js 14** beside `reset-ui/`, importing nothing from `app/`.
  Pages: Documents, Rows (filters, search, detail), Rules (locked rules marked),
  Test a question. All server-rendered per request.
  (B) **It can only read, three times over.** The database login is
  `kb_admin_reader` (SELECT on three tables, not the embeddings); every query
  runs in `BEGIN READ ONLY`; `lib/db.ts` exports `select` and refuses anything
  but one SELECT. `npm run selfcheck` fails on any write verb in the source.
  (C) **Access is a Supabase Auth account PLUS an active `cb_kb_admin_users`
  row (role `viewer`), checked server-side on every page and API call** - the
  token is verified by Supabase Auth, never trusted from the cookie. kb-admin
  cannot grant access; rows are added by a separate reviewed SQL change.
  (D) **It refuses to start** (exits 1) unless every setting names the same
  project and the key is the anon key - a service-role key is refused by name.
  (E) **Test a question** forwards only the messages and the audience to
  `POST /admin/preview`, adding the preview secret server-side. It never sends
  `context`, which could carry client data. Locally the bot ran as a
  preview-only process with no direct database connection (checkpointer off),
  WhatsApp unreachable and the allowlist admitting nobody.
  (F) **Verified**: selfcheck 44 checks, six faults injected and all six red;
  the real query module run against the database as `kb_admin_reader`, 20
  checks; 25 HTTP checks on the running app and bot (no session, forged and
  expired sessions, cross-origin, sign-in refusal, key checks). Zero writes:
  every statement recorded for the reader role was a read, every column of
  every row of the three tables it can see unchanged, and the permission
  snapshot unchanged. Signing in with a real account waits on the first
  access row.

- **2026-09-25** - **The preview route tells nobody without the key that it
  exists, and the API docs are off.** Bot-side hardening that must land before
  `ADMIN_PREVIEW_SECRET` is ever set on production (§9.32, §9.33). No
  behaviour change for clients, and none for the preview's own output.
  (A) **No secret, no route.** `main.create_app()` registers the admin router
  only when the secret is set, so a switched-off server answers 404 to every
  body and the path is absent from the schema. `main.py` became a factory so
  the self-check can build the app both ways.
  (B) **The fix §9.32 prescribed was not sufficient, and the test is what
  showed it.** Moving the key check into a route dependency still let
  malformed JSON answer 422 before the key was looked at: FastAPI decodes a
  DECLARED body ahead of dependencies. The body is no longer a declared
  parameter; the route reads the bytes and validates them itself, after the
  key. No or wrong key is always 401; 422 is only ever seen by a key holder.
  The fault injection for this is "declare the body again" and it goes red on
  exactly that case - the bodiless case alone stays green, which is why both
  are asserted.
  (C) **Previews are capped**, because they run the real model inside the live
  bot's one process: `ADMIN_PREVIEW_PER_MINUTE` (10) and never two at once, both
  answered 429 rather than queued, plus a 32 KB body cap (413). The test for
  "never two at once" first HUNG under its own fault - the request queued on
  the lock the test held - so it is bounded now and a timeout is a FAIL.
  (D) **Docs are opt-in (`ENABLE_API_DOCS`), not keyed on `ENVIRONMENT`.**
  `ENVIRONMENT` defaults to `development` and `.env.example` sets it so; keyed
  on it, a server that never changed it would keep publishing every route.
  (E) The live `--preview` check calls `run_preview` directly and no longer
  needs the secret. The log line for a preview carries lengths, not the text.
  **Verified:** `selfcheck_kb_prep.py --offline` 48 checks (was 26), run with an
  EMPTY env file so no credentials were loaded; eight faults injected, eight
  red; `smoke_nodes.py` and `selfcheck_flows.py` ALL PASS; with no secret the
  app's routes are `/`, `/health`, `/health/ready` and the webhook, nothing else.

- **2026-09-24** - **KB Admin UI preparation: the pricing rules move into a
  table, the loader learns ownership, and a preview that writes nothing.** No
  client-visible change: `RULES_FROM_DB` ships OFF, and built and tested on a
  restored copy of the database (`minghwee-kb-test`, `cupwomqvevxravkppuxt`)
  only. Branch `kb-admin-prep`.
  (A) **`cb_kb_rules`** - one table, 17 rows, replacing
  `guards.FEE_STATED_SERVICES` / `COST_WITHHELD_SERVICES`,
  `ticket.FEE_BY_NATIONALITY` and `info_collector._SALARY_FLOOR_BY_NATIONALITY`
  (and carrying the WhatsApp number and office address, which no code reads).
  NOT inside `cb_knowledge_base_updated`: a rule row there would be retrievable
  once embedded and `is_active` would mean two things. The database refuses
  what the code would regret - checked on the copy: fee_enquiry set to stated or
  unlocked, transfer changed without transfer_employer (a commit-time trigger),
  insurance given a price, an unknown nationality, a S$6,500 floor, a duplicate.
  RLS on with no policies, so the portal's key cannot see it.
  (B) **`kb_rules.py`** is the one reader. Callers are synchronous functions on
  the hot path, so they read a snapshot and never the database; `run_turn`
  refreshes it before the turn, at most once a minute. A snapshot is validated
  WHOLE - an empty, half-read or invalid table is refused and the last good set
  stays, else the code defaults - because "withhold everything" would also
  switch off the retrieval filter that keeps $695 out of a $450 passport
  renewal. Proved live: table readable -> table; database lost -> last good;
  never read -> defaults.
  (C) **Equivalence, proved rather than argued.** A record/replay harness ran
  19 probes (the agency's six fee examples, Myanmar passport, direct hire,
  passport-vs-permit, ambiguous fee, the Filipino budget and salary, seven
  controls) on `main`, recorded all 74 model and embedding calls, and replayed
  them on the branch with the clock frozen: **every prompt byte-identical and
  every reply identical, switch on and switch off.** `smoke_nodes.py` now runs
  all 144 node states under the defaults and under the table and requires them
  identical - and runs a third pass with direct hire wrongly 'stated', which
  must change something, or "identical" could mean blind. Fault injected into
  the live table: 5 + 1 + 1 checks red with the switch on, green once restored.
  (D) **Ownership.** Every row now carries `metadata.managed_by`, merged into
  the existing metadata (verified row by row against an export: 401 rows,
  `metadata` = original + the tag on every one). **The tag also moved
  `updated_at` on all 401 rows**: `cb_kb_updated_set_updated_at_trigger` sets
  it to `now()` on any UPDATE, so on production every row now reads
  2026-09-24 12:44:53 UTC. The test copy verification compared seven content
  columns and never looked at `updated_at`, so the first report said "no other
  column touched" - true of what was checked, not of the row. Nothing reads the
  KB's `updated_at`; the original values are kept in
  `kb_export_PRODUCTION_2026-09-24.json`, taken read-only before the migration
  and stored outside the repo. Every other column, embeddings included, is
  identical to that export. The loader skips and reports a `ui`
  row on all four write paths; live, it found a `ui` test row through a
  TEXT_REPLACEMENTS needle and left it byte-identical, where `main`'s loader
  would have rewritten its salary text.
  (E) **The loader was not idempotent, and had not been since 2026-09-22.** The
  transfer-cost UPDATES entry sets `contact_type` and `section_heading`, the
  "already correct" test compared them, and the SELECT never fetched them - so
  a correct row was rewritten and re-embedded on every run. It fetches what it
  compares now; two consecutive runs change 0 rows (fingerprint of all 401
  rows, embeddings included, identical). The loader also REQUIRES
  `--expect-ref <project ref>` unless `--dry-run`.
  (F) **`smoke_nodes.py` had been writing to production.** Since 2026-09-14 its
  "claim" check left `touch_inbound` real, so every run sent `UPDATE
  wp_chat_conversations SET status='open' WHERE id=4432` to whatever `.env`
  named. Stubbed; the suite now passes with no database configured at all.
  (G) **`POST /admin/preview`** runs the real graph under `app/readonly.py`:
  every non-GET query and every RPC but the KB search is refused at
  `Database.execute`/`Database.rpc` and listed; Whapi refuses to connect.
  Proved by counting rows in 12 tables around in-process and HTTP previews -
  unchanged; the early lead insert was intercepted and reported. Known and
  accepted: a turn that would create a ticket gets an empty insert result, so
  its reply is the one the bot sends when that insert fails.
  (H) **`APP_ENV_FILE`** so a whole env file can be swapped; with it fixed at
  `.env`, a key the test file forgot would have been filled from production.
  And a blank `BOT_ALLOWED_NUMBERS` turns the gate OFF, not on - the test file
  uses a value with no valid number, which is the fail-closed path.
  **Found and NOT changed**, all measured on `main`: §9.28 (Myanmar $450, ~1 in
  10), §9.29 (ambiguous fee, ~1 in 10), §9.30 (three of the agency's six fee
  examples not quoted at HEAD).
  `selfcheck_flows.py` is 678 assertions (unchanged, now read from the table
  when switched on); `smoke_nodes.py` is 187 checks; `selfcheck_kb_prep.py` is
  26 offline + 4 live (+4 with `--preview`).

- **2026-09-23** - **The house-rules question asked twice, and a fee "for
  your situation".** Two items from the agency's new-hiring test,
  conversation 1687.
  (A) **"bot seems to glitch and asked if i have any preferences or house
  rules twice".** Read from the live checkpoint rather than guessed: the
  collector DID file the answer (*"no phone use after 10pm; place phone
  outside in living room before sleeping"*) and had moved on to
  `referral_source` - the counts show it was asking how they heard about us.
  The model wrote *"Any other house rules or preferences I should note?"*
  instead. Not a routing defect and not the deleted-message one (no protocol
  event on that turn). Measured on the exact live state: **1 run in 26** - an
  open "anything else?" invites another "anything else?".
  (B) **Nothing could catch it.** `near_duplicate` compares whole messages,
  and a SHORTER re-ask scores well under 0.8 while every one of its words
  came from the message before. `guards.reasks_previous` tests containment
  instead, and only fires where the previous question is closed - the field
  now being asked has never been asked, which is the only way the queue moves
  on. A genuine re-ask of the same field (unfinished answer, undecidable
  gate) keeps its count and is untouched.
  (C) **And the retry it triggers was worded to cause it.** The rewrite-once
  instruction said *"You just sent this and it was NOT answered"* in every
  case, including when the collector had moved to a new field - read
  literally, it tells the model to ask the answered question again. It now
  says which is true. If the retry re-asks too, the field's own written
  question goes out. Plus a `closed_note` on the instruction itself, so the
  first attempt is told as well.
  (D) **"'fee for your situation' sounds weird ... ominous/abit attacked".**
  Not the model's phrase: it is the example sentence in `SERVICE_BRIEFING_NOTE`
  item 2, copied verbatim. Now *"based on your requirements"*, as they
  suggested, and the same word is gone from `FEE_HANDOVER_INSTRUCTION` and
  prompt rule 5, which put it beside a price in the same way. The note names
  the word to avoid without quoting the phrase (§8). Live-state runs, 3 of 3:
  *"Our agent will confirm the exact fee based on your requirements."*
  (E) **Verified.** 10 of 10 on the live 03:54 state ask the referral
  question; with the exact live bad reply injected as the model's first
  answer, the guard catches it and the retry asks the referral question, 5 of
  5. Five faults injected, five red. **Found and NOT changed: §9.27** - at
  HEAD the same briefing still defers a Filipino new hire's fee we hold
  ($1,428), so deploying the 2026-09-22 code will not by itself change that
  line of the screenshot.
  **Noticed in passing, not touched:** `requirement_note` in `info_collector`
  is built with `chr(92)` escapes, so it opens with the literal characters
  `\n\n` rather than line breaks - harmless to the model, and a relic of a
  patch script.
  `selfcheck_flows.py` is **678 assertions**; `smoke_nodes.py` is 185 states.

- **2026-09-22** - **The agency's consolidated fee schedule: six agency fees
  per service and nationality, and the 2026-09-04 rule reversed for two of the
  three services it covered.** Their brief runs to fifteen rules, and the ones
  that shaped the work are 8 (never combine nationalities), 10 (never compute a
  total) and 12 (identify the service AND the nationality before answering an
  ambiguous fee question).
  (A) **THE REVERSAL, and it is theirs rather than an inference from them.**
  `new_hiring`, `transfer` and `transfer_employer` have LEFT
  `COST_WITHHELD_SERVICES`. Section 9 has carried *"may a new hire's cost be
  quoted at all?"* as an open question since 2026-09-17 - their 2026-09-04
  instruction against their own 2026-09-17 flow - and this closes it: they sent
  the figures and asked in as many words that *"How much does Philippines
  transfer helper cost?"* be answered with $1,688. **`direct_hiring` and
  `replacement` stay withheld**, because the schedule gives no figure for
  either and their own rule stands - *"the service which do not have the
  timeline and cost ... live agent will handle that"*.
  (B) **Eighteen rows, three per service+nationality, and that shape is their
  rule 9.** *"If the user asks only for the agency/package fee, answer only
  that fee first - do not unnecessarily provide the entire fee breakdown."* One
  row carrying all six fee categories cannot be retrieved by a third of it, and
  `clamp_reply` gives a fee answer two sentences, so a six-category row arrives
  as whichever two the model picks. Split into the agency fee, the replacement
  terms and the third-party list, each question retrieves its own answer:
  0.68-0.87 on all six of their worked examples, every one returning its own
  service and its own nationality on top.
  (C) **Membership of `FEE_STATED_SERVICES` is what makes "never mix services"
  mechanical rather than hopeful.** It KEEPS the service filter on a price
  question and REFUSES the widening retry - so a transfer question cannot reach
  a hire's fee, which is the failure their first rule is about. Both transfer
  keys are in it: the employer's is what `_subject_service` returns and the
  candidate's is what `_aliased()` rewrites it to, and the no-widening test
  reads the aliased value.
  (D) **Rule 12 needed a note, because the three hiring fees are nine
  thousandths apart.** Measured: *"how much is the agency fee for a new hire?"*
  with no nationality settled returns ID at **0.688**, PH at **0.679** and MM
  at **0.679** - all three in the set, all three correct for somebody. The note
  offers a choice rather than forcing a question, because three labelled
  figures are a real answer and a client who has not chosen a nationality is
  often asking in order to choose. Live: *"how much is the fee?"* -> *"The
  agency fee depends on her nationality: Philippines $1,428, Indonesia $1,188,
  or Myanmar $1,168; insurance and third-party processing fees are charged
  separately."*
  (E) **And the other half of that is a different refusal.** A Myanmar passport
  renewal is priced per nationality and we hold no figure for it - asking which
  nationality would be asking a question we have the answer to. Two predicates,
  `fee_varies_by_nationality` and `fee_is_known_for`, because they answer two
  questions: is the nationality what stands in the way, and may we quote.
  (F) **Rule 10 was found by running their own example 6.** Asked *"What are
  the fees for Indonesian new hire?"* with the $1,188 agency fee and all seven
  third-party figures correctly retrieved, the model **added them up and wrote
  $1,647** - a number in no record and not the sum of anything.
  `ungrounded_figures` binned the whole reply, so the guard did its job and the
  client got a handover instead of a fee we hold. `FEE_ANSWER_NOTE` says the
  fees are separate amounts and never a sum, and it fires on every fee turn
  with records rather than only a nationality-priced one.
  (G) **The superseded Form A tables WIN on the form's own words, and that is
  what the guard had been hiding.** Measured after the rows were loaded:
  *"what is the total service fee?"* returned Form A's **$1,568 at 0.648**
  against the correct Filipino row at 0.536, and *"what is the placement fee?"*
  returned **$4,225 at 0.687**. PART C is also a superseded copy of the
  Filipino third-party table - $340 against their $350, $200 against $250, $50
  against $60. Those three are **RETIRED via `is_active`**, which
  `kb_hygiene.sql` already documents as the reversible way to do this: the
  signed Client Service Agreement is not ours to rewrite (section 9.25), and a
  price the agency has replaced is not ours to serve. The salary line of Form A
  stays - *"Basic Salary $650"* is a salary, not a fee, and $650 is the
  Filipino floor. After: every probe returns the correct nationality row first.
  (H) **The transfer deferral row said we could not quote a price we now
  hold**, and it was top for *"what is the all in cost of a transfer?"* at
  0.644. Rewritten to give all three figures - and narrowed to
  `contact_type='employer'`, because it was `all` and a helper pays Ming Hwee
  nothing (2026-09-10). The same reasoning that made the transfer document
  checklist employer-only.
  (I) **The Indonesian passport span, which closes a 2026-09-19 item.** They
  gave a floor then (*"may take more than 3 working days"*) and no span, so
  none was invented. They have now given it: **2 weeks**. Three rows carried
  the floor and all three are corrected - and the correction had to move INTO
  the `UPDATES` entries that already owned those rows, not sit beside them as a
  replacement. The first attempt did the latter and **the second run of the
  loader flip-flopped the text between the two wordings**: UPDATES set the
  floor back, TEXT_REPLACEMENTS rewrote it to the span, every run. That is the
  2026-09-09 defect arriving through the other mechanism, and running the
  script twice is what caught it, as section 10 requires.
  (J) **One nationality reader, three callers** (section 9.8). The collector
  read `nationality` alone while retrieval read `preferred_nationality` too, so
  on a HIRING turn the filter narrowed on a preference the fee guard could not
  see. Invisible for as long as only passport renewal and home leave were
  nationality-priced, because both ask `nationality` outright - and
  load-bearing the moment the hiring fee joined them, since an employer answers
  *"Filipino"* into the other field and every hiring briefing would have
  deferred a fee we hold.
  (K) **Two tripwires fired and both were right to.** The closing-briefing
  state and the parked-path state were written to prove the 2026-09-04 rule for
  `new_hiring`. Inverted with their reasoning kept rather than deleted, and the
  guard keeps its cover through `direct_hiring` - which is the service that
  still proves it. The parked one moved rather than being deleted, because it
  is the only cover that path has ever had.
  (L) **Eighteen faults injected, eighteen red - after three came back GREEN and a
  fourth was a no-op, and every one of those was the CHECK.** The three greens
  were all the new response_generator states, and they were green because the
  patch that added them used an anchor inside a webhook function: eight tuples
  sat there as bare expressions, evaluated and discarded, never run. A state
  that is not in `CASES` is not a check, and it looks exactly like a passing
  one. Moved, and all three go red. The no-op was an injection whose old and
  new text were identical; the fourth green was a fault that added an unused
  nationality code, which changes nothing - re-cut as a removal it goes red.
  A fifth, the rule-10 note, was green because nothing asserted it reached the
  prompt, and it has two states now.
  (M) **Verified live against the real model, 10 of 10** - their six worked
  examples and four controls. EX1 $1,588, EX2 $450, EX3 $328 *"subject to
  change"* with 2 replacements in 6 months, EX4 $695, EX5 $1,688, EX6 $1,188.
  The controls: an ambiguous fee question gives all three labelled, a direct
  hire still defers, a Myanmar passport renewal still defers, and *"how long
  does an Indonesian passport renewal take?"* answers **2 weeks** without being
  told the price depends on her nationality - which is the gate that keeps the
  2026-09-03 widening retry intact.
  (N) **The loader is a no-op on two consecutive runs**, rows and replacements
  and retirements alike.
  **Recorded and NOT guessed at, both section 9.26:** the Filipino new hire's
  replacement period, where their flyer says *"2 replacements within 6 months"*
  and their package section says *"2 - CONFIRM"* - kept as a validation item at
  their own request; and Myanmar new hire's *"Bank Worker: $55 optional"*,
  which every other service lists as *"Bond Waiver of Indemnity: $55"* and
  which is therefore left OUT of that row rather than guessed at, because there
  is no way to state the condition under which it applies.
  `selfcheck_flows.py` is **670 assertions**; `smoke_nodes.py` is
  **185 states**.

- **2026-09-22** - **"Is there anything else living in the home, such as
  pets?" - asked one minute after the pets question.** The agency: *"What do
  you mean by is there anything else living in the home, such as pets when you
  have already ask if there are any pets. 'Anything else living in the home' is
  not an appropriate question"*.
  (A) **The cause is in the transcript and is easy to miss: the client DELETED
  a message.** WhatsApp sends the revoke as an ordinary entry in Whapi's
  `messages` array, with no body. `IncomingMessage.text_for_llm` falls back to
  `[<type> message]` when there is nothing else, so the delete notice reached
  the graph as though the client had typed the words **"[action message]"**.
  The collector read a message that answered nothing and asked its next
  question again - `pets` is `max_asks=2`, so the machinery allowed the re-ask
  and only the wording changed. Reproduced 4 runs of 4.
  (B) **The guard already existed and was wired to ONE path.**
  `has_reply_content` has been on the outbound side since 2026-09-18, and its
  own docstring says *"reactions, delete notices and other protocol events
  arrive the same way"* - it was written for the case where one of these
  silenced conversation 3766. Inbound had nothing. The same "wired into one
  path and never the other" shape as `quotes_hiring_package_cost` on
  2026-09-10, and the fix is the same: one predicate, both callers, renamed
  `has_message_content` because it is no longer about replies.
  (C) **Checked FIRST, before anything happens.** A protocol event is not
  stored, not read-receipted, not debounced and never engages the bot - it is
  not handled at all, which is the distinction the 2026-09-14 LID fix had to
  make for the same reason.
  (D) **The test is the CONTENT, not a list of type names.** Measured on the
  real payload shapes: a delete, a reaction and an edit all stop; a text
  message, a **voice note** and an **uncaptioned image** all get through -
  those last two carry no body either, so a rule reading the TYPE would have
  dropped a client's voice message. A protocol event nobody has seen yet still
  carries nothing a person wrote.
  (E) **And the injection found that the OUTBOUND half had no cover at all.**
  `if False:` at that call site came back GREEN in both suites - the 2026-09-18
  fix for conversation 3766 had never been asserted, so a thumbs-up from the
  agency's own handset could have gone back to standing the bot down
  permanently and nothing would have said so. It has three checks now, and the
  injection goes red.
  (F) Five faults injected, five red. `selfcheck_flows.py` is **648
  assertions**; `smoke_nodes.py` is **174 states**.

- **2026-09-22** - **"Hi" was answered "Sure, go ahead. What would you like to
  know?"** The agency, testing on a thread whose last exchange was an insurance
  application months earlier: *"I think this is very weird. The reply from hi
  results to this? Clients won't be able to clear chats in future when it goes
  live ... Can it greet user and ask about user intent?"*
  (A) **Two different messages, one string.** `has_no_request` covers a
  GREETING and a question ANNOUNCED but not asked - *"can I ask you
  something?"* - and both were answered with `PROMPT_FOR_QUESTION`, which was
  written for the second. *"Go ahead"* answers a request to ask; said to *"Hi"*
  it skips the greeting and presupposes the intent. `greeting_only` tells them
  apart and the greeting gets its own reply.
  (B) **The name is from our RECORDS, and nothing else of their file is.** The
  WhatsApp profile label is not a name (2026-09-17) and this string bypasses
  the model, so nothing downstream could have caught it here. No dates, no
  counts, no *"your last enquiry"* - `RETURNING_NOTE`'s rule: a greeting is not
  the place to prove we remember them.
  (C) **And the canned string was the smaller half.** Measured live: most
  greeting turns never reach that branch at all, because the model writes the
  reply - and the PROMPT told it not to greet. Rule 7 and the stage line both
  say *"do NOT greet again"* for any turn with history, which is right when the
  client asked something and wrong when their whole message IS the greeting. So
  not greeting back was the INSTRUCTED behaviour, not a slip. The stage line now
  has a third branch that says so, and says outright not to assume from earlier
  messages what they want this time - which is the agency's own *"not blur the
  two regardless of what's in the conversation history"*.
  (D) **One definition, two readers** (§9.8). `greeting_only` lives in
  `guards.py` because the node that picks the reply and the prompt that decides
  whether the model may greet have to agree about the same sentence - the two
  disagreeing is the whole defect one level up.
  (E) **A client who greets twice was not greeting.** *"hello, good morning"*
  left *"good morning"* after a single strip, which matches no announcement, so
  it fell through as a real request. Stripped in a loop now - the same one-word
  gap this file records for `_GENERAL_INFO` four times.
  (F) **Why neither suite caught it: this path had no cover at all.** No
  assertion anywhere named `PROMPT_FOR_QUESTION` or `has_no_request`, and
  `e2e_services.py` opens every walk with the service sentence, never a bare
  *"Hi"* - the same blind spot recorded on 2026-09-17. It now has six states
  that RUN the node, plus `_forbid_reply` in the harness, because here the
  defect is a WRONG canned string rather than a missing one and the only
  assertion that bites is that *"go ahead"* is absent from this turn.
  (G) **Verified live, the reported turn and five controls.** *"Hi"* with a
  name on file -> *"Hi Ratna, what can I help you with?"*; with no name ->
  *"Hi! How can I help you?"*; *"hello, good morning"* -> *"Good evening,
  Ratna. How can I help you?"* First contact still introduces Claire, *"can i
  ask you something"* still gets *"Sure, what would you like to ask?"*, and a
  real request is still answered on the spot. Seven faults injected, seven red.
  `selfcheck_flows.py` is **648 assertions**; `smoke_nodes.py` is **165
  states**.

- **2026-09-22** - **"Who in your family referred you to Ming Hwee?"** The
  agency, testing new hiring: *"this sounds a bit too weird and personal,
  asking specifically which member of the client's family recommended"*.
  (A) **The gate opened on any referral at all.** `_WAS_REFERRED` matched
  `friend`, `family`, `relative`, `word of mouth` and `recommend` alongside
  `staff`, so answering the how-did-you-hear question with *"family member"*
  queued a follow-up asking which relative it was. The question's own wording
  was neutral - *"Who was it that referred you?"* - and the model did the
  natural thing with the answer in front of it.
  (B) **And the name was useless to us either way.** A friend's or a relative's
  name is somebody we hold no record of and can do nothing with. OUR OWN STAFF
  is the one case where the name means something: it is on our own payroll and
  the referral is credited to them. So the gate narrowed to that rather than
  the field being deleted, and the question and the ticket line both say
  `staff` now - a neutral wording is what let it drift in the first place.
  (C) **The excludes are what the mixed phrasing needs.** *"my friend who works
  near your office"* matches `your office` and is still a FRIEND's name;
  `excludes` is checked first, which is the shape `Gate`'s own docstring is
  written about (*"no, I don't have pets"* containing "have"). 16 phrasings
  measured, 9 closed and 6 open, an empty answer still undecided.
  (D) **Proved on the collection rather than on the gate**, because a gate that
  answers correctly and a question that is never put are two different claims.
  `applicable_fields` with *"family member"* leaves `update_channel`; with
  *"staff referral"* it leaves `referrer_name` then `update_channel`. Live: the
  reported turn goes straight to the channel question, and a client who says
  *"one of your staff told me about you"* gets *"may I know which Ming Hwee
  staff member referred you?"*
  (E) **Derived over every flow that asks it**, so `transfer_employer` - which
  reuses the same `Field` through `_hiring_field` - is covered by the same
  check and a flow added tomorrow cannot reopen the question. Five faults
  injected, five red.
  `selfcheck_flows.py` is **643 assertions**; `smoke_nodes.py` is **159
  states**.

- **2026-09-22** - **"so there are no surprises later" - the right reason in the
  wrong register.** The agency, testing new hiring: *"the phrase 'no surprises'
  sounds weird, can change it / phrase it better as it sounds too casual. e.g.
  so we can set the expectations for the helper / so we can lay out clear
  ground rules."*
  (A) **The phrase is in no file.** `_WHY_WE_ASK` supplies the REASON and never
  the wording - deliberately, since 2026-09-09: a fixed lead-in repeated four
  times in one conversation is the formula `strip_repeated_opener` exists to
  stop. So this is the model paraphrasing, and the thing it was paraphrasing
  invited it: `additional_notes` read *"...agreed with the helper up front
  rather than discovered later"*, and *"rather than discovered later"*
  compresses to *"so there are no surprises later"* in one step. It now names
  what we DO with the answer - *"so your house rules are set out clearly with
  the helper and agreed before she starts"* - which is the register `rest_day`
  has had since the table was written.
  (B) **And the rule is derived over the table, not applied to the field that
  was reported.** The new sweep - no reason ends on what it saves them from -
  went red on `helper_religion`, whose tail was *"rather than becoming
  something either of you has to work around later"*. Same shape, nobody had
  reported it, and it now ends the way the HELPER's own half of that pairing
  already did.
  (C) **The register is named in the instruction too, because the reason alone
  is not enough.** A reason is put in the model's own words by construction, so
  a well-written one can still arrive casual. The note says outright that this
  conversation ends in a Service Agreement, and names the phrasing the agency
  objected to.
  (D) **Its first draft quoted two good reasons as examples and both leaked -
  which the control found, not the measurement.** The PETS question came back
  *"To help us put forward helpers who are comfortable with animals **and agree
  the house rules before they start**..."* and religion came back asking about
  house rules as well: the model was reusing the example clause wherever a
  reason was due. That is §8's own lesson - the strongest signal for a phrase
  is our own prompt printing it - arriving in a new register. The examples are
  gone; the rule states the shape, says not to borrow another question's
  reason, and names only the phrasing to avoid. After: pets is about animals,
  rest days about rest days, religion about the household's practices.
  (E) **Measured on the agency's own turn, 6 runs of 6**: no casual phrasing,
  and the reason present in every one - *"are there any other requirements,
  house rules or preferences to note, so we can set them out clearly and agree
  them with the helper before she starts?"* Before the change the same turn
  produced the sentence they objected to.
  `selfcheck_flows.py` is **640 assertions**; `smoke_nodes.py` is **159
  states**.

- **2026-09-19** - **New hiring, tested end to end as an employer: 22 questions
  and then "a live agent will connect with you shortly".** The agency sent four
  screenshots. What they show is a flow that collects well and explains nothing,
  plus three smaller faults they did not report and one the replay found
  underneath.
  (A) **The closing briefing, which is what the transcript is really about.**
  After the last question the client asked *"ok what is the further process"*,
  *"and what are the documents needed"*, *"and what is the timeline"* and
  *"what are the charges"* - four consecutive messages, all four answerable,
  none of which he should have had to think of. `new_hiring` was the LAST
  employer service with no `BRIEFING_AFTER` entry; the same complaint closed
  `replacement` and `transfer_employer` on 2026-09-18 and `direct_hiring` the
  day after.
  (B) **Keyed on `start_timeline`, the last REQUIRED field**, for the reason
  this table now states six times: the retriever runs before the collector, so
  the key has to be filled a turn before the collection completes. Everything
  after it is optional and an optional field a client declines is never filled
  - which is exactly the argument `direct_hiring` made on 2026-09-18. Asserted
  as a derived rule now: no briefing is keyed on the last field of its own
  flow.
  (C) **And the briefing had no lead time to give**, which is a retrieval
  problem and not a prompt one. Measured at BRIEFING_MATCH_COUNT: under the
  general briefing query NOT ONE timing row came back for `new_hiring`, in the
  top 10 or the top 18, because "how long does it take" does not read as "how
  long does it take TO HIRE A HELPER" among forty rows about process steps.
  `BRIEFING_QUERY_BY_SERVICE` names the clock - "from signing to her first
  day" - and all three timing rows come back with the whole set lifting from
  0.42-0.52 to 0.61-0.70. It also drops "how much does it cost", which matches
  `_PRICE_QUESTION` and DROPS the service filter (the 2026-09-10 defect that
  put $450 into a job seeker's briefing); the cost is withheld on this service
  anyway.
  (D) **Then the timing rows disagreed with each other.** Swept: the knowledge
  base stated **2-3, 3-4, 3-6, 3-8, 4-8 and 6-8 weeks** for a hire - five of
  them reachable under `new_hiring` and THREE in the same retrieved set, so the
  model could quote any of them. Live it gave up and passed the question to an
  agent; replayed at HEAD before the fix it answered "around 6 to 8 weeks",
  which is not the agency's figure. The agency gives one: about 4 to 6 weeks
  from signing for an overseas hire, 1 to 2 weeks from the interview for a
  transfer. Eleven needles, 16 row edits, loader idempotent on the second run,
  and a re-sweep of the live database shows **1-2 and 4-6 and nothing else** -
  the 2-3 that remains is `direct_hiring`'s helper already in Singapore, which
  is a different question. The PER-NATIONALITY spans are removed rather than
  replaced: we hold no lead time per nationality, and inventing three is the
  mistake section 9 records for Myanmar twice. The same call the 2026-09-17
  salary sweep made in the same sentence.
  (E) **"1 is elderly care" rewrote what he had asked for.** Asked how many
  people live in his household and who they are, he wrote *"In my family there
  are 8 peoples ... and 1 is elderly care"* - describing WHO IS AT HOME, which
  is precisely what that question asks. `requirement` went from *"childcare"*
  to *"childcare, eldercare"*, `elderly_detail` opened on it, and he wrote
  *"no no i dont want elderly care help service you just ask me that how many
  peoples are there in you household ... by mistake i wrote the elderly care i
  am writing elderly person"*. The two care-type guards beside this one run
  only while a field has NEVER been asked, on the principle that once asked
  their answer is their answer - and this is the case neither of them covers:
  asked, answered, then overwritten by a turn answering something else. A
  client who actually ASKS for the care still changes it, so a real correction
  is not lost.
  (F) **And the one-helper workload warning fired on that false premise and was
  never withdrawn.** Measured both ways: `_heavy_workload` returns True on the
  rewritten value and **False** on the one he gave. So he was told one helper
  could not manage his household because of a service he never asked for, he
  corrected it, the bot said "We'll focus on childcare only" - and the advice
  stood, because it is said once and never revisited. Fixed at the cause rather
  than by building a withdrawal: with (E) in place it does not fire at all.
  (G) **"4+ year experienced" and then "are you open to a first-timer?"** He
  said yes, and the ticket carried `helper_profile: 4+ years experienced` and
  `hire_source: first-timer` - two contradictory instructions for a consultant
  to ring him about. The question is NOT dropped: where the experience was got
  is a real question and nothing else asks it. Only the half he had already
  answered goes. Live after: *"Should her experience be from Singapore,
  overseas, or as a transfer helper already in Singapore?"*
  (H) **The replay found a guard missing from the path this commit was
  adding.** The completion `_write` - the one that writes the closing briefing
  - was the ONLY `_write` call in the collector with no `withhold_cost` on it,
  and it is the one message that talks about price by construction, because
  `SERVICE_BRIEFING_NOTE` requires a cost section. FOUR services in
  `COST_WITHHELD_SERVICES` brief at the end, so four closing messages have been
  relying on the prompt alone for the rule the agency gave by name on
  2026-09-04. The same "wired into two paths and never the third" shape as
  `blocked_topic_responder` on 2026-09-10. And a briefing swapped for the
  deferral is now recorded as LOST rather than delivered - marked given it
  would never be retried, which is the 2026-09-08 defect arriving in the branch
  added the same day as the guard.
  (I) **Fourteen faults injected, thirteen red. The one that stayed green is
  worth more than the thirteen.** Breaking a timeline needle in the loader
  changes nothing any check can see, because the needles have already been
  applied and an applied needle matches nothing by construction - the property
  that makes the loader idempotent is the same one that makes a broken needle
  invisible. The 2026-09-17 answer to this ("count through `old`, which is the
  half that has to match something") does not reach it. What protects those
  corrections is the live sweep in (D), not an assertion, and that is written
  down here rather than papered over. Two other greens were the checks and both
  are fixed: `"any experience is fine"` contains the word "experience" and
  needed the `_NO_PREFERENCE` test in front of the pattern, and the cost-guard
  injection had only MOVED the string, which a source-count assertion cannot
  see - re-injected as a clean removal it goes red in both suites.
  (J) **The salary-floor sweep was reading a figure and calling it a subject.**
  The 2026-09-17 checks selected the floor rules by `"S$650" in new`, and this
  round's timeline sweep edits the same nationality sentence a second time, so
  its `new` carries the corrected salary while its `old` has nothing to do with
  the floor. It read as a fourth floor rule with nothing to replace. Keyed on
  the OLD figure now. And the comment explaining that was caught by the needle
  sweep for quoting a replaced string - the third time that check has caught
  this file.
  (K) **Verified live against the real model, all 27 turns of their own
  transcript.** `requirement` stays "childcare" and the workload warning never
  fires; the elderly-detail question is never asked; the experience question
  offers no first-timer; and the collection closes with *"It takes
  approximately 4 to 6 weeks from signing with us for an overseas helper to
  start"*, the cost deferred to an agent, the two documents, the six steps and
  the handover line. The four questions he had to ask are all answered inside
  that one message, and asked again afterwards they answer consistently -
  *"and what is the timeline"* now returns **4 to 6 weeks** where it previously
  returned a handover.
  **Reported and NOT changed, because each is the agency's to settle:** the
  cost is still withheld on a new hire (their 2026-09-04 instruction against
  their 2026-09-17 flow); the salary bands offered to an Indonesian client
  still start below $500, because the Philippines is the only floor they have
  given; the name is still echoed in the client's own casing (section 9.24);
  and an Indonesian Buddhist helper was accepted without comment, which is a
  very thin pool.
  (L) **And the briefing deferred the timing in 1 run of 4**, which only
  showed up because the closing message was measured rather than read once.
  *"The timeline will be confirmed by our agent based on your requirements and
  selected helper"* is the "it depends" sentence the agency had removed from
  the OPENING overview on 2026-09-17 - and the rule against it lived only in
  that note, which `new_hiring` no longer gets. The closing note now carries
  it: give the span if the records state one, leave the line out if they do
  not, and never hand the timing to a person. The COST deferral is explicitly
  exempted in the paragraph beside it, or the rule would swallow the one this
  note asks for everywhere else. 9 runs of 10 after, and verified live on a
  MYANMAR passport renewal - no fee on record - where the timing is given and
  *"Our agent will confirm the exact fee for her embassy"* is untouched. Five
  more faults, five red.
  `selfcheck_flows.py` is **637 assertions**; `smoke_nodes.py` is **159
  states**.

- **2026-09-19** - **"hey i need helper" was answered with a decision about the
  client's household, and the question about that decision was answered with a
  menu.** The agency's new-hiring test, and the second half of it is a gap that
  had also been swallowing the HELPER's own objection two days earlier.
  (A) **What they saw.** *"hey i need helper"* -> *"Hi, I'm Claire, Ming Hwee's
  AI assistant. I'll ask a few details to understand your household and find a
  suitable match; may I know your name?"* -> *"how you know for what service i
  need helper"* -> *"We help with new hiring, direct hiring, replacement,
  transfer, Work Permit renewal, home leave arrangement and passport renewal.
  Which service do you need?"* Their words: *"their intent is not clear. I
  didn't say that I want household help. How can the bot say I want to
  understand your household?"*
  (B) **They are right, and the first half is the 2026-09-17 rule with a
  loophole in it.** That rule already said the reason for a run of questions
  belongs to the questions as a whole and must not be bolted onto the name
  question - and it asked for the reason as "its own CLAUSE". A clause joined
  by a semicolon is still its own clause, which is what shipped: *"...find a
  suitable helper; may I know your name?"* It is its own SENTENCE now, ending
  in a full stop, and the note names the semicolon, the dash and the "so" by
  which the model keeps re-welding it.
  (C) **And the reason itself was a decision about them.** *"so we can match a
  helper who actually suits THEIR HOUSEHOLD"* said to somebody who has written
  four words. Swept over the whole `_COLLECTION_PURPOSE` table rather than
  fixed on the one service, so a reason added tomorrow that describes the
  client fails by name.
  (D) **The opening turn now NAMES the service it understood.** *"So you are
  looking to hire a helper - I'll ask a few details..."* An inference the
  client cannot see is one they cannot correct, which is `recognised_note`'s
  argument from 2026-09-04 pointed at the service instead of at a record. It
  goes at the FRONT of the reason sentence and not as a sentence of its own,
  because measured, a third sentence of preamble pushes the question out of the
  message entirely - 0 of 4 on both the employer and the candidate side until
  the note said outright that the message still ends with the question, then
  8 of 8.
  (E) **The second complaint is a one-word gap, and it is the sixth of its
  family.** `_ASKS_SOMETHING` decides whether the collector knows a question has
  been put. It did not match *"how you know for what service i need helper"* -
  no question mark, and "how you know" is not "how do you know". So
  `ANSWER_THEN_ASK` never fired, nothing was answering anything, and the model
  simply restated what it was going to do. `_VALUE_IS_QUESTION`, which is
  broader, DID read four phrasings of this family as questions and threw the
  VALUE away - so the client's question was discarded AND unanswered in the
  same turn, which is the exact mismatch the note above that pattern was
  written about in 2026-09-02. **Measured: 5 of 8 phrasings disagreed**, and
  one of the five is the HELPER's own line from the passport transcript two
  days ago - *"why you are asking about my helper name"*.
  (F) **The answer to "how do you know" is their own words.** *"You said you
  need a helper, so I took that as hiring - tell me if it is something else."*
  Not the service list: a menu in reply to that question reads as though we are
  still guessing and answers nothing. And **not an apology** - the first version
  of the note produced *"You're right, I shouldn't assume the service. What
  would you like help with?"*, which leaves them with no service, no question
  and an apology nobody asked for. That is §9.19, which said a prompt rule
  against disowning our own replies was deliberately not taken because
  *"nobody has reported the shape twice"*. It has now been reported twice, so
  it is taken - and scoped to a reading that has been QUESTIONED rather than
  CONTRADICTED, so a real correction still switches the service.
  (G) **The helper's half, which is what the agency asked to be checked
  separately.** Her routing is right - *"hey i need job"*, *"i am looking for
  work"* both reach `candidate_registration` - but `IDENTITY` said *"the agency
  provides seven core services"* and listed seven employer services. Registering
  helpers is a built flow with 15 fields, its own closing briefing and its own
  lead table, and it was missing from the one place the bot says what we do.
  Live before: a job seeker asking what we provide got *"I'll confirm the
  suitable options with our team and come back to you."* After: *"We register
  helpers looking for work and match them with employers."*
  (H) **And the replay found a regression from this morning's commit.** With the
  passport branch now deciding on the OPENING message, `HELPER_OWN_PASSPORT_NOTE`
  was being read on the turn before she has given her name - and it asserted
  *"her name is already on file"*. The model did as it was told and skipped
  straight to the nationality, **0 runs of 4**, on the one field five separate
  complaints since 2026-09-08 have been about NOT being asked. The note now says
  the branch removes the HELPER-name question and never the client's own. 4 of 4
  after, and it has a smoke state of its own.
  (I) **Fourteen faults injected, fourteen red**, plus a separate check that the
  new smoke state bites on its own rather than riding on the predicate
  assertions - the "imported and never called" hole, guarded for the fifth
  time.
  (J) **Verified live against the real model.** The agency's two turns, the two
  ways a helper says she wants work, and an employer asking what we do before
  naming anything. The passport flows from this morning replay unchanged, both
  hers and the employer's.
  `selfcheck_flows.py` is **617 assertions**; `smoke_nodes.py` is **155
  states**.

- **2026-09-19** - **The disambiguating question lasted one round, and the
  agency were right to take it back.** Their words on reading it: *"when someone
  is messaging i want to renew my passport then what is the need for this
  question - the intent is clear naa, it means the user is helper and wants to
  renew their passport. if someone message like i want to renew my helper
  passport it means the user wants to renew their helper passport, then this
  question does not make any sense."*
  (A) **The question was buying a certainty the flow already gets for free.**
  The entry above argues at length that *"There isn't any helper here. I want to
  renew my passport"* and *"i dont have any helper"* are the same sentence, so
  guessing picks one of two bad outcomes. That is still true of the SENTENCE -
  and it stopped mattering the moment the refusal moved onto the nationality
  answer in the same commit. We renew through three embassies; a Singaporean
  employer reaches *"Which country is your passport from?"* and is refused one
  turn later on evidence. So the question was protecting against a case the
  next question already catches, and charging every helper who asks us plainly
  a turn for it.
  (B) **It is now decided on the OPENING message**, not on the turn the
  helper-name question would have gone out. That is the same reasoning the
  `_SAID_MINE` memory was built for, arriving at the simpler answer: if "my
  passport" settles it, it settles it where it is written, and the helper-name
  question is never queued at all. `_SAID_MINE`, `_HOLDER_ASKED`,
  `_HOLDER_ASKED_TWICE`, `_HOLDER_IS_A_HELPER`, `_PASSPORT_IS_MINE`,
  `_PASSPORT_IS_HERS` and `WHOSE_PASSPORT_NOTE` all existed only to ask the
  question and read its answer, and are gone with it.
  (C) **One case survives as a refusal on this branch rather than on the
  nationality**, and it is the 2026-09-17 client's other half: an employer who
  has ALREADY named his helper and then asks about *"my passport"*. A named
  helper is positive evidence that he employs one, which is exactly what the
  nationality test stands in for everywhere else - so `_whose_passport` returns
  `"own"` there and the refusal fires at once. Live: *"Lily"* -> *"and also i
  want to renew my passport"* -> *"We handle passport renewal for domestic
  helpers from the Philippines, Indonesia and Myanmar only."*
  (D) **A denial now beats the helper word in the RELEASE as well as in the
  decision.** The settled answer is released the moment a helper is named
  (2026-09-11), and *"i dont have any helper"* and *"i am a helper"* both
  contain that word - so read carelessly, either one silently undoes what she
  has just told us. Same precedence as (G) above, one branch along, and the
  reason it matters more now is that the flag is set on turn one and has four
  more turns to survive.
  (E) **Thirteen faults injected, thirteen red.** Both halves of the new
  decision; the `named_helper` guard in each direction; the `"own"` refusal and
  the nationality refusal separately; the flag unwritten and written-but-unread;
  the release undone by her own denial; the `helper_name` fill; and both notes.
  (F) **And one existing check was green for a reason unrelated to what it was
  checking.** The smoke state asserting she is not asked for a helper's name
  forbade the string `"field to collect: helper's name"`, which appears in no
  prompt this codebase builds - the collector writes *The office asks this as:
  "May I know your helper's name?"*. It would have passed with the fill deleted.
  Now keyed on the question itself, and used as a POSITIVE assertion on the
  employer control so the same string is proved to appear where it should.
  (G) **Verified live against the real model, four transcripts.** Hers:
  *"i want to renew my passport"* -> *"Could you share your name, please?"* ->
  *"my self kareena"* -> **"Thanks, kareena. Which country is your passport
  from?"** -> the expiry -> a briefing headed *"Here is everything for Kareena's
  passport renewal"* with *"1. A copy of your employer's NRIC 2. A copy of your
  Work Permit 3. A copy of your passport"*. **No helper-name question on any
  turn.** The employer's, unchanged turn for turn, list still *"1. A copy of
  your NRIC"*. The Singaporean, refused on *"Singapore"* and again on *"why
  not? can you still help me"*. And the employer in (C).
  `selfcheck_flows.py` is **606 assertions**; `smoke_nodes.py` is **149
  states**.

- **2026-09-19** - **The helper renewing her OWN passport was refused the service
  she was asking for, twice, by the branch built to protect it.** The agency
  tested passport renewal as a new user and this is the 2026-09-17 fix meeting
  the case it was written one client too narrow for.
  (A) **What she saw.** *"i want to renew my passport"* -> *"May I know your
  name?"* -> *"my self kareena"* -> *"Thanks, kareena. May I know your HELPER's
  name?"* -> *"i want to renew my passport then why you are asking about my
  helper name i dont have any helper"* -> **"Ming Hwee handles passport renewal
  for domestic helpers only, not clients' own passports."** She wrote back
  *"what ?? i can understand that i just to your agency to renew my passport
  because agency provide this service then why you are telling me these things
  ?"* and was refused a second time. Their instruction: the service is open to
  whoever approaches - the helper about her own passport, the employer about
  their helper's - "since the passport being renewed will always be the
  helper's passport, the flow should handle both scenarios accordingly".
  (B) **THE TWO CASES ARE THE SAME SENTENCE, and that is the whole difficulty.**
  The employer the branch was built for on 2026-09-17 wrote *"There isn't any
  helper here. I want to renew my passport"*; she wrote *"i dont have any
  helper"*. Nothing in either message says which of them is a domestic helper,
  so a pattern that guesses picks one of two bad outcomes: refusing a client we
  serve, or quoting a helper's embassy fee to a Singaporean. So the flow ASKS -
  once, and only where no helper has been named. An employer who writes "renew
  my helper passport" never reaches it, which is what leaves the working flow
  exactly where it was.
  (C) **The question arrives INSTEAD of the helper-name question, not after
  it**, which is the half the agency actually asked for. "my passport" is
  written in the OPENING message and by the turn it matters it is two messages
  back, so it is remembered (`_SAID_MINE`) rather than re-read -
  `_asks_about_own_passport` looks at this turn's message only, by design. Live
  after: *"my self kareena"* -> *"Is the passport for yourself or your
  helper?"* She is never asked for a helper's name at all.
  (D) **What finally settles it is a question the flow already asks.** The
  passport we renew goes through the Philippine, Indonesian or Myanmar embassy
  here; a passport from anywhere else is not a domestic helper's. So the
  refusal moved off a guess about who is asking and onto the nationality
  answer - the same `nationality_code` normalisation the retrieval filter uses,
  so it refuses exactly where the records could not have answered anyway. It
  costs the 2026-09-17 client one extra turn and buys back a client we were
  turning away. Verified live: *"Singapore"* -> the refusal, and *"why not? can
  you still help me"* still lands in the same branch rather than being met with
  the next collection question (the 2026-09-11 rule).
  (E) **Her name IS the name on the passport**, so `helper_name` is filled from
  it and the question is never put. Filled early, before `missing_fields` runs,
  because that is what decides which questions are left - the two are eighty
  lines apart and a fill placed after it changes nothing.
  (F) **Her briefing had to say whose documents are whose.** All 21
  `passport_renewal` rows are written to the employer, so "a copy of your NRIC"
  in them means HIS. Sent to her unchanged the list asks a Work Permit holder
  for an NRIC, which is the 2026-09-17 contradiction arriving from the opposite
  direction. Live after: *"1. A copy of your employer's NRIC 2. A copy of your
  Work Permit 3. A copy of your passport"*. Nothing else is watered down -
  same timing, same $450, same steps, because the agency asked for "process,
  documents, timeline, fees accordingly".
  (G) **A denial beats the word "helper" inside it, and the LIVE REPLAY is what
  found that** - planning it, before running it. Her own reply to the new
  question is *"...why you are asking about my helper name i dont have any
  helper"*, and read helper-word-first that is an answer of **"my helper's"**,
  the exact opposite of what she said. `_OWN_PASSPORT_EXPLICIT` is tested first
  now, the same precedence it already has one function along, and for the same
  reason: a denial names a helper in order to say there is not one.
  (H) **One service key, not two.** `transfer`/`transfer_employer` is the
  precedent for splitting by audience, and it was measured and rejected here:
  all 21 rows are `contact_type='all'`, so she can already retrieve every one
  of them, and a second key would need its own ticket fallback, retrieval
  alias, lead kind, briefing key and a dozen derived sweeps. The accepted cost,
  recorded rather than buried: her enquiry still opens an EMPLOYER lead,
  because `kind_for` keys on the service. The ticket carries the truth and
  nobody has asked for the lead table to change; `kind_for`'s `transfer` branch
  is the shape of the fix if they do.
  (I) **Fourteen faults injected, fourteen red - after one came back GREEN and
  it was the check.** Nothing asserted that her briefing note ever reaches the
  prompt: the note existed, was correct, and was checked by reading its
  CONTENT, so deleting the line that appends it left every assertion passing.
  That is the "imported and never called" hole for the fourth time (2026-09-10,
  -16, -17, here), and the cure is the same one - a state that RUNS the node
  and reads the system prompt it was handed, plus an employer control on the
  same turn so it cannot pass by firing on everything.
  (J) **Verified live against the real model, three transcripts.** Hers, turn
  for turn, ending in the briefing above. The employer's from the same day -
  *"Hey i want to Renew my Helper Passport"* - which is **unchanged in every
  turn**, including *"1. A copy of your NRIC"*, which is correctly his. And the
  Singaporean, refused.
  `selfcheck_flows.py` is **611 assertions**; `smoke_nodes.py` is **148
  states**.

- **2026-09-19** - **Passport renewal: two names for one person in one message,
  and the only timeline we stated as a hard number.** The agency tested it and
  reported two things, both small and both right. A third was found underneath
  and is left alone deliberately.
  (A) **"it should not be (Consultant) it should be (Our agent)".** They
  pointed at one line of the closing briefing - *"A consultant will confirm the
  exact cost for her embassy."* **The argument for doing it everywhere is four
  lines below that sentence in the same message**: it closes with *"a live
  agent will connect with you shortly"*. One message, two names, one person,
  and the client has no way of knowing they are the same. The word is not a
  fact about passport renewal - it is what the agency calls its own staff - so
  it moved on every service, the cost-deferral fallback, and 14 live rows.
  (B) **The two guards keyed on the old word would have gone quiet, and that
  is the half that mattered.** `_CONTACT_PROMISE` decides whether a time
  inside a numbered step is a callback nobody promised, and it matched
  `consultant will` and `live agent`; `_ANNOUNCES_HANDOVER` decides whether a
  closing briefing announced the handover at all, and matched the same two. A
  find-and-replace would have left *"our agent will call you within 2 hours"*
  walking straight through the first and a briefing ending on *"our agent will
  be in touch"* reading as a briefing that ended on nothing. Both take either
  word now, so a row or a reply that has not caught up is still caught.
  (C) **"Renewal of Indo passport may take more than 3 working days."** Three
  rows said *"approximately 3 working days"* flat, and Indonesia was the only
  one of the three nationalities claiming a hard number with nothing about the
  wait in front of it: the Philippines says 6 to 8 weeks, and Myanmar says
  outright that the appointment slot is the unpredictable part. The agency gave
  no replacement span, so **none is invented** - the figure is stated as the
  floor it is, and the rest is deferred to a person. A plausible-sounding span
  here would reach a client as though it came from them.
  (D) **Corrected in the entries that already own those rows, not in new
  ones.** A second `UPDATES` entry for a question that already has one is the
  2026-09-09 defect: the later of the two wins on every run and the loader
  stops being idempotent. Two were edited in place and the third - the ID
  process row, which carried the same figure in its last clause and had no
  entry - got a new one. Correcting one and leaving the other is how the
  knowledge base ends up stating two timelines for one service (2026-09-10).
  (E) **The needles were not enough, and reading the rows BACK is what showed
  it.** Two phrasings covered nine rows; a live read-back found five more in
  the imported material under wordings the needles could not see - *"fully
  managed by our consultants"* and *"A Ming Hwee consultant will reach out
  within 24 hours"*. Two more needles, deliberately longer than they need to
  be: `"Ming Hwee consultant"` alone would also have rewritten a line of
  `scripts/TEST_SCRIPT.md` that no client reads. The same shape as the S$570
  salary figure turning up in two more rows on 2026-09-17, and the same cure -
  sweep the database, do not assume the first pass was the whole set.
  (F) **The self-check caught ITSELF, twice, and both times it was right.**
  The sweep asserts that no file but the loader carries a replaced string, so
  the first draft of the new assertions failed for quoting the agency's own
  sentence - which is exactly what the phone-number check did to itself on
  2026-09-11. The old phrasing is now read FROM the loader's needles by
  `_was_called()`, which returns a placeholder rather than raising if they
  vanish, so a missing needle is a RED line naming the assertion instead of a
  traceback (2026-09-10).
  (G) **One injection came back GREEN and it was the check.** *"our agent will
  call you within 2 hours"* stays matched with the agent clause removed,
  because **"call you" is a trigger in its own right** - so the assertion
  proved the guard works and said nothing whatever about the word this commit
  changed. Reworded to a sentence carrying no other trigger, plus a control
  that a step promising nobody anything is still left alone. Ten faults, ten
  red after it.
  (H) **Verified live against the real model, both routes, the agency's own
  five turns.** Myanmar: *"Our agent will confirm the exact fee for your
  Myanmar helper's passport renewal."* with the closing line unchanged, so the
  message now names one person twice instead of two people once. Indonesia:
  *"It takes more than 3 working days."* and *"The cost is approximately $450,
  and our agent will confirm the exact fee for your situation."* The rest of
  the flow is untouched - four questions, no question repeated, and the
  expiring-passport warning still fires on a passport three weeks out.
  **Reported and NOT changed, both flagged to the agency rather than guessed
  at.** The Myanmar document list asks for *"a copy of her Singapore work
  pass"* and *"a copy of her Work Permit"* as two numbered items, which for a
  helper is one card; it survives in the two rows the 2026-09-08 rewrite did
  not reach, which is why an Indonesian renewal does not show it. And the
  closing process told the employer to *"sign and return the Application for
  Passport Renewal Form"*, which our own records say is the form **she**
  completes. Both are content questions only Ming Hwee can settle, and the
  agency asked for the first to be left alone until they have checked their own
  checklist. Five internal pipeline chunks are §9.25.
  `selfcheck_flows.py` is **593 assertions**; `smoke_nodes.py` is **140 states**.

- **2026-09-18** - **Direct hire: the process arrived on question two, the start
  date never arrived at all, and one retried send silenced the conversation for
  good.** The agency's own test. One of the four things here is what they
  reported; the other three were found underneath it and the last is the most
  serious thing in this round.
  (A) **"after asking the name question why bot is telling these thing [Direct
  hire involves processing the MOM application, documents, insurance and bond,
  and getting the helper here and settled] ... this is the process related and
  documents related things we should tell this at last with the process,
  requirements, timeline, cost/fees when all the requirements are gathered bot
  have to message these things in single message without waiting for the user
  to ask for."** They are right, and the fix is one table entry: adding
  `direct_hiring` to `BRIEFING_AFTER` gives it the closing briefing AND removes
  the opening overview, via the test `briefs_on_this_turn` has carried since
  2026-09-09 - a service that briefs at the end does not also brief at the
  start. The same trade `passport_renewal`, `renewal`, `replacement` and
  `transfer_employer` have all now made.
  (B) **Their transcript is the argument twice over.** It closed on the bare
  handover line, and he then asked "what is the further process", "And what are
  the documents required ?" and "And how much time this process takes" - three
  messages, all three answered correctly and in full, and not one of them a
  question he should have had to think of.
  (C) **Keyed on `helper_availability`, the LAST REQUIRED field**, for the
  reason spelled out four times in that table: the retriever runs before the
  collector, so the briefing has to be due one turn before the collection
  completes or it is built with no records (the 2026-09-09 defect). The three
  questions after it are all optional, and keying on one of those loses the
  briefing entirely whenever a client declines it - which is not hypothetical,
  it is what their own 2026-09-17 transcript did with `helper_contact` ("I'm
  not comfortable to provide this information now"). Measured before it was
  added: all four sections come back inside the top ten and above the floor -
  the process (0.653), what happens at the end (0.623), the documents from the
  client (0.572), the step-by-step (0.572), the documents we prepare (0.563),
  the cost (0.541) and both timelines (0.535 and 0.504). No query change, no
  new row.
  (D) **The ticket said the helper's availability was "Myanmar right now".**
  Nobody reported this and it is only visible on the ticket. Asked "Is she
  currently in Singapore, working under a Work Permit with another employer?"
  he answered "No she is on Myanmar right Now", and the extractor returned the
  transfer-case answer AND `helper_availability: 'Myanmar right now'` out of
  the same seven words - reproduced 3 runs of 3. A filled field is never put to
  anyone, so "When would she be available to start?" was never asked, and
  CB-2026-0009 reached a consultant with a country where a start date belongs.
  The test is an ECHO of an answer we already hold, NOT "does this state a
  time": the value genuinely contains one - "right now" - and it is attached to
  the country. Derived over the QUESTION rather than written as a list of keys,
  so all eight when-fields across the nine flows are covered, and gated on the
  field never having been asked - once asked, their answer is their answer.
  (E) **And the REPLAY found a second one, on the field that decides
  everything else.** "i want to do direct hire" filled `helper_transfer_case`
  with the value **"direct hire"**, 4 runs of 4 - so the one question that
  establishes the route was never asked. That is not a cosmetic loss: it is the
  difference between 2-3 weeks and 4-6 in the closing briefing, and it decides
  whether the notice-period question is asked at all. The 2026-09-07 care-type
  defect one flow along, and `replacement_preferences` one field along. Scoped
  to the service IN HAND, and the two controls are why: `current_helper_exit`
  offers "going home", which reads as `home_leave`, and `transfer_direction`'s
  junk value reads as `transfer` rather than `transfer_employer`, so this
  morning's machinery is untouched rather than quietly duplicated.
  (F) **The same reply went out twice, and that is not the defect - it is the
  symptom of one that ends the conversation.** Live on conversation 3766,
  "Usually about 4 to 6 weeks for a direct hire from overseas." was sent at
  14:20:36 and again at 14:20:38, 1.9 seconds apart, which is `_post`'s own
  1.5s backoff. It retried on any httpx error and any 5xx - and a ReadTimeout
  or a 502 means the request was WRITTEN and the response was lost, not that
  nothing was delivered. Whapi has no idempotency key, so the second POST is a
  second WhatsApp message with a NEW id, and only the id of the attempt that
  finally returned is handed back to `send_bot_reply`. So only that one was
  marked as ours.
  (G) **When Whapi echoed the FIRST copy back, we did not recognise our own
  sentence.** `was_sent_by_bot` had never heard of its id, `handle_outbound`
  read it as a human agent picking the thread up, and the bot stood down. Read
  from the live rows rather than inferred: the two outbound messages are on the
  database as `is_bot=False, sent_by='agent'` and `is_bot=True, sent_by='bot'`,
  the conversation flipped to `human_active` at 14:21:16, and the client's next
  message - "ok and what is the fees for this", 14:21:13 - **got no reply at
  all**, on a thread that was still `human_active` when this was written. A
  retry here does not cost a duplicate message. It costs the conversation, and
  the transcript blames an agent who was never there.
  (H) **Both locks, because the second is the one that matters.** `_post` now
  retries only where the request provably never reached Whapi - a connection
  never established, or one that never left the pool - and everything else is
  reported and not repeated. And `handle_outbound` recognises our own words
  whatever id they arrive under, keyed on the recipient as well as the text so
  an identical line sent to two clients cannot mask a real agent on one of
  them. The body is marked BEFORE the request goes out, because the echo can
  beat our own insert - live, by 1.9 seconds. The duplicate is then stored as
  OURS, not as an agent's: a row saying `sent_by='agent'` is what
  `last_agent_message_at` would later measure an idle window against.
  (I) **Twenty-seven faults injected, twenty-seven red - after two came back
  GREEN and both were the checks.** Removing the `not asked.get(key)` gate from
  the restates-the-service rule stayed green, because nothing asserted that a
  client who IS asked and answers with the service name is believed; and
  removing its three-word length guard stayed green, because nothing asserted
  that an answer merely MENTIONING the service still lands - "as soon as the
  direct hire is approved" is a real answer to "when would she be available to
  start?". Both controls exist now and both injections go red. A green
  injection is a result about the injection, which is the fifth time this file
  has recorded that and the first time it has been true twice in one run.
  (J) **Verified live against the real model, both routes.** His own
  transcript: no overview on question two, the route question asked, the start
  date asked and answered, and a closing message carrying "It takes
  approximately 4 to 6 weeks", "A consultant will confirm the exact fee for
  your situation", the two documents, the five-step process and the handover
  line - with `helper_transfer_case: no` and `helper_availability: next month`
  on the ticket. The control, a helper already here under another employer:
  the notice question is asked (it was skipped entirely before, because the
  gate had never been decided) and the briefing says **2 to 3 weeks** rather
  than 4 to 6, which is the whole reason that field exists.
  (K) **The live thread was put back by hand.** Conversation 3766 was still
  `human_active` days later, so `unsilence_conversation.py` was run on it -
  thread and checkpoint kept, nothing collected discarded. One other
  allowlisted conversation is stood down (id=26, 6597499527) and is left alone:
  its cause was not investigated and it may be a real agent.
  `selfcheck_flows.py` is **584 assertions**; `smoke_nodes.py` is **140 states**.

- **2026-09-18** - **An employer transfer: told he was asked which kind of transfer
  he meant, asked twice about his own children, and handed over without being told
  anything.** The agency's own test, and the first complaint is the one that
  unpicks the other three.
  (A) **"why is bot asking that are you looking to take on transfer helper already
  in singapore or you want to release your current helper ... if someone is coming
  and telling that i want transfer helper it means user intent is clear".** They
  are right, and this is the fix **§9.12 named and did not take**: "resolving the
  direction from the client's own opening message, which almost always says it".
  `transfer_direction` has options and the extractor is not constrained to them, so
  it keeps returning the bare word **"transfer"** - true, useless, recognised by
  neither gate. `_undecidable_gate_keys` then does its job correctly and re-asks,
  which is how a question the client had answered in his first four words came back
  at him.
  (B) **The two patterns are deliberately not mirror images**, and that asymmetry is
  the whole of the accuracy: a release is always written with a possessive
  ("transfer MY helper", "release HER"), taking one on is written with "transfer" as
  an adjective ("a transfer helper"). So "transfer my helper" matches only the
  release pattern and "transfer helper" only the take-on one, which is the pair of
  sentences this has to tell apart. 19 phrasings measured, 13 decided and 6 left
  alone - it **fails towards asking**, so a message matching both, or neither,
  leaves the question exactly where it is.
  (C) **Applied AFTER the extraction, not inside `_known_fields`.** The value it has
  to beat is the extractor's own, and `known` goes in UNDER the extraction by design
  (2026-09-17, so a client correcting our records wins). A fill placed there would
  lose to "transfer" every time - which is §9.12, and is the defect.
  (D) **And the half that makes the rest hold was found by REPLAYING the transcript
  rather than by reading the code.** `collected = {**previous, **extracted}`, so the
  extractor handing the same undecidable word back on a LATER turn silently
  overwrites a direction already settled and the question returns. Live: turn one
  settled it, turn two ("myself sanjay dutt") returned "transfer" once more, and the
  disambiguating question came straight back. A value that opens no branch may not
  replace one that does. A real correction decides something, opens the other gate,
  and still wins.
  (E) **Turn ONE was running the wrong questionnaire entirely, and nothing in the
  report said so.** `_HELPER_SPEAKING` matched "i want transfer" inside **"hi i want
  transfer helper"** - its lookahead excluded "my/our/the" and not a word for a
  helper - so the sender was read as the HELPER, the candidate flow ran, and "may I
  know your name?" meant HERS. He answered with his own name, the contact type
  firmed up to employer on the next turn, and `switched` then wiped the collection.
  Swept as a SET in both directions, six employer phrasings and six of hers, because
  the cost is symmetrical: an employer in her questionnaire, or a helper in his.
  (F) **"i have 4 childrens and all are under 15" -> "How many people live in your
  household, and who are they, such as adults, elderly parents or children?" -> "AS
  I TOLD THEN WHY ASKED ME AGAIN".** They are genuinely different questions - twelve
  people is not four children, and the count is what sizes the job - so the question
  stays and only what it asks FOR narrows. It is the residue of the 2026-09-17 fix
  that added "and who are they": before that it was a bare headcount and could not
  collide with anything. Derived from the fields gated on `requirement` rather than
  from a list of two keys, and it **names the rule it overrides**, because the
  general instruction above it ("ask for everything that question asks for") beat it
  otherwise - the 2026-09-07 languages defect.
  (G) **"i want childcare then why you are asking the cooking related question".**
  The old wording took it as read that she would be cooking and asked only which
  kind. Reworded rather than **gated**, and that is the decision rather than the lazy
  option: a gate on `requirement` would make `_gates_are_exhaustive` TRUE for that
  field - measured, childcare opens children_detail, eldercare opens elderly_detail,
  "all of the above" opens children_detail and a cooking gate would cover "general
  housework and cooking" - which switches `_undecidable_gate_keys` on and reinstates
  the 2026-09-08 defect where "General house work" was blanked and re-asked three
  times. An employer hiring for childcare may still want her to cook for the
  children; it was the presumption that was wrong. It now opens with an auxiliary,
  so a bare "no" closes it (2026-09-09).
  (H) **The closing briefing, which is what they actually asked for.** Keyed on
  `rest_day`, which is neither the last field nor the obvious one. NOT the last,
  for the reason spelled out three times in `BRIEFING_AFTER` - the retriever runs
  before the collector. NOT `referral_source`, the true second-to-last question,
  because `_known_fields` fills it from the RECORDS for any returning client
  (2026-09-08): keyed there the briefing would be due from turn one and the
  retriever would spend a twenty-question intake searching for a briefing instead
  of for what the client just said.
  (I) **Measured before it was added, because a briefing with no records is the
  2026-09-09 defect.** BRIEFING_QUERY under `transfer_employer` at
  BRIEFING_MATCH_COUNT returns all four sections above the floor: the employer's own
  document checklist (0.576), the timeline and process row (0.557), the steps
  (0.549), the forms we prepare (0.547), the releasing employer's own documents
  (0.547) and the cost (0.539). No query change and no new row. `transfer_employer`
  is in COST_WITHHELD_SERVICES, so the cost section defers to a consultant exactly
  as `replacement` does.
  (J) **A withheld price is said as what WE will do, never as a gap in our files.**
  Verifying (H) produced "The transfer fee is not stated in our records, so a
  consultant will confirm the exact amount" - true, and it tells the client about
  our filing and reads as though we do not know our own prices. The same rule the
  opening overview has had since 2026-09-17, now on the closing briefing.
  (K) **Eighteen faults injected, eighteen red - after one CRASHED and one came
  back GREEN, and both were the check rather than the code.** Removing the briefing
  entry made an assertion raise `KeyError`, so the harness printed a traceback and
  no FAIL line: **a crash tells you less than a red**, for the third time
  (2026-09-10, 2026-09-17, here), and it uses `.get()` now. The green one deleted
  the noun-phrase half of the take-on pattern and every assertion held, because
  every sentence being tested was also caught by the verb half - so a phrasing no
  verb of ours appears in ("can you find me a transfer helper") was added, and it
  goes red.
  (L) **And the live replay was wrong three times before the code was, which is
  worth more than the fixes.** A harness that replays a transcript has to get three
  things right or it grades a conversation that cannot happen: `collected_info` and
  its three siblings are **reducer** fields, merged and not overwritten (the
  2026-09-09 lesson, learned again); the per-turn blanking is `graph._TURN_RESET`
  and nothing else, and `intent` is NOT in it; and the transcript is rendered
  **"Client:" / "You:"**, which is `message.format_history`'s own format. Written
  any other way, `last_bot_line` finds nothing and `answering_our_question`,
  `strip_repeated_opener` and `near_duplicate` are all silently switched off - which
  showed up as the transfer drifting into `new_hiring` halfway through, a defect
  that does not exist.
  (M) **Verified live against the real model, three full replays of their own
  twenty-turn transcript.** The direction question appears on **no turn of any of
  them**; the household question reads "And who else lives in the household besides
  the 4 children? How many people live there altogether?"; the cooking question
  reads "Would she need to do any cooking, and if so, what kind"; and the flow
  closes with the timeline (1 to 2 weeks from the interview), the cost deferred to a
  consultant, the two documents, the five-step process and the handover line, with
  `transfer_direction` on the ticket as "taking on a transfer helper" without the
  question ever being put.
  `selfcheck_flows.py` is **557 assertions**; `smoke_nodes.py` is **124 states**.

- **2026-09-18** — **The same fee question, asked twice, answered neither time.**
  Reported as the renewal flow collecting slots and dumping to a live agent without
  ever answering. Second distinct failure in this flow in a day, and the reporter's
  sharpest observation — *"same question, same flow, different behaviour ... suggests
  non-deterministic routing"* — is the one that found the defect.
  (A) **Three quarters of it was already fixed and undeployed.** The four routing
  shapes were measured at HEAD, 4 runs each: the fee question **opening** the
  conversation answers 4/4; **after our own greeting** 4/4; **labelled as the service
  rather than as money** 4/4. The 12:05 session predates the deploy of the fix
  committed hours earlier, which is also why it ran `renewal`'s fields rather than
  `fee_enquiry`'s. Measuring first is what stopped three of the four "fixes" from
  being written against behaviour that already worked.
  (B) **The fourth shape failed 0 of 4, and it is the last turn of the transcript.**
  *"i have asked for the fees"* names no service, so the money rule from this morning
  cannot fire, and the classifier's stickiness deliberately does NOT glue a question
  back onto a **parked** topic — that is the 2026-09-03 rule, and it is right. So the
  turn resolved to a bare `fee_enquiry`, `_search_query` blanked the topic on the
  grounds that a money question whose service is also money "is the whole
  conversation", and the query went out **bare**.
  (C) **It came back at 0.436 — ABOVE the soft floor — on three question-less
  `document_chunk` rows carrying no fee at all.** A confident score on rows that do
  not answer, which is the 2026-09-08 clause-3.1 shape exactly, and why nothing
  anywhere registered a problem.
  (D) **"The whole conversation" is true of an opening "how much do you charge?" and
  false of a repeat.** `_subject_service` recovers the last real service — the flow
  that ran, then the parked topic — for **retrieval only**, the `_RETRIEVAL_ALIASES`
  precedent: the ticket, the lead, the field list and the blocked-topic key all still
  say `fee_enquiry`, so nothing re-parks the topic or drags the turn onto it.
  (E) **That was not enough, and the four thousandths are the reason.** With the
  subject restored the right row came top — *"How much does it cost to renew my
  helper's work permit?"*, $695 in the set — at **0.399**, under the 0.40 floor, so
  `weak_retrieval` **replaced the reply and handed over anyway** with the answer
  sitting in the context. The same four-thousandths shape as the 2026-09-10 candidate
  retrieval at 0.397.
  (F) **Fixed by naming the subject properly rather than by lowering the floor.**
  `renewal` is the one service key that does not read as itself — "renewal", of WHAT? —
  while all 20-odd rows it must match say **work permit renewal**. Measured through the
  real retriever: the process 0.464 → **0.661**, the timing 0.509 → **0.753**, when to
  start 0.567 → **0.723**, what the employer does 0.584 → **0.687**, the documents
  0.625 → **0.711**. **Better on 5 of 5, worse on none**, so this is a general subject
  fix and not a money patch; the repeated fee question goes 0.399 → **0.558**. Lowering
  `RAG_SOFT_FLOOR` would have bought the same turn by loosening every path in the
  system, which is the opposite trade.
  (G) **And with the records recovered the model still would not use them, 1-2 runs of
  4.** *"i have asked for the fees"* is a complaint, not a question, so it reached for
  *"I'll check the fees and come back to you shortly"* — **the exact line the client
  was objecting to**. `asks_again` is deliberately NOT a question detector:
  `asks_something` already sees the word "fees", and what no existing pattern could see
  is that this is a SECOND attempt, which is the fact that decides whether
  acknowledging is reasonable or the worst possible reply. All six live phrasings
  scored False on every detector we had. 3-4 of 4 after, against 0 of 4 before.
  (H) **Both answering paths, one definition** (§9.8). The parked path is where the
  live client actually was, and `asks_general_info` missed every repeat phrasing too —
  the sixth arrival of that one-word-gap family. It sits BELOW the chase test on
  purpose, and that costs one phrasing: *"i am still waiting for the fees"* reads as a
  chase and is still held. A parked topic silences chasing, the two genuinely overlap
  in those words, and `_answerable()` still requires records above the floor, so the
  failure is a holding line rather than an invented answer.
  (I) **Gated on having records**, so the note can never turn an honest "I don't know"
  into a figure — asserted in both directions.
  (J) **Eight faults injected, eight red — and the parked-topic state was GREEN under
  its own fault, for the fourth distinct reason this file has now recorded.** The
  stubbed model hands back the same reply whichever instruction won, so reading the
  reply could not tell "decided to answer" from "decided to acknowledge and happened
  not to bin my stub". It proved the guards do not discard a grounded fee, which is
  not what it claimed. `_run_blocked_topic_responder` now captures the system prompt
  the way the other two runners do, and the state asserts the ANSWER instruction was
  chosen; `intent` is deliberately `renewal`, which is **not** in
  `KB_QUESTION_INTENTS`, so `_answerable` has to reach `asks_general_info` to get
  there. The same state had also failed on its first run for the opposite reason —
  the stub quoted $695 while that state's records were about passport timing, so
  `ungrounded_figures` correctly binned it. **A state that expects a figure has to
  ground it, and a state that expects a decision has to read the decision.**
  (K) **Two of the reporter's six requested fixes were already satisfied and one rests
  on a wrong premise**, and saying so is cheaper than building them. *Answer first,
  qualify second* is what the morning's fix already does — turn 2 now reads *"The work
  permit renewal fee is approximately $695 ... May I know your name?"* *Make routing
  deterministic* describes a real symptom with the wrong cause: routing was already
  deterministic, conditioned on something invisible — whether our own greeting ended in
  a question mark, which flips `answering_our_question` and sends the turn to the
  collector instead of the responder. Both paths answer, so it no longer matters.
  **Not changed, and it is cosmetic:** the model echoes a client's own capitalisation
  ("sushi" then "Sushi"). `RECORD_NAME_NOTE` forbids changing the SPELLING of what they
  wrote, name handling has been reported five times, and normalising it is a persona
  decision rather than a defect. §9.24.
  `selfcheck_flows.py` is **518 assertions**; `smoke_nodes.py` is **116 states**.

- **2026-09-18** — **"what do you mean by care? i am not asking for any new hiring...
  i came here for work permit renwal."** The agency's own test, 23:05, reported as the
  renewal flow leaking new-hire questions. It is not that, and the difference is the
  whole fix.
  (A) **Reproduced 1 run of 1 before anything was touched, and it is WORSE than the
  report.** "what is the fees for work permit renewal?" → *"...approximately $695 ...
  Which nationality are you looking at?"* → "indonesia" → *"What kind of care would this
  be for?"* → "i didn't understand" → a correct rephrase of the same question → and then,
  after the client wrote the sentence above, **the care question a third time**.
  (B) **Those two questions are `fee_enquiry`'s own fields, verbatim** — `nationality`
  and `care_type` — not `new_hiring`'s. Nothing leaked and no flow was mixed: the
  renewal flow never ran, because the turn never resolved to `renewal`. `fee_enquiry` is
  a *service* with a two-field intake, and those fields are hiring-shaped because they
  exist to pin down a question that cannot be answered without them.
  (C) **Three of the four suspected causes in the report are not what happened**, and
  acting on them would have made it worse. The intent was `fee_enquiry` on **all four
  turns** — perfectly stable — so *locking the active intent* would have locked the wrong
  one harder. `renewal` has four fields, so *"the renewal flow has no slot list"* is not
  the case. And the clarification handler asked for already exists and already ran: turn
  3 **did** rephrase (*"Sorry, I meant what care will the helper provide..."*). It
  rephrased a question that should never have been asked, which is why rephrasing harder
  is not the fix.
  (D) **It is the 2026-09-07 defect** (*"But I come here for passport renewal not for
  care"*) **arriving through the one door that fix left open.** That one keys on another
  service being ESTABLISHED, and `_other_service_established` deliberately leaves an
  opening money question collectible so a bare *"how much do you charge?"* can be
  qualified at all. Here the client named the service **in the message asking the
  price**, and nothing read it — `_named_service` has returned `renewal` for that
  sentence the whole time and is consulted on no money path.
  (E) **The SERVICE moves and the INTENT deliberately does not.** That is the entire
  mechanism: with `service_type` set, `_other_service_established` is true, so
  `route_after_rag` sends the turn to `response_generator` and the price is **answered**.
  Promoting the intent as well routes it to the collector and opens the named service's
  own four-question intake — a price question turned into a form, which is the defect
  being fixed one service along. Both halves are asserted, because a check reading only
  the service stays green with the intent promoted too.
  (F) **The answer was in hand before the first question was asked** — $695, retrieved
  on turn 1 at **0.654**. Three questions were put to a client to reach a figure the bot
  already held.
  (G) **And the obvious fix would have introduced a WRONG PRICE, which is the more
  serious half of this commit.** `_NAMED_SERVICE` tested `\brenew` before `\bpassport`,
  so **every** passport phrasing resolved to `renewal` — the work permit service —
  measured 4 of 4. A passport renewal is **$450** and a work permit renewal is **$695**,
  and `FEE_STATED_SERVICES` holds both, so the wrong figure goes out **stated** rather
  than deferred, and `ungrounded_figures` waves it through because $695 really is in the
  records. The table had reasoned about exactly this hazard for insurance
  (*"renew my insurance names both"*) and not for passports. Live before: *"how much for
  passport renewal"* → **$695**. After: **$450**.
  (H) **An existing assertion went red, and the check was wrong rather than the code.**
  *"naming another service is still a real switch"* pinned
  `_named_svc("i also want to renew my helper passport") == "renewal"` — its CLAIM is
  satisfied by any truthy answer, and the value it recorded was simply what the function
  returned. So the tripwire was **holding the defect in place instead of catching it**.
  Corrected to `passport_renewal` with its reasoning kept (§0.3).
  (I) **Five faults injected; one came back GREEN in both suites and it was the checks.**
  Widening the rule to fire on every turn rather than only a money one left all four new
  states passing — so they proved what the rule does on a money turn and said nothing
  about any other turn, where it would hijack *"her passport is expiring"* mid-hire, the
  case `_WANTS_SERVICE` guards. A second control now asserts an ordinary turn naming a
  service is left alone, and that injection goes red. Fourth time a green injection has
  been the injection's or the check's fault and not the code's.
  (J) **`intent_classifier` had no execution cover at all** until this commit, which is
  why (I) was possible. Every classifier fix in this log lives in the post-processing
  that runs on top of the model's verdict — the stickiness rules and the named-service
  corrections — and all of it was tested by calling predicates. `smoke_nodes.py` now runs
  the node with the model's verdict stubbed to what it returned live.
  (K) **Verified live against the real model.** The reported turn: *"The work permit
  renewal fee is approximately $695, and the exact amount will be confirmed"* — and the
  care question appears on **no turn of the transcript, ever**. Passport → **$450**.
  Transfer → the consultant deferral, no intake. Home leave → $400/$250 by nationality.
  The three controls are untouched: *"how much do you charge"*, *"how much does it cost
  to hire a helper"* and *"what salary should I budget"* all still reach `fee_enquiry`'s
  two questions, which is what that carve-out is for.
  **Not changed, and recorded rather than rushed:** replaying the original client's words
  after the fix, *"indonesia"* — now a reply to a message that asked nothing — was
  extracted into `helper_from_us`, whose three values are record-derived strings about
  where a helper came from, not a country. It is a mis-extraction on a turn that can no
  longer arise from this path, nobody has reported it, and it is collection gating, which
  §9.12/§9.21/§9.22 all say is not to be changed in a hurry. §9.23.
  `selfcheck_flows.py` is **507 assertions**; `smoke_nodes.py` is **112 states**.

- **2026-09-17** — **"is Polo's current Work Permit from Ming Hwee, or was she hired
  elsewhere?" — asked of a client we have never placed anyone with.** The agency
  tested the work permit renewal built earlier the same day and objected to the
  question that build added: *"chatbot should check the backend - if the user exists
  then this question didn't come, and if the user is new then also this message should
  not, because if the user is new it means the work permit is not from Ming Hwee, then
  why this question come."*
  (A) **They are right in both directions, and the second half is the one that settles
  it.** `prior_hires` counts every non-archived `placements` row on this number, and the
  transcript's client had none — no employer record at all, which is why the flow had
  just asked them their own name. **A zero is not an absence of evidence, it is the
  answer**: we cannot have placed this helper with an employer we have never placed
  anyone with. That is exactly the reading `first_time_hire` has taken since 2026-09-04
  (*"not being in the database IS the answer"*), and it carries the same accepted cost
  in the same words — a client who hired through us on a different number reads as *"no
  placement on record"*, which is a statement about our records rather than about them,
  so a consultant can tell the two apart.
  (B) **This REVERSES the note written on the field this morning**, and that note is
  corrected rather than deleted (§0.3). It argued the question had to be asked because a
  positive count says whether we placed ANYONE with them, not whether we placed THIS
  helper — `placements.candidate_id` is null on most rows, so there is nothing to match
  her against. That half is still true, and it is why the third branch exists. It was
  never an argument for asking a brand-new client, **which is most of the people this
  service is for** — the agency's own reason for wanting the distinction was that work
  permit renewal *"is not limited to existing agency clients"*.
  (C) **Three branches, and the third is the honest one.** No placement → *"hired
  elsewhere - no placement on record"*. A single live placement that names her →
  *"from Ming Hwee - placed by us"*, which is exactly as safe as the `helper_name` fill
  already riding on that same row. Placements on file but none we can pin to a helper →
  *"placed with us before - this helper not matched on file"*. Claiming her there would
  put a guess on a ticket, which is the failure `get_placed_helper` was deliberately
  made cautious to avoid (2 of 6 live rows name a candidate, and one employer holds four
  placements); asking is the question just removed. The consultant has her name on the
  same ticket and the placement list one click away.
  (D) **No branch carries a digit, and that is not tidiness.** These values reach the
  prompt as `collected_info`, which is grounding for `ungrounded_figures` — a count in
  here is a number the model may then quote at the client, the 2026-09-09 (D) shape.
  `first_time_hire` says *"2 placements on record"* and has got away with it; this one
  does not try.
  (E) **The client can still correct us**, because the fill goes in UNDER the
  extraction. *"No she is hired from somewhere else"* wins over a record that says
  otherwise. Reversed, a client correcting our own records would be filed with our guess
  — worse than the question ever was — and the merge that decides it is one character
  wide, so it is asserted by RUNNING the collector rather than by reading the line.
  (F) **The question is now unreachable on every record shape, on every flow that
  defines it** — asserted as that, derived over `SERVICE_FIELDS` rather than written
  about `renewal`, so `replacement` is covered by the same check and a flow added
  tomorrow either is or fails by name. Five record shapes, two flows, ten combinations,
  none of which leaves it to be asked.
  (G) **Seven faults injected, seven red** — the fill removed; the zero branch dead; an
  unmatchable placement claimed as ours from either side; a count leaked into the value;
  the fill placed over the client's own words; and the field dropped from `renewal`.
  **Two of the new smoke states were GREEN on the second of those and the check was
  wrong, not the code.** They asserted only that the question was absent from the prompt
  — and with the zero branch dead the field is still FILLED, by the wrong branch, so the
  question is still never asked. **A state that proves a question is gone proves nothing
  about what reached the ticket in its place.** All three branches now assert the value
  that reaches `collected_info`, and each goes red on its own.
  (H) **Verified live against the real model.** The transcript's own turn, three runs:
  *"Got it — when does Polo's Work Permit expire?"*, no Ming Hwee question in any of
  them. The control, an employer whose one placement we can name: *"Hi Ratna Choukade,
  I'm Claire, Ming Hwee's AI assistant. We have Liza Fernandez's details on record—when
  does her Work Permit expire?"* — **the whole renewal in one question**, her name, her
  file and where she came from all read rather than asked.
  The ticket label moved with the values, from *"Current helper placed by us"* to
  *"Where the current helper came from"*: the old one read *"Current helper placed by
  us: hired elsewhere"*, which contradicts itself on the line a consultant reads.
  `selfcheck_flows.py` is **500 assertions**; `smoke_nodes.py` is **107 states**.

- **2026-09-17** — **The passport expires in 5 days; the renewal takes 6 to 8 weeks;
  the bot printed both and said nothing.** From the agency's second passport-renewal
  test, on the transcript where everything else worked.
  (A) **Reproduced 2 runs out of 2 before anything was written.** The closing briefing
  reads *"It takes approximately 6 to 8 weeks."* two lines under a client who has just
  answered *"in 5 days"*, and joins them up nowhere. `passport_expiry` has been
  collected since this flow was built and goes onto the ticket under "Passport
  expires" — **nothing has ever read it.** The 2026-09-04 note that removed the urgency
  question ("an expiring passport IS the urgency, and the expiry date says it more
  precisely") was right about the data and never followed through to using it.
  (B) **Deterministic about WHEN to speak, model-written about what to say.** A coarse
  parse of the client's own words gives a rough number of days; the note then tells the
  model to compare it against the lead time it is about to quote and say so if the
  renewal would not finish first. The comparison is left to the model because it has
  both figures in the message it is writing, and the alternative — a per-nationality
  lead-time table — would be a second copy of numbers that live in the knowledge base,
  which is how two figures drift apart (§9.8).
  (C) **It FAILS TOWARDS SILENCE**, which is the whole safety of it and the
  `_heavy_workload` shape. Anything it cannot read plainly returns None and the briefing
  goes out exactly as it does today: *"next March"*, *"when the contract ends"*, *"not
  sure"* and **"27 September 2033"** — the format `contact._passport_expiry` produces
  off `biodata.passportExpiry` — are all silent on purpose. Guessing at a date and then
  calling somebody's passport urgent on the strength of it is worse than the omission
  being fixed. 19 phrasings measured: 9 flagged, 4 comfortable, 6 silent.
  (D) **60 days**, because a Filipino renewal is quoted at 6 to 8 weeks — 42 to 56 days
  — so anything past it finishes comfortably whatever her nationality, and the note
  stays out of the way.
  (E) **Three things the note forbids**, all asserted: inventing a date, a deadline or a
  faster route; promising it can be rushed or expedited beyond saying the team will see
  it is urgent, because we do not control an embassy's timetable; and telling them what
  happens if the passport lapses or what MOM will do — we hold no record of that, and
  frightening somebody with a consequence nobody has checked is worse than silence.
  (F) **Nine faults injected, nine red** — the note never appended and appended to
  every briefing; a short expiry not read as short; the threshold dropped to nothing and
  widened until it fires on everything; a vague answer guessed at rather than left
  alone; and each of the three prohibitions removed.
  (G) **Verified live**: *"It takes approximately 6 to 8 weeks. This is tight as Bella's
  passport expires in 5 days, so please send the documents to us as soon as possible and
  our team will know it is urgent."* — immediately after the timing line, with no
  invented date and no promise. The control, a passport with two years left, is silent.
  **Measured in the same transcript and NOT changed:** the bot opened one turn *"Ellena.
  When does Bella's current passport expire?"* — the client's name standing alone as a
  sentence, which reads like a form calling out a row and is the shape the 2026-09-10
  fix was written about. Re-run four times on that exact turn it did not reproduce once
  ("Thanks, when does Bella's current passport expire?"), so it is model variation
  rather than an instruction, and there is nothing to fix until it is seen again.
  `selfcheck_flows.py` is **494 assertions**; `smoke_nodes.py` is **103 states**.

- **2026-09-17** — **Passport renewal quoted a client $450 to renew their own passport,
  and asked them for a Work Permit they do not hold.** Tested on two numbers; the second
  transcript is the serious one.
  (A) **What the client saw.** *"I want to renew my passport"* → *"May I know your
  helper's name?"* → *"There isn't any helper here. I want to renew my passport"* →
  *"Got it — which country is your passport from?"* → and four questions later a full
  closing briefing: *"Here is everything for your Indonesian passport renewal: It takes
  approximately 3 working days. The cost is approximately $450. Here is what we will
  need from you: 1. Copy of your NRIC 2. Copy of your Work Permit 3. Copy of your
  passport."* That list contradicts itself on its face — somebody holding an NRIC does
  not hold a Work Permit — because it is the HELPER's document list with the pronouns
  swapped, priced at her embassy's fee, for a service Ming Hwee does not offer to that
  person at all.
  (B) **Nothing in the flow knew whose passport it was.** All 21 `passport_renewal`
  knowledge-base rows are about a helper and all four questions are written about her.
  None of that is a **test**, so when the client said there was no helper the model did
  the reasonable thing and reworded the questions. The service has no concept of an
  owner, and had none since it was written.
  (C) **The first transcript is the same gap from the other side.** After a helper's
  renewal had completed: *"Also I want to renew my passport also"*. Measured — that
  classifies as **`renewal`**, the WORK PERMIT service, because the word carrying the
  intent is "renew" — so the client was asked *"may I know whether Polo's current Work
  Permit was issued through Ming Hwee or hired elsewhere?"*, which is `helper_from_us`,
  added to that flow earlier the same day. The new field did not cause the misroute; it
  made it conspicuous. Both services are in the fix for that reason.
  (D) **Detected positively, which is what keeps it safe.** Two ways in: an EXPLICIT
  denial (*"there isn't any helper"*, *"not my helper"*, *"my own passport"*), which
  wins even when the sentence also contains the word "helper" because that is how a
  denial is written; and a CONTEXTUAL one — *"my passport"* with no helper named, but
  only once `helper_name` is already collected, because then we know her name and it
  cannot be hers. A bare *"I want to renew my passport"* on the first message is
  deliberately **not** caught: employers say that meaning their maid's, and the flow's
  own first question is what surfaces it — which is exactly how the second transcript
  reached the explicit denial. Measured on 15 phrasings, 6 caught and 9 left alone.
  (E) **Answered, not handed over**, for the reason the 2026-09-11 nationality refusal
  is not: *"we only renew helpers' passports"* is an answer we hold, and a consultant
  repeating it is the 2026-09-08 shape of waste. And it is a CONVERSATION — the branch
  remembers itself in `flagged_once`, so *"why not?"* lands there too instead of being
  met with *"May I know your helper's name?"*, while naming a helper releases it and the
  collection carries straight on. A correction needs no special case, same as that fix.
  (F) **The records are stripped from that turn, and that is the guard rather than the
  prompt rule.** `ungrounded_figures` grounds on the retrieved set, which on a
  passport-renewal turn genuinely contains *"approximately $450"* — so it would have
  passed the figure happily. With `rag_context` blanked the model is never offered it,
  and any figure it produces anyway is ungrounded and takes the whole reply with it,
  leaving the fallback. **`history_text` is deliberately NOT stripped**: the model needs
  it to answer coherently, and on the first transcript it still carries $450 from the
  helper's completed briefing — so the note forbids quoting a fee as well.
  (G) **Eleven faults injected, eleven red** — the branch never firing; the explicit
  and contextual halves separately; the follow-up memory; the release on naming a
  helper; the flag never written; the records handed back to the model; the refusal
  turned into a handover; the note's price ban and its do-not-redirect ban; and the
  work-permit flow dropped from the set.
  **Two came back GREEN and one SKIPPED, and all three were the checks.** The
  remembering injection passed because the assertion SUPPLIES `flagged_once` itself, so
  it proved the predicate reads the flag and not that anything writes it — "imported and
  never called", one field along; a smoke state now asserts the returned state. The
  redirect injection passed because the needle had been loosened to *"tell them where to
  go"* after a case mismatch, and *"Feel free to tell them where to go"* still contains
  it — a needle that survives the fault is not a check. And the handover injection
  anchored on text that does not exist.
  (H) **Verified live against the real model, six cases.** *"There isn't any helper
  here"* → *"Ming Hwee handles passport renewal for domestic helpers only, not clients'
  own passports. We can help with your helper's passport renewal or another Ming Hwee
  service."* *"why not? can you still help me"* → the same position, held. *"ok then I
  want my helper passport renewed"* → *"Got it. May I know your helper's name?"* — the
  collection, resumed. Both misrouting phrasings answered on both services. And the
  control, a Filipino helper's renewal mid-collection, is untouched: *"Got it — when
  does Polo's current passport expire?"* **No fee, no timeline, no NRIC and no Work
  Permit in any of the five refusals.**
  `selfcheck_flows.py` is **487 assertions**; `smoke_nodes.py` is **100 states**.

- **2026-09-17** — **"Hi Vaidik" to a number we hold no name for, and then "May I
  know your name?" one message later.** Reported from a live chat, on the first two
  messages of the conversation.
  (A) **The rule existed and could not reach the turn.** `info_collector` has dropped
  the WhatsApp push name from the prompt since 2026-09-08, gated on
  `service_type in NAME_FROM_RECORD_ONLY`. A client who opens with *"Hello"* satisfies
  neither half: they have not said what they want, so there is no `service_type`, and
  the turn goes to `response_generator`, which has no such rule. `_contact_block` then
  printed `- WhatsApp name: Vaidik`, and prompt rule 1c says to use the client's name
  when you know it — so the model did exactly as instructed.
  (B) **Reproduced before touching anything**, word for word against the real model:
  *"Hi Vaidik, I'm Claire, Ming Hwee's AI assistant. How can I help you?"* then
  *"I'll ask a few details ... May I know your name?"*
  (C) **Why it appeared NOW, having never been reported before.** Until 2026-09-16
  `new_hiring` filled `full_name` from the push name, so the question was skipped and
  the contradiction could not arise — the bot said "Hi Vaidik" and then never asked.
  The agency's own complaint that day (*"why chatbot is not asking the user name like
  before it is again picking name automatically"*) is what made it ask. That fix was
  right and stays; this is its mirror image, one turn earlier, and the two together are
  what a client actually sees.
  (D) **Two nodes disagreeing about whether the push name is the client's name** is
  §9.8's duplication hazard applied to a POLICY rather than a constant. It is now one
  decision, at the single point the name enters the prompt: `_contact_block` prints the
  name from our RECORDS or prints none, and the local copy in `info_collector` is gone
  with its incident note moved rather than stripped (§0.3).
  (E) **Not printed as a fallback and not named in order to forbid it.** A line saying
  *"WhatsApp profile name: Vaidik (not their real name, do not use it)"* puts the name
  in the context, and a model that wrote "Hi Vaidik" was reading it from the prompt in
  the first place — which is exactly what §8 settled for the three branches that did
  not exist. Nothing is lost: a name the client types still reaches the model as an
  answered field.
  (F) **The warmth half is asserted in both directions**, because it is a 2026-09-09
  fix and the obvious over-correction here is to stop greeting anybody. A client on
  file still gets *"Hi Ratna"* on a greeting and *"Hi Ratna Choukade, welcome back"* on
  an intake; a client not on file gets *"Hi, I'm Claire"* and is asked.
  (G) **Four faults injected, four red** — the label used as the name again; the label
  named in order to forbid it; the record name stopped reaching the model; and a node
  going back to blanking it for itself, which is the duplication the fix is about.
  (H) **Why neither suite caught it, which is the part worth keeping.** Both were green
  the moment the fix landed, because nothing covered the path. `smoke_nodes.py` had no
  `response_generator` greeting state carrying a push name, and **`e2e_services.py`
  opens every one of the seven services with the service sentence** (*"Hi, I want to
  hire a helper"*) — never with a bare *"Hello"*. So the first turn in every end-to-end
  walk IS a collector turn, where the old suppression worked. A harness that always
  starts the conversation the same way cannot see a defect that only happens when it
  starts differently. The greeting turn now has its own states, asserted on the PROMPT
  rather than the reply — checking the reply passes on any run where the model simply
  chose not to use the name.
  `selfcheck_flows.py` is **476 assertions**; `smoke_nodes.py` is **96 states**.

- **2026-09-17** — **Religion replaces the pork/beef question, by instruction, after
  the trade was put to the agency and they took it.** Their answer to the §9 note
  below: *"but i want this thing so in this case do one thing in place of this 'are you
  able to handle pork or beef' and this 'would she need to handle pork or beef?' ask the
  religion question because that is priority."*
  (A) **The concern was raised once, answered, and is not raised again.** What was put
  to them: we already hold `candidates.religion` on every live row, the employer flow
  asks nobody's religion, and the thing religion decides in a placement - pork and beef
  - was already asked of BOTH sides as a matched pair. They have decided the religion
  question is worth more than the dietary one. It is their business and their form; the
  change is made in full.
  (B) **It is a REPLACEMENT, and the options had to go with the question.** Stripping
  *"and would she need to handle pork or beef?"* from the wording alone would have left
  `no pork` and `no beef` sitting in `cooking`'s option list - and `_field_guidance`
  drops two or three options into the spoken question as examples, so the bot would have
  gone on saying *"such as no pork or no beef"* with the question no longer asking it.
  Both are out of both lists. `halal kitchen` and `vegetarian` STAY: those describe the
  client's own kitchen, which is a cooking requirement and not a question about anyone's
  faith.
  (C) **Both halves of the pairing, or a consultant matches them by eye.** The employer
  states a preference and the helper states a fact, which is what `_MATCHED_PAIRS` is
  for. `_RELIGIONS` is one tuple; his list is that plus `no preference`, hers is that
  exactly, and the assertion is that they differ **by exactly that one entry** rather
  than an exception saying "these two are allowed to disagree". Her key is `religion`
  and his is `helper_religion`, which is the 2026-09-10 rule - a shared key would carry
  an employer's stated preference into a helper's file as her own faith.
  (D) **Asked on the two flows where a helper is still being chosen** - `new_hiring` and
  `transfer_employer` - and deliberately NOT on `direct_hiring`, where the employer has
  already picked her and a preference is not something anyone can act on. Their own
  instruction asked for it in the relevant workflow *"rather than being asked
  universally"*.
  (E) **Both sides say why, and the two reasons are the same reason told to two
  different people.** `_WHY_WE_ASK` is keyed on the field key with no idea which flow is
  asking, which is exactly why the two keys are different: his says *"your household's
  practices"*, hers says *"a household whose practices you are comfortable with"*. A
  reason that talks about the client in the third person TO the client is the defect
  that pair of rules exists to stop, and it is asserted in both directions.
  (F) **The rule about a candidate inheriting an employer's reason was restated, not
  suppressed.** It asserted that no candidate key appears in `_WHY_WE_ASK` at all — but
  the hazard is a SHARED key, because a reason written for an employer is only ever read
  out to a helper when both flows use that key. `religion` exists on no employer flow,
  so it cannot inherit anything. Derived from the employer services now, which also
  makes it survive a new flow.
  (G) **And verifying it live found a reading defect in a rule five years of option
  lists had not exposed.** *"may I know your religion, such as Muslim, Christian,
  Catholic, Hindu, Buddhist, another faith, **or more than one**"*. `_field_guidance`
  appends *"they may give more than one, or something not on the list"* to every
  non-exhaustive option set — correct for `languages`, which takes four, and for
  `requirement`, which takes childcare and cooking at once; nonsense for a person's own
  faith. New `Field.multiple_answers`, false on exactly one field and asserted as such.
  **Deliberately not `options_are_exhaustive`**: that flag suppresses the whole
  invitation, and a helper whose faith is not one of the five still has to be able to
  say so. The employer's half keeps multiple, because *"Muslim or Christian is fine"* is
  a real preference.
  (H) **Eleven faults injected, eleven red** — the question removed from either side;
  the pork/beef clause restored to each; `no pork` restored to the options; either
  question stripped of its own option names; `no preference` offered to her as a faith;
  her reason replaced with his; the transfer flow losing it; a direct hire gaining it;
  and the reason removed entirely. Three initially CRASHED rather than failing by name
  and two of those were the checks, now fixed to use `.get()`. **The third still
  crashes and is left that way on purpose**: deleting `helper_religion` from
  `new_hiring` breaks `transfer_employer` at import, because `_hiring_field` reuses the
  employer's own `Field` — the same coupling recorded for `requirement` on 2026-09-16,
  and a property worth having rather than a hole.
  (I) **Verified live against the real model.** Employer: *"to help her faith fit
  comfortably with your household's practices from day one, would you prefer Muslim,
  Christian, Catholic, Hindu, Buddhist, no preference, more than one option, or another
  religion?"* Helper: *"to help match you with a household whose practices you're
  comfortable with ... may I know if you're Muslim, Christian, Catholic, Hindu,
  Buddhist, or another faith?"* — every option named on both, no "more than one" on
  hers, and the reason in the client's own sentence. Asked *"why does her religion
  matter to you?"* it answers straight. The cooking question that follows is now *"any
  particular cooking you'd want her to handle, such as Chinese, Malay, Western or a
  halal kitchen?"* — no pork, no beef.
  **The accepted cost, recorded rather than buried:** the EMPLOYER's pork/beef
  requirement is now captured nowhere. The helper's own side survives on the office
  form — `candidates.biodata.commitments.handle_pork` / `handle_beef` are two of the
  nineteen commitments every helper answers — so a consultant can still read hers, and
  `halal kitchen` remains a cooking option an employer may choose. But religion does not
  predict handling reliably in either direction, and the direct question is gone by
  instruction.
  `selfcheck_flows.py` is **471 assertions**; `smoke_nodes.py` is **92 states**.

- **2026-09-17** — **Ten things from the agency's review, and the one they circled
  was a salary band no Filipino placement could be made at.** Their list ran from
  "explain the process proactively" to the tone of one question; four of the ten are
  theirs to answer rather than ours to build, and those are in §9 rather than here.
  (A) **The question they objected to hardest asked four things and only one of them
  mattered.** *"Where is Lwin lwin Nwe currently — in Singapore, in Myanmar, working
  in another country, or somewhere else?"* Their reading is exactly right: *"That is
  the only scenario that requires a different regulated process, i.e. a transfer case
  governed by MOM requirements. Whether the helper is in her home country, unemployed,
  working in another country, or otherwise outside Singapore, does not change the
  standard placement workflow."* `helper_location` and `employment_status` are now one
  yes/no — *"Is she currently in Singapore, working under a Work Permit with another
  employer?"* — and nothing else is asked, because no other answer can change what we
  then do.
  (B) **"or somewhere else" was the options list, not the model.** The old field
  carried three, and `_field_guidance`'s non-exhaustive branch appends *"make clear
  they may give something not on the list"* — the same mechanism that produced *"or
  another country?"* on 2026-09-11. A yes/no has nothing to enumerate and nothing to
  invite. It opens with an auxiliary so `_yes_no_question` recognises it and a bare
  "no" closes it rather than being re-asked by `_BARE_YES_NO` (2026-09-08).
  (C) **`_STILL_EMPLOYED` and the route guard both moved onto it, and both got
  tighter.** The notice-period question now keys on the helper who actually has a
  release to get; the old gate could open on a helper employed overseas, for whom
  "clearance from her current employer" means something else. `_known_helper_location`
  became `_known_transfer_case`: it was a three-way field answering a two-way
  question. Verified on 12 phrasings — "yes she works for another employer now" opens,
  "no she is not working for anyone" and "she is between jobs" close, "" stays
  undecided.
  (D) **The helper's number was question THREE, and their own transcript shows what
  that costs.** *"I'm not comfortable to provide this information now."* The agency:
  *"Contact information should only be requested after the user has received the
  relevant process, timeline and applicable cost information and has shown intent to
  proceed."* Moved to last and made optional. **`full_name` deliberately stays at
  question one** — that is the client's own name, it goes on a Service Agreement, and
  five separate complaints since 2026-09-08 have been about it NOT being asked.
  (E) **The circled screenshot: *"such as SGD 500-600 or SGD 600-700?"* asked of a
  client who had said Filipino.** Both bands sit at or below the S$650 a Filipino
  helper cannot be placed below, so the question invited a budget no placement could
  be made at — and the client would have learned that from a consultant later, having
  already been asked to think in the wrong numbers. `_effective_options` drops a band
  wholly below the floor and rewrites the one that straddles it to start AT the floor,
  so a Filipino client is offered *"SGD 650-700 or SGD 700-800"* and everyone else is
  untouched. `FEE_BY_NATIONALITY`'s rule, one column along.
  (F) **The floor has to be GROUNDED as well as offered, and nothing else catches
  that.** `_field_guidance` builds the question and `grounded_options` tells
  `ungrounded_figures` which figures the reply may contain; they now read ONE function.
  Reverting only the grounding line leaves every question-level check green while the
  model is told to say S$650 and then binned for saying it — the 2026-09-09 (D) defect,
  where every budget turn was being discarded and nobody noticed because the fallback
  is a correct question. The one check that catches it reads the REPLY.
  (G) **The figures contradicted what was already loaded, in BOTH directions, in five
  rows.** The agency gave S$650 fresh and from S$670 experienced. Three live rows said
  a Filipino helper *"starts at S$570-650"* — below the floor — and that an experienced
  one is *"S$700-850+"*, above where she starts from. Corrected rather than stacked
  (the 2026-09-08 rule). **Two needles for one fact**, because the sentence is written
  two different ways: measured first, and a single needle would have corrected two rows
  of three and left the third contradicting the pair.
  **Then the sweep found two more nobody had asked about, and they were the worst
  placed** — *"(salary: S$570-850/month, timeline: 4-8 weeks)"* inside a
  nationality comparison filed under **new_hiring**, which is exactly where a hiring
  client reads it. Found by sweeping the database for the old figure AFTER the first
  three were corrected, not by the targeted search that found those three: that search
  keyed on the words "salary" and "minimum", and these two rows say neither.
  **Indonesia and Myanmar are untouched in the same sentence** — the agency gave
  figures for one country, and inferring the other two from it is the mistake §9
  records for Myanmar twice already. Retrieval after: the new row is top for 4 of 5
  employer probes at 0.686–0.778 (before: 0.586–0.652, on a row that said there is no
  minimum wage), rank 2 on the fifth, and **no sub-650 salary figure survives anywhere
  in the knowledge base** — the 19 that remain are flight costs, home-leave and
  passport fees.
  (H) **Process and timeline now come before the questions, not after.** The agency's
  flow is *"Intent → Process & Timeline → Cost/Fee → continue the workflow → live agent
  handoff"*. The opening overview has existed since 2026-09-04 and covered the three
  small-ticket services; `new_hiring` and `direct_hiring` — the two longest flows in
  the codebase — explained themselves at **neither** end. Both are in it now, with
  their own opening clause: *"a short, well-defined job we handle end to end"* is true
  of an insurance renewal and false of a 25-question first-time hire.
  (I) **And the timeline half is honestly not available on new hiring, which is a
  finding for them rather than a defect.** Their own row says *"There is no single
  answer, because it turns on your requirements and on which helper you choose"*, so
  the model correctly gives the process and no lead time. Asking for it anyway
  produced *"the exact timeline will be confirmed once we know more"* — the "it
  depends" shape the note has forbidden since 2026-09-04, costing a sentence to say
  what the client already assumed. The note now says outright that a record saying the
  timing depends on something is not a lead time, and that our filing is never
  described to a client. Measured across four runs each: the overview reaches the
  client in **3 runs of 4**, against the 2-in-4 this note has managed since it was
  written.
  (J) **The Cost/Fee step of their own flow is blocked by their own earlier
  instruction, and that is theirs to resolve.** `new_hiring` and `direct_hiring` are in
  `COST_WITHHELD_SERVICES` because on 2026-09-04 they said a new hire's price must
  never reach anyone before a salesperson has spoken to them, and
  `quotes_hiring_package_cost` enforces it whatever a prompt says. The overview is told
  not to spend its one sentence on a figure that is about to be swapped for the
  deferral line. Their point 4 already says the pricing is still to come, so both
  halves are in §9.
  (K) **Small ones.** "paperwork" is out of the direct-hire purpose note and out of the
  one direct-hire row that used it — scoped to direct hire, because rewriting rows
  nobody objected to is how a correction becomes a rewrite. And `renewal` asks whether
  the helper came from us, which is the agency's existing/new distinction; it is the
  SAME `Field` object `replacement` already asks, not a copy (§9.8), and it is not the
  banned "have you hired with us before".
  (L) **Sixteen faults injected, sixteen red — after two came back GREEN and two
  CRASHED, and all four were the checks, not the code.** One injection was a no-op: my
  patch script went through a bash heredoc, which doubled the backslashes, so the
  anchor never matched and the run reported GREEN rather than SKIPPED — the hazard
  already recorded in this session's own memory, hit anyway. The needle check counted
  the CORRECTED text, so blanking a needle outright left it green: the rule still
  installed S$650, at a string that no longer existed. It counts through `old` now,
  which is the half that has to match something. And two assertions used
  `next(...)`/`list.index(...)`, so a renamed field raised StopIteration or ValueError
  and took the harness down printing no FAIL line — **a crash tells you less than a
  red**, for the third time (2026-09-10, 2026-09-16, now). Both use safe lookups and
  fail by name.
  One more thing this round could not do and should not have faked: the assertion for
  the corrected needles cannot spell the old string out, because `selfcheck_flows.py`
  sweeps the repo for any replaced string and would catch itself — which is exactly
  what it did on the first run, the same way the phone-number sweep caught itself on
  2026-09-11.
  (M) **Verified live against the real model.** Direct hire: *"Got it — is she
  currently in Singapore and working under a Work Permit with another employer?"*, and
  no country list anywhere. Budget for a Filipino client: *"such as SGD 650 to 700 or
  SGD 700 to 800?"*; the control with no nationality stated still gets *"below $500,
  $500-600"*. Asked outright: *"A fresh Filipino helper's minimum basic salary is
  approximately S$650 per month, while an experienced helper starts from about S$670;
  I'll confirm the exact amount for her profile"* — the experienced figure presented as
  a starting point and not a price, which is what the agency asked for. Renewal: *"is
  Lwin Lwin Nwe from Ming Hwee, or was she hired through another agency?"* Direct hire
  overview: *"For direct hire, we process the MOM application, documents, insurance and
  bond."*
  `selfcheck_flows.py` is **456 assertions**; `smoke_nodes.py` is **87 states**.

- **2026-09-17** — **Home leave closes by telling them to book the air ticket, which
  is the one thing they can do while they wait.** The agency: *"After collecting the
  helper's nationality and other required details, the bot should advise the client to
  purchase the air ticket and send a copy of the ticket to us. This will allow our
  agent, once the case is assigned, to immediately prepare and submit the required
  embassy appointment/documentation based on the confirmed travel details."*
  (A) **It already ANSWERED this correctly — that is what makes it a flow defect rather
  than a knowledge one.** Their own screenshot: *"how long will the documents take to
  process before i can buy the air ticket? or can i buy the air tickets forst"* →
  *"For a Filipino helper, allow about 4 weeks because an embassy appointment is
  required. You can buy the air ticket first, as we need the ticket itinerary for the
  documents."* Right on both halves, off the records. But the client had to think to
  ask, one message AFTER the handover — so a client who does not ask books nothing, and
  the agent picks up a case they cannot start.
  (B) **`home_leave` had no `BRIEFING_AFTER` entry at all**, so it closed on the bare
  handover line: four questions, "a live agent will connect with you shortly", and
  nothing about cost, timing, documents or next steps. Passport renewal has had a
  closing briefing since 2026-09-08 and the candidate registration since 2026-09-10;
  this is the third service to get one, and the machinery was already generic —
  `briefing_due`, `BRIEFING_QUERY`, `SERVICE_BRIEFING_NOTE` and `BRIEFING_MATCH_COUNT`
  needed no change.
  (C) **Keyed on `nationality`, for the reason passport renewal is.** The documents,
  the lead time AND the price all differ by it — PH original passport plus her ticket
  itinerary, approximately 4 weeks, $400; ID copies and one form we provide,
  approximately 2 weeks, $250 — so before the nationality the only honest briefing is
  "it depends", which is the 2026-09-04 defect. It is question 3 of 4 here, so it is
  always answered and answered a turn before the collection completes, which is what
  the RETRIEVER needs.
  (D) **Measured before building anything**, because a briefing with no records is the
  2026-09-09 defect. Through the real retriever at `BRIEFING_MATCH_COUNT` 10, under
  `home_leave`: PH gets its own documents row (0.568), the timing row, the process row
  and **$400**; ID gets its own documents row (0.543), the timing row, the process row
  and **$250** — and, correctly, **no $400 anywhere in its set**, which is the
  nationality filter doing its job. No change to the query or the match count.
  (E) **The ticket itinerary is a FILIPINO document and only a date confirmation for an
  Indonesian helper.** The records list it among PH's embassy set and do not list it for
  ID, so a general "send us the itinerary, your embassy needs it" would contradict the
  document list three lines above it in the same message. The note therefore asks for
  the ticket copy as **confirmation of the dates** — true either way, and the agency's
  own reasoning — and says the itinerary is additionally a document only where the
  records say so. That is `FEE_BY_NATIONALITY`'s rule applied to a document instead of
  a price: what we hold for one nationality is not automatically the other's.
  (F) **No figure, no airline, no route, no deadline, and never when she must fly by.**
  A number here gets the entire briefing binned by `ungrounded_figures` and they lose
  the advice with it — the same reasoning as the workload note earlier today.
  (G) **Eight faults injected, eight red** — the briefing removed; keyed on a field the
  flow never collects; the note never appended; the note appended on every service; the
  "send us a copy" half dropped; the reason dropped; the PH/ID distinction collapsed;
  and the deadline ban dropped.
  **One came back GREEN first, and the control was the thing that was wrong.** The
  passport-renewal control forbade the note on a turn that still had `passport_expiry`
  outstanding — and the briefing is the CLOSING message, so that turn never builds one
  at all. It forbade something that could not have appeared either way and stayed green
  with the service gate removed outright. Made complete, it goes red. **A `_forbid_` on
  a turn that has no briefing proves nothing**, which is the "green for the wrong
  reason" shape this file has now recorded five times.
  Three of the new assertions also failed first on **line wrapping** — `"send us a\ncopy"`
  is not `"send us a copy"` — the 2026-09-16 (H) trap. Fixed with the existing `_flat()`
  helper rather than by rewording the prose to fit the check, which would have been the
  wrong way round.
  (H) **Verified live against the real model, all three nationalities.** PH: 4 weeks,
  $400, the itinerary IN the document list, and step 1 *"Please book Jenny Rose Ann's
  air ticket now and send us a copy; the confirmed travel dates let us prepare and
  submit her embassy paperwork straight away."* ID: 2 weeks, $250, the itinerary NOT in
  the documents, and *"send us a copy so we can work to her confirmed travel dates
  without waiting."* Myanmar: **no price quoted** — *"a consultant will confirm the cost
  for her embassy"* — with the ticket advice still given.
  **Measured and NOT changed:** a Myanmar home leave is given "a copy of her passport"
  in its document list, which is the INDONESIAN row's item reaching her through the
  `nationality='all'` row's "either way" clause. NRIC and work permit are grounded for
  every nationality; the passport copy is not, strictly. It is one benign document
  rather than a wrong price or a wrong deadline, nobody has reported it, and the real
  gap is that the agency has given **no Myanmar home leave content at all** — the same
  hole §9 already carries for Myanmar passport renewal, now recorded for both.
  `selfcheck_flows.py` is **422 assertions**; `smoke_nodes.py` is **79 states**.

- **2026-09-17** — **"i said both then why you didnt ask for email" — every way of
  saying both closed the gate, including the ones that said the word.** The agency
  tested direct hire, answered the channel question with *"both"*, was handed over
  without ever being asked for an address, and said so in the chat.
  (A) **`excludes` is checked FIRST, and it held the names of the OTHER channel.**
  `_WANTS_EMAIL` excluded `whatsapp`, `whats app`, `here`, `this number`, `phone`,
  `text` and `chat` — so an answer that named WhatsApp alongside email was read as a
  refusal of email. Measured across the family before touching anything: **"both",
  "both email and whatsapp", "email and whatsapp", "whatsapp and email", "email as
  well as whatsapp" and "send to both my email and here" were ALL closed.** Only
  *"email too"* survived, and only because it happens to contain no exclude word. So
  this was never about the single word "both": a client could say **email** outright
  and still never be asked for one.
  (B) **Those excludes were never needed, which is why the fix is a deletion.** An
  answer naming only WhatsApp matches nothing in this gate, and a gate with no match
  is **closed already** — verified on nine WhatsApp-only phrasings, all still closed
  with the excludes gone. What `excludes` is FOR is a negation that contains the match
  word — *"no email"* — the same shape as *"no, I don't have pets"* containing "have",
  which is the case the class docstring is written about. That is what it holds now,
  and *"only whatsapp not email"* is still correctly closed.
  (C) **`both`, `either` and `any` are answers to a two-way question that include the
  email half**, so they are matches. The leading word boundary in `_mentions` does the
  delicate part unaided: **"neither" does not match "either"**, because a letter
  precedes it.
  (D) **The question now offers it.** *"Would you prefer updates by email, or here on
  WhatsApp?"* is an either/or that hides the third real answer, so a client who wanted
  both had to volunteer a word the question never showed them — the same shape as
  landed property being in the options and never in the question, earlier the same
  day. Three options named literally, which puts `_field_guidance` on its "name them
  all" branch. Live: *"would you prefer updates by email, here on WhatsApp, both, or
  another way?"*
  (E) **One gate, three flows.** `update_channel`/`email` appear in `new_hiring`,
  `direct_hiring` and `transfer_employer` and share one `Gate` object, so the fix
  lands on all three at once — and the assertion sweeps **every flow that asks the
  question** rather than the one that was reported, which is the correction §9 has
  now forced on this file four times.
  (F) **Asserted through `applicable_fields` and by RUNNING the collector**, not on
  the gate alone. A gate that returns "open" to nobody is the "imported and never
  called" hole (2026-09-10, -16, -17); the smoke state reads the system prompt the
  model was handed and checks the email question is in it.
  Five faults injected, five red — the old excludes restored, the both/either/any
  matches dropped, the real negations dropped, the question back to either/or, and
  `both` dropped from the option list. The matches injection goes red in **both**
  suites, the predicate and the run.
  (G) **Verified live against the real model**, five turns: *"both"* → *"Got it — what
  email address should we use for the updates?"*; *"both email and whatsapp"* → the
  same; and the control, **WhatsApp alone**, still completes and is never asked for an
  address, which is the 2026-09-04 defect this gate was built for.
  **Measured and NOT changed, because it needs the gating work this file twice says
  not to rush:** a client who answers the channel question with their bare address
  (*"vd@gmail.com"*) closes the gate — `_mentions` anchors on a leading word boundary,
  so `mail` does not match inside `gmail`. The extractor usually files it correctly
  anyway, and nobody has reported it. Recorded as §9.22.
  `selfcheck_flows.py` is **415 assertions**; `smoke_nodes.py` is **76 states**.

- **2026-09-17** — **The agency's team tested new hiring end to end. Five findings, four
  of them ours, and a sixth nobody reported that the verification run found.**
  (A) **"Why is there an immediate message that says reply next day when it is during
  working hours?" — that message is not ours.** *"Thank You for your message. Our team
  will reply to you next following working day."* arrives at 1:42pm on a Wednesday,
  before Claire's own reply. Checked rather than assumed: that string appears **nowhere**
  in `app/` or `scripts/`. It is the agency's **WhatsApp Business away message**, set on
  the handset, and this repo cannot reach it — `message.is_auto_reply` exists to
  RECOGNISE such messages so an away message is not mistaken for an agent taking over,
  which is the only involvement we have. It is in §9's waiting-on-Ming-Hwee list because
  turning it off is two taps in WhatsApp Business and no amount of code will do it.
  (B) **"it does not introduce it as a chatbot but gives this reply."** The first message
  was *"hi i would like to hire a helper ... what is the process to go about it?"* — a
  PROCESS question, so `response_generator` swapped its whole instruction for
  `PROCESS_INSTRUCTION`, which says to answer as an ordered list and says nothing at all
  about introducing yourself. The clamp was not the blocker (a process turn already gets
  ten sentences); the instruction was. Exactly the 2026-09-04 collector defect, and fixed
  the same way — `FIRST_CONTACT_INTRO_NOTE` is appended to **whichever** instruction won
  the turn, because the one that loses rule 1 is always the specialised one.
  (C) **"Why will knowing my name help you in recommending a helper that suits my
  household?"** — the client's own words, and they were right. The bot had said *"May I
  know your name so we can recommend a helper suited to your household?"* The purpose
  note supplies the reason for the RUN of questions, and the first question in the run is
  the client's NAME, so the model welded the two into one sentence and produced a claim
  that is not true. The note already said to give the reason "before you ask"; *"X so
  that Y"* reads as before-you-ask and is still the wrong shape. It now says outright
  that the reason belongs to the questions as a whole, quotes the sentence that caused
  this, and says why it does not survive being questioned.
  (D) **"Option of asking landed property is missing."** It was in the OPTIONS the whole
  time and never in the QUESTION, so `_field_guidance`'s "drop two or three in as
  examples" branch picked HDB and condo and the client — who lives in a landed house —
  was never shown the one that described their home. Same fix `languages` got on
  2026-09-07 and `nationality` on 2026-09-11: the question names them, so the "name them
  all" branch takes over. **The room counts had to go for that to be possible**: with
  "HDB 1-3 room" in the list, spelling the options out reads brackets at the client,
  which is the 2026-09-10 complaint. They were redundant anyway — `home_size` has asked
  bedrooms and bathrooms outright since 2026-09-07, which is a better answer than a
  bracket. **`home_type` is out of `_DIGITS_ON_PURPOSE`: one fewer exemption**, and that
  assertion now reads "the two that carry digits".
  (E) **"Ask how many people living in household but doesn't ask the people staying and
  ages."** The count on its own cannot be matched against anything: six people is two
  adults and four children, or four adults and two elderly parents, and those are
  different jobs. `children_detail` and `elderly_detail` do ask the ages — but **both are
  gated on `requirement`**, so a household with an elderly parent and a childcare-only
  requirement is never asked about them at all. The question now asks who lives there,
  which closes that and is also what sizes the job for (F).
  (F) **"bot should highlight that one helper cannot manage all the duties assigned ...
  consider limited scope to focus rather than move on."** Six people, landed property,
  twelve bedrooms and ten toilets, two children aged 3 and 7, five dogs and two rabbits,
  childcare AND cleaning — and the bot collected every word of it and moved on without
  comment. `_heavy_workload` is deliberately conservative and **both halves must hold**:
  the scope must cover more than one kind of work AND the household must be large, by
  headcount or by the size of the home so a twelve-bedroom house counts even with four
  people in it. A big family with one clear job is an ordinary placement, and telling
  that client their job is too big talks them out of a hire we could have made — so this
  fails towards silence. Eight shapes asserted, three firing and five not, including
  "general housework and cooking", which is ONE kind of work however it reads.
  The note is advice and not a refusal: it says one helper is unlikely to cover it all
  well, asks whether they would rather focus her scope or look at more than one helper,
  and **quotes no figure of any kind** — a number there gets the whole reply binned by
  `ungrounded_figures` and they lose the advice with it. Said once, via a new
  `flagged_once` state field with `briefed_services`' shape and reasons, and recorded
  **only when the reply was not the bare fallback**, because a note a guard threw away
  must be tried again rather than filed as delivered (the 2026-09-08 `briefing_lost`
  defect).
  (G) **And the verification run found a guard breaking the reply it was protecting.**
  Running (B) live, the seven-step process answer came back as
  *"1. Consultation ... 2. 3. Interview ..."* — every line break gone and step 2 deleted.
  Two faults in `strip_handover_talk`, neither reported by anyone:
  it re-joined on `" "`, which is the same defect `clamp_reply` had until 2026-09-08 and
  it lands on the same replies; and it read *"you receive 3 to 5 matched profiles within
  48 hours"* as a promised callback time. That is the agency's own published turnaround,
  grounded in the records and passed by `ungrounded_figures`. This guard exists for
  *"Grace will call you back at 3pm"*, not for how long our own service takes. Line
  structure now survives, and inside a numbered step the TIME half only fires when the
  step also promises somebody will contact them — so *"a live agent will call you within
  2 hours"* still goes, and goes whole rather than leaving a bare "2." behind. Prose is
  unchanged, which is the case the guard was built for.
  (H) **Fifteen faults injected, fifteen red.** Both halves of `_heavy_workload`
  separately; the note not appended to the instruction; the note fired on every turn;
  `flagged_once` wiped by `_TURN_RESET`; the introduction never appended and appended
  always; the home question un-named and its brackets restored; the household question
  back to a bare count; the purpose rule removed; and four on the guard. One of the two
  workload injections **crashes** rather than failing (removing the scope test breaks the
  indentation), which tells you less than a red — its companion covers the same half
  through the assertion.
  **The instruction-level fixes are checked by RUNNING the node, not by reading the
  predicate.** `smoke_nodes.py` now captures the system prompt the model was actually
  handed (`_expect_prompt` / `_forbid_prompt`), because the workload note sets its own
  state flag whether or not anything appends it to the prompt — so without that, an
  instruction nobody sends stays green. That is the "imported and never called" hole for
  the third time (2026-09-10, 2026-09-16, now).
  (I) **Verified live against the real model**, all six turns. The process answer opens
  *"Hi Thomas, I'm Claire, Ming Hwee's AI assistant."* and then seven steps, one per
  line, turnaround intact. The name question is *"I'll ask a few details so we can
  understand your household needs and find a suitable helper. May I know your name?"* —
  the reason its own sentence, the question its own. The home question offers *"HDB flat,
  condo, private apartment, landed property, or something else"*. The household question
  asks *"how many people live in your household, and who are they, such as adults,
  elderly parents, and children?"*. And the one they asked for: *"That is a large
  household, and one helper may find it difficult to manage childcare and cleaning well.
  Would you prefer to focus her duties on what matters most, or consider more than one
  helper?"* — no figure, no refusal. The control, a three-person condo wanting childcare,
  is not lectured and simply gets its next question.
  `selfcheck_flows.py` is **408 assertions**; `smoke_nodes.py` is **73 states**.

- **2026-09-16** — **New hiring, tested as an employer: the flow never asked what kind
  of help they needed, and invented an answer instead.** Four things reported, and the
  one nobody named is the one that reached the ticket.
  (A) **`requirement` was filled with a care type the client never said, so it was never
  asked.** The opening message was *"hey i want to hire a helper"*; the extractor
  returned `requirement = "general housework"`. A filled field is never put to anyone, so
  the collection opened on *"how many people live in your household?"*, and
  `children_detail` and `elderly_detail` — both gated on it — closed with it. Seventeen
  questions later the client wrote *"one thing to flag i didnt mention what type of
  service i need then how you move forward"*, was told *"You're looking for general
  housework, including Western cooking and car washing"*, and replied *"how you will
  pretend it is general housework"*. Reproduced before touching anything: with
  `requirement` empty the first question is *"What would you mainly need help with…"*;
  with it pre-filled the first question is the household one, which is exactly what they
  got.
  (B) **The guard for this has existed since 2026-09-07 and was the wrong shape.** It
  tested the client's MESSAGE *subtractively* — "does this contain a word that is not
  hiring filler" — which is true of almost any sentence. Measured against that
  transcript it returned True for **all eighteen** of the client's messages, `10`, `HDB`,
  `600` and `google` included: a bare digit is not filler, so it survives the subtraction
  and reads as a stated care type. It only ever blocked a message made **entirely** of
  filler, which is one sentence.
  (C) **And that one sentence was defeated by one word.** *"i want to hire a helper"*
  subtracts to `""` and is correctly blocked — the exact wording of the 2026-09-07
  incident. *"hey i want to hire a helper"* subtracts to `"hey"`, which is not in the
  filler, so it passed. Same one-word gap as *"what is THE cost"* (2026-09-08), *"what is
  the FURTHER process"* and the plural *"fees"* (2026-09-10). Greetings are filler now,
  but that alone would have left `10` and `600` through.
  (D) **The message test is ADDITIVE now, and the value test is still subtractive** —
  they are answering different questions and one shape cannot serve both. Subtractive is
  right for the VALUE ("does this name work rather than restate the enquiry"), and a
  whitelist there would drop *post-natal* the first time anyone said it. For the MESSAGE
  the question is "did they mention care or housework at all", and the costs are
  lopsided: **missing a volunteered care type costs one question we were going to ask
  anyway; accepting an invented one costs a helper matched against a requirement nobody
  gave.** So it fails towards asking. 17 messages from the transcript blocked, 11
  volunteered phrasings still taken.
  (E) **`new_hiring` now asks for the client's name, reversing the note that said it
  should not.** Their words: *"why chatbot is not asking the user name like before it is
  again picking name automatically"*. It was the **last** employer flow reading the
  WhatsApp push name — the others were fixed one at a time on 2026-09-08, -09 and -10 —
  and the old note argued it should stay out because it has no existing helper to ask
  about, so it never produces *"Hi <push name> … may I know your HELPER's name?"*. True,
  and beside the point: the name on a Service Agreement and a Work Permit application is
  not a label someone set on their own profile. With it in, the set is now **every flow
  that collects a name at all**, so the check stops being a list and becomes the rule.
  The hard-coded tripwire beside it went red on this change, which is what it is for.
  (F) **SGD on both sides of the desk.** *"also not asking salary range in SGD"*. The
  2026-09-11 change put it on the helper's side only and argued the asymmetry was the
  point — *"an employer reading '$600-700' is in Singapore and cannot read it as anything
  else"*. The agency disagreed on seeing the employer flow. The **bands** carry the
  currency rather than the question alone, because `_field_guidance` reads the options
  into the spoken question: live, that produced *"such as below $500, $500-600, or
  $600-700?"* with no currency anywhere. `expected_salary` takes these same options
  through `_matched_options("budget")`, so her side moved with it and the pairing still
  offers the same words. **The digits are untouched**, because they are what
  `ungrounded_figures` grounds the reply on (2026-09-09 D, where every budget turn was
  being binned).
  (G) **Verified live against the real model, the same opening the client ran.**
  *"hey i want to hire a helper"* → *"Hi, I'm Claire, Ming Hwee's AI assistant. I'll ask
  a few details so we can find a suitable helper for your household. May I know your
  name?"* → *"Vaidik Dubey"* → *"Thanks, Vaidik. What would you mainly need help
  with—childcare, eldercare, general housework and cooking, or a combination of these?"*
  — the agency's own two-part rule, and the question that was missing, in the first two
  turns. *"childcare for my 2 kids"* fills it and moves on. The salary turn now reads
  *"below SGD 500, around SGD 500–600"*.
  (H) **Ten faults injected, ten red — after four came back green and every one was the
  check's fault, not the code's.** Two were the same hole this file has recorded before:
  the new assertions called the PREDICATE, so putting the broken call site back left
  everything green — *"imported and never called"*, which is the state
  `quotes_hiring_package_cost` was in for two days (2026-09-10). A value the extractor
  invented is something only the NODE can drop, so `smoke_nodes.py` now runs
  `info_collector` with a stubbed extraction and asserts what reaches `collected_info`.
  The third green was a probe that leant on the wrong half of the vocabulary. The fourth
  was worse: **removing `requirement` outright CRASHES at import** — `transfer_employer`
  reuses that field through `_hiring_field`, so the module raises `StopIteration`, no
  FAIL line is printed and the harness reads silence as success. Gated shut instead, it
  goes red naming the assertion. **A crash tells you less than a red**, and that is now
  twice (2026-09-10 was the other).
  **Found while fixing this, NOT changed, and recorded as §9.21:** `children_detail` asks
  *"How many children, and how old are they?"* and is filled by *"2 kids"*, so the ages
  never reach the consultant. Same shape one field along, but nobody has reported it, it
  is grounded in something the client actually said, and this file is explicit that a
  rushed change to collection gating can strand a live collection.
  **Open, and theirs:** `new_hiring` has no `BRIEFING_AFTER` entry, so it closes on the
  handover line and the client had to ask *"what is the further process"* to get the
  eight steps — which it then answered correctly. Passport renewal and the candidate
  registration both brief at the end because the agency asked for it on those flows. If
  they want the same on the biggest flow it is one entry plus a query.
  `selfcheck_flows.py` is **393 assertions**; `smoke_nodes.py` is **68 states**.

- **2026-09-16** — **The office address was in the records the whole time, and the bot
  was asking the client about a branch it had invented itself.** The agency sent the
  Chinatown outlet address, the opening hours and the MRT exit and asked for them to be
  loaded. Three of the five things they asked for were content; the other two were not,
  and the transcript is only readable once they are separated.
  (A) **"Jurong (HQ), Tampines and Woodlands" existed in the system prompt and NOWHERE
  else.** The IDENTITY block said *"Ming Hwee operates three branches"* and
  `AGENCY_INFO_INSTRUCTION` told the model that is *"our own information and you may
  state it plainly"* — so it did, unprompted, and the client reasonably asked for the
  **Tampines** address. Checked against three independent sources rather than reasoned
  about: the platform's own `branches` table holds **one** row, `CHINA TOWN` (code `CT`);
  the Client Service Agreement names one **Registered Business Address**; and the
  agency's own brief names one outlet. Jurong, Tampines and Woodlands appear in no table
  and in no knowledge-base row. **Every location failure in that transcript starts here** —
  the bot was answering a question about a place that does not exist, and *"Our Tampines
  branch is at [address not available in my records]"* is what that looks like from the
  inside.
  (B) **And the address was ALREADY retrievable, which is what a content-only fix would
  have missed.** Measured through the real path before anything was loaded:
  *"what is your office address"* **0.466**, *"where is your office"* **0.450**,
  *"can i have the office location"* **0.523** — all above the floor, all returning the
  Client Service Agreement's `EMPLOYMENT AGENCY'S DETAILS` chunk, which carries the
  address in full. The bot held it and correctly would not use a Chinatown address to
  answer a question about Tampines.
  (C) **The hours, the MRT and the directions were genuinely missing, and they failed the
  dangerous way rather than the honest one.** *"is it near an mrt station"* scored
  **0.503** and *"what are your opening hours"* **0.423**, both above the soft floor, both
  topped by **clause 6 of the Client Service Agreement** — so `_answerable()` read True,
  the widening retry never fired, and a legal clause was the top record for two questions
  it does not address. That is the 2026-09-08 replacement defect exactly (clause 3.1 was
  top for seven questions, five of them above the floor). Six rows now, filed `general` so
  every service reaches them: address, hours, weekends and public holidays, nearest MRT,
  how to get here, and visiting. After: **17 of 17 probes return an office row first, at
  0.403–0.755**, against a before of 0.000–0.523 mostly on a legal clause.
  (D) **`agency_info` was tagging the query with itself** — the 2026-09-07
  `process_question` defect, one intent along, and it was never added to that fix. Tagged
  `(agency info)`, *"how can i get there"* and *"where are you located"* put the office
  rows **outside the top 5 entirely** and handed the model five rows answering neither
  question. It is now searched **bare**, in its own branch rather than in
  `_SUBJECTLESS_INTENTS`: that set makes the in-flight service the subject, and *"where is
  your office"* during a passport renewal is not about the passport renewal. Verified: the
  office question is still answered from inside a live passport-renewal collection.
  (E) **The parked path was the one the client was actually on, and `_GENERAL_INFO` knew
  none of it.** All twelve phrasings returned False, so a hiring topic parked with an
  agent turned every address question into the holding line — which is screenshots 2 and
  3. **Fifth gap of this shape in this one pattern**: *"what is THE cost"* (2026-09-08),
  *"what is the FURTHER process"*, the plural *"fees"*, and the two documents phrasings
  (all 2026-09-10). Written wide this time — where/address/location, hours and opening
  times, the weekend and public holidays, MRT and nearest exit, getting there and
  directions, and visiting. **20 negative controls stay quiet**, including *"where is my
  helper now"* and *"where is she from"*, which is why the where-branch requires an office
  word beside it.
  (F) **The bracketed placeholder is caught by nothing, and it is not a guard's job.**
  `strip_meta_commentary` cuts a bracket only when it reads as commentary, and this one
  does not — cutting it would leave *"Our Tampines branch is at ."*, which is worse.
  Addressed at the cause, like the 2026-09-10 apology: both instructions now forbid a
  placeholder outright and say that where we are is answered rather than passed on. That
  it reached a client at all is the **second** arrival of a placeholder in front of one
  (§9.17 is the other, from a KB row), and it is recorded as §9.20 rather than guarded
  against on a hunch.
  (G) **The address lives in the RECORDS and deliberately not in the prompt.**
  `ungrounded_figures` grounds a reply on the retrieved records and on what the client
  said — never on the identity block — so a postal code stated from the prompt is binned
  and the client gets the holding line instead. Asserted both ways: no digit of the
  address is in either instruction, and every part of it is in the rows.
  (H) **Fourteen faults injected, thirteen red, and the one that stayed green did so twice
  for reasons that were the injection's fault both times.** First, *"Exit D is dropped"*
  removed the phrase from one row of the three that carry it, so the assertion was right
  to pass; re-cut across all three it goes red. Then *"the closing days are dropped"*
  replaced `public holidays` in the file and the check still passed — one of the four
  occurrences is **split across two source lines** (`"...public "` / `"holidays."`), so the
  file-level edit never changed the runtime string. That is the 2026-09-11 skipped
  injection in a new place. Injected at the runtime level it goes red. **A green injection
  is a result about the injection, not about the code** — fourth time that has held.
  (I) **One assertion went red on my own wording, and it was right.** The first version of
  the prompt fix read *"There is no Jurong, Tampines or Woodlands branch"* — naming them
  in order to deny them. §8 already settled that argument for language: the prompt carries
  no non-Latin script at all, because the strongest foreign-language signal in the context
  was **our own prompt**, and the rules describe the wrong output rather than printing an
  example of it. A model that wrote *"Our Tampines branch"* was echoing the prompt in the
  first place. It now says we have one office and names no other.
  (J) **Verified live against the real model**, the three screenshotted turns and thirteen
  more. *"can i have the office location ? for tampines"* → *"Our only office is at 101
  Upper Cross Street, #03-54, People's Park Centre, Singapore 058357, near Chinatown MRT
  Exit D."*; *"i would like to visit the outlets"* → the address, the hours and the
  closures; *"are you open on sunday"* → *"We're closed on Sundays and public holidays, and
  open on Saturday from 10:30am to 5:00pm."* **No handover on any of them, no placeholder,
  and no second branch named anywhere.** All six weak phrasings answer on the **parked**
  path too, and *"any update on my case?"* still gets the holding line, which is the
  control that matters. Four `agency_info` controls (services, who we are, introduce
  yourself, nationalities) are unchanged and none of them mentions the opening hours.
  **Measured and NOT changed:** *"what services do you offer"* now returns the
  opening-hours row at **0.380**. It is below the floor, the services list is in the
  identity block, and the live reply names all seven correctly — and it replaced clause 6
  of the service agreement at **0.435**, which was above it. A benign row below the floor
  in place of a legal clause above it is the trade going the right way, and it is recorded
  rather than tuned.
  **Needs Ming Hwee, not code (§9):** the brief said *"Find Ming Hwee Agency at Exit D MRT
  Station"* without naming the station. The rows say **Chinatown MRT, Exit D**, which is
  the station People's Park Centre sits on and matches the branch record's own name — but
  it is the one detail here that was inferred rather than given, and a client acts on it
  by getting on a train.
  `selfcheck_flows.py` is **385 assertions**; `smoke_nodes.py` is 65 states.

- **2026-09-14** — **A brand-new allowlisted number could never be answered, and the
  log said a human was on a thread no human had ever touched.** `+917999600865` was
  added, the gate came up with it, and three messages in two minutes got nothing but
  `Conversation 4432 still with a human — bot quiet until the agent has been idle 10
  min`. Read from the row rather than inferred: conversation 4432 is that number,
  `bot_status='none'`, and `last_agent_message_at()` returns **None** — nobody had ever
  been on it.
  (A) **`bot_should_reply()` answers a different question than the call site was
  asking.** It is true only for `bot_active`, so `not bot_should_reply(existing)` is
  true for **`none`** as well — and `none` is exactly what a row looks like when the
  PORTAL created it, which it does for a brand-new client because its webhook usually
  wins the race with ours. The branch returned before `get_or_create(engage=True)`
  could promote the row, so the status stayed `none`, so the next message took the same
  branch. **Permanently silent, and self-reinforcing.**
  (B) **The two gates disagreed, which is the actual bug.** `may_engage()` had already
  decided this conversation was the bot's — the allowlist passed and no agent had
  replied inside the grace window, so it returned *"no recent agent activity"*. Then a
  second, stricter test overrode it. A row nobody has claimed is one to take; a row an
  agent is on is `human_active`, and that is what this stands down for. Now a named
  predicate, `_is_paused_for_agent`, because the expression it replaced was both wrong
  and unreadable at the call site.
  (C) **Why it looked fine on every earlier tester.** `reset_conversation.py` leaves a
  thread at `bot_active`, so every number that had ever been reset skipped this branch
  entirely. The bug needs a number that is new *and* has never been reset — which is
  precisely what a fresh tester is, and what every real client will be at go-live.
  (D) **An injection came back GREEN and it was the wiring, again.** Five checks proved
  the predicate answers correctly for `human_active` / `none` / `bot_active` / missing —
  and `if False:` at the call site left all five green, because a perfect predicate
  nobody asks is the state `quotes_hiring_package_cost` was in on 2026-09-10. There is
  now a check that RUNS `handle_inbound` against a stubbed conversation and reads
  whether the row was claimed. Three faults, three red after it.
  **Nothing to clean up:** conversation 4432 stays at `none` until the next message,
  which now claims it. `smoke_nodes.py` is **65 states**.

- **2026-09-14** — **An allowlisted tester went unanswered all morning, and the
  allowlist was not why.** `+917354708111` was added to `BOT_ALLOWED_NUMBERS`, the
  gate came up with all 18 numbers, and the bot still said nothing. There was no log
  line for that number at all — which is the clue, because a number the gate rejects
  says so.
  (A) **The messages were arriving, under a LID.** Three inbound messages sat on
  conversation 3968 at 10:29:35, 10:30:10 and 10:40:48, and the bot logged an
  unresolvable LID `95786411008174@lid` at 10:29:37, 10:30:11 and 10:40:50. Three for
  three, two seconds apart each time; `GET /contacts/95786411008174@lid` then returned
  `pushname: "Kapil Puri"`, which is that conversation's own `customer_name`. The
  allowlist had never been the blocker on this number.
  (B) **`GET /chats/<lid>` is necessary and NOT sufficient, which is new.** Measured
  against the live channel within one minute of itself:
  `/chats/95786411008174@lid` → `{"type":"unknown"}`, **no phone**, while
  `/chats/917354708111@s.whatsapp.net` → `{"id":"95786411008174@lid",
  "phone":"917354708111","type":"contact"}` — the same chat, resolvable by phone JID
  and not by its own LID. The second form is useless to us: the phone is the thing we
  are looking for. And `77262519025804@lid` is worse, **404 "specified chat not
  found"**, while the list gives it as `6589466562`.
  (C) **So a miss sweeps the chat list, which has the record the single-chat endpoint
  will not give.** One sweep of 3,622 chats learned **2,544** mappings, so the second
  unresolvable client costs nothing — the tester's own lookup took 16s and every LID
  after it returned in 0.00s. Rate-limited to one sweep per 5 minutes, because a
  client on a genuinely unknown LID would otherwise sweep on every message. Verified
  end to end against the live channel: `95786411008174@lid` → **`+917354708111`**,
  `77262519025804@lid` → `+6589466562`, and `11875735592960@lid` (which already
  worked) unchanged.
  (D) **The duplicate is the trap, and it is the same one that made `/chats/<lid>`
  wrong.** A chat appears in the list TWICE — once `type: "unknown"` with no phone,
  once `type: "contact"` with one — so reading the list carelessly reproduces the bug
  it is fixing. Entries with no phone are skipped, and the first entry that HAS one
  wins.
  (E) **Three fault injections came back GREEN and every one was about the check, not
  the code.** The duplicate assertion tested only ONE ordering, so removing the
  phone-less filter stayed green (the first-wins guard covered it) — it now tests both
  orderings, each caught by a different half. The comment on that guard **described
  the wrong mechanism** and was rewritten to say what it actually does (two different
  numbers for one LID, not a phone-less one). And every fixture fitted on one page, so
  an injection that stopped the sweep after the first page stayed green while the live
  channel needs **eight** — there is now a LID on page two. Five faults, five red
  after that. Third time in four days that a green injection was the injection's
  fault; it has never once been the code's.
  **Still true, and it is the honest limit:** a LID the chat list does not carry
  either is dropped, not guessed. `smoke_nodes.py` is **56 states** (42 node states, 14 webhook checks).

- **2026-09-14** — **"Standing down" was doing half of what it said, and the other
  half wrote 145 rows.** Found while answering why the bot is silent on the live
  number (it is the allowlist, working as designed). The log line underneath is what
  gave it away:
  `Whapi could not resolve LID 95786411008174@lid ... standing down, because every
  lookup here is keyed on the number`, and then, 400ms later,
  `Bot standing down on +95786411008174: number not in BOT_ALLOWED_NUMBERS`.
  **Two stand-downs for one message means the first one did not happen.**
  (A) **`_resolve_lid` returned from ITSELF, not from the message.** It logged the
  warning and `return`ed, and `handle_payload` carried straight on into the handler
  with `customer_number` still holding the number `normalize_phone` had minted out of
  the LID. Inbound that is invisible, because the allowlist blocks the fabricated
  number and the log looks like the gate doing its job.
  (B) **Outbound there is no allowlist, and that is where the damage is.**
  `handle_outbound` has no `may_engage` call at all — it goes straight to
  `get_by_phone` and then `get_or_create`. So an agent replying in a chat whose LID
  Whapi cannot resolve **creates a `wp_chat_conversations` row keyed on a LID**.
  Measured on the live database rather than reasoned about: **145 such rows**, first
  on 2026-09-10 and still arriving (138 in one burst at 13:04–13:07 that day, then 2,
  1, 1, 3 on the days since), carrying **14 messages, 3 handovers** and 3 rows in
  `human_active`. And the split §9.16 warns about is among them, realised: LID
  `11875735592960` holds conversation **4417** while the same client's real number
  `+6598713652` holds **4032** — two threads, one person.
  (C) **The pseudo-number is not always obviously fake, which is why this survived.**
  The one in the agency's own log is `+95786411008174` — **`+95` is Myanmar's country
  code**, so at a glance it reads like a helper's number rather than a LID wearing a
  plus sign. The tell is `customer_name`: a fabricated row is named `+<its own
  digits>`, because there is no push name to use. That is how the 145 were counted
  apart from the six genuine `+62 88…` Indonesian mobiles, which are legitimately 14
  digits.
  (D) **The fix is the honest version of what the docstring already claimed.**
  `_resolve_lid` returns False and `handle_payload` `continue`s, so the message is not
  handled at all rather than merely not answered. **Asserted on BOTH handlers** — the
  old check went through `handle_inbound` only, and outbound is the side that wrote.
  Two faults injected (the old wiring restored; the failure branch reporting success),
  both red, naming the handler each time.
  **NOT done, deliberately: the 145 rows are still there.** `wp_chat_conversations` is
  the portal's table, 14 real client messages hang off those rows, and deleting
  somebody else's rows on a number we cannot identify is not this repo's call —
  §9.16 now carries it. `fix_split_conversations.py` is the tool for the 4417/4032
  pair if they want it. `smoke_nodes.py` is **48 states**; `selfcheck_flows.py` is
  unchanged at 374.

- **2026-09-11** — **The case lookup could be proved to work and never be seen
  working.** Asked how to test it. `seed_case_testdata.py` hardwired
  `+65 9000 0399` — a reserved number nobody can send a WhatsApp message from — so
  every path ended inside the script. `--phone` attaches the three test cases to a
  number a tester actually messages from, which is the whole difference between
  "`get_cases` returned three rows" and "the bot answered me about my case".
  (A) **It BORROWS an employer record rather than adding one.** If the number already
  resolves to an employer — most testers' numbers do, because the portal creates that
  row the moment it converts a lead — the cases hang off that row untouched. Two
  employer rows on one phone would be worse than no flag at all: `identify()` takes the
  first match, so the cases could sit on the row the bot does not pick and the test
  would fail for a reason with nothing to do with cases. Found with the **same** match
  function the webhook uses, because `employers.phone` is stored spaced
  (`+65 9188 4442`) and an exact comparison misses most of the table.
  (B) **The delete had to widen with it, and this is the half that would have bitten.**
  `remove()` deleted service requests by MARKED EMPLOYER — fine when the script owned
  the employer, and a foreign-key failure the moment it borrows one, because the case
  delete then hits an `employer_service_requests.converted_case_id` still pointing at
  it. The run would have stopped half way, leaving test rows on a live employer, which
  is the one outcome this script exists to avoid. Both it and the lead sweep are now
  keyed on the test CASE they reference, never on the employer.
  (C) **Verified against the live database, both shapes**, counting every table before
  and after: with its own reserved number, and borrowing a real employer. Three cases,
  three paths, the structural path still seeing only its own — then `employers 3,
  placements 10, cases 0, leads 5, employer_service_requests 1` before and after, the
  borrowed employer and its ten placements untouched.
  (D) **And what a client actually sees, run against the real model with real seeded
  rows.** *"any update on my case?"* → *"Your case is currently with our team for
  documents."*; *"what is the status of my application now?"* → *"Your application is
  currently at the documents stage."* — **no handover, and no case number, stage name or
  status read out**. An unrelated question in the same state (*"do you also handle work
  permit renewal?"*) leaks none of it. With NO case the same question still hands over,
  which is `response_generator` reading `case_summary` and is correct.
  **Worth knowing before testing:** a case question is answered from
  `matched_case_id` → `case_summary`, and `_should_identify` re-reads the identity when
  an employer has no case id on their row — so a case seeded now is picked up on the
  next inbound message with no reset. Nothing was changed about the bot itself; it
  still only ever READS the eleven `case_*` tables.

- **2026-09-11** — **"or another country?" — the bot offering the one answer it
  would have to refuse on the very next turn.** From the first candidate conversation
  on the agency's new number, minutes after the country check went live: *"Thanks,
  wooocom. Which country are you from — the Philippines, Indonesia, Myanmar, **or
  another country?**"* → *"china"* → the decline. Their instruction: *"bot should not
  ask for or another country thing in country question"*.
  (A) **The field's own written question names exactly three.** The fourth was added by
  `_field_guidance`, whose "name them all" branch ends by telling the model to make
  clear the client may give *"something not on the list"* — so this is the same shape as
  the 2026-09-07 languages defect and the 2026-09-04 bracket questions: **the prompt
  instructing the behaviour outright**, not the model improvising. Reading the field list
  and concluding the question was fine would have missed it entirely.
  (B) **And that clause is right everywhere else, which is why it is a flag and not a
  deletion.** It exists because `languages` was hiding four of its seven options from a
  Tamil-speaking household (2026-09-04, and again on 2026-09-07 when the general rule
  overrode the specific one). `requirement`, `work_scope` and the rest are examples of
  what the office works with, and an answer outside them is still an answer — the
  `Field.options` comment has said so since it was written. Her country is the one set
  where the list IS the answer space, so `options_are_exhaustive` marks that one field
  and the guidance takes the other branch: name all three, invite nothing else, and say
  outright not to add *"or another country"*.
  (C) **Checked through the real guidance builder, not by grepping for the sentence.**
  What matters is the instruction the model is handed, so the assertion calls
  `_field_guidance` and reads it — with the languages/requirement controls asserting the
  opposite, that they still invite what they do not name. Plus a tripwire: hers is the
  **only** closed option set anywhere, so a second one has to be a decision somebody
  makes rather than a flag that spread. Three faults injected, three red (the flag
  removed, the invitation restored unconditionally, and `languages` wrongly closed).
  **One of the three initially SKIPPED rather than failing** — its anchor did not match,
  because that field is built over two lines — and a skipped injection proves exactly as
  little as a green one, so it was re-anchored and run.
  (D) **Verified live, three runs of the exact failing turn**: *"Thanks, wooocom. Which
  country are you from — the Philippines, Indonesia or Myanmar?"*, no fourth offered in
  any of them; and the languages control still goes out naming all seven *"or any other
  language"*.
  `selfcheck_flows.py` is **374 assertions**; `smoke_nodes.py` is 46 states.

- **2026-09-11** — **Four things from the agency's candidate retest, and two of them
  reverse decisions this file had argued for.** Their words: *"the overall flow is good,
  but I noticed a few small issues"* — country validation, SGD, the process arriving at
  the wrong moment, and one question too many at the end.
  (A) **Only three countries, and the note here said not to do this.** The agency:
  *"The bot should only proceed with the hiring flow if the candidate is from one of
  these three countries: Myanmar, Indonesia, Philippines."* Until now her `nationality`
  was an open question with **no options**, and the note beside the matched pair said in
  as many words that constraining her to three *"would turn a Sri Lankan applicant away
  at the first question"*. That is now the intended behaviour, so the note is rewritten
  rather than left to contradict the code, and the self-check assertion that asserted the
  absence of options is inverted with its reason. **The tripwire caught it**, which is
  what these assertions are for.
  (B) **The safety of it is in the THIRD state, not the second.** `nationality_state()`
  returns supported / unsupported / **undecided**, and the unplaceable list is
  **positive** — a named country we cannot place — never "did not match the three". So
  *"Java"*, *"Cebu"*, *"from my village"* and an empty answer are simply asked again,
  and only *"India"*, *"Sri Lanka"*, *"Bangladesh"* and their kin are declined.
  **`Singapore` and `Hong Kong` are deliberately absent from that list**: a helper
  already working here, or who has worked two contracts in Hong Kong, can easily answer
  *"which country are you from"* with where she **is** — and `current_location` asks her
  that separately four questions later. The cost runs the right way round: a missed
  decline is one conversation a consultant closes, a wrong decline is a woman told to go
  away who should not have been. Naming the three **in the question** is half the fix on
  its own, because it constrains what she writes in the first place.
  (C) **The refusal is a conversation, and that is what the agency actually asked for** —
  *"the bot should be able to handle follow-up questions ... such as 'Why?', 'I want a
  job.', 'Can you still help me?'"* The branch therefore runs on **every** turn while her
  country reads as unplaceable, rather than once: `nationality` is in the checkpoint, so
  the follow-ups land in the same place and are answered against the history instead of
  drawing the refusal a second time. Live: *"why?"* → *"Because Ming Hwee recruits only
  from the Philippines, Indonesia and Myanmar, where we work with partner agencies."*;
  *"but i really want a job can you still help me"* → honest, no false hope. **And a
  correction needs no special case whatsoever**: *"sorry i meant i am in india now but i
  am from indonesia"* → *"Got it, thanks for clarifying ... may I know your age?"*, the
  registration simply carrying on. **Deliberately not a handover** — "we do not recruit
  from your country" is an answer we hold, and a consultant spending their time to repeat
  it is the 2026-09-08 shape of waste. The note forbids the three inventions that a
  refusal invites: a waiting list, a promise to call if this changes, and another agency
  by name. None of those exists in our records.
  (D) **SGD, spelled out.** *"The bot should consistently use SGD, not USD/dollars."*
  Changed on her side only, and that asymmetry is the point: an employer reading
  *"$600-700"* is in Singapore and cannot read it as anything else, while she is
  answering from Manila or Jakarta. The **bands are untouched** and still taken from the
  employer's `budget` via `_matched_options`, so the pairing still matches word for word.
  (E) **Three fields removed, which is what actually fixes the process defect.** She
  asked *"can you please tell me the further process"* at the last question and got a
  compressed, out-of-order version of the briefing with the channel question tacked on
  the end — then the real briefing one turn later. **She was told the process twice and
  the first telling was the wrong one.** `candidate_notes` goes because the agency named
  it; `update_channel` and `email` go because **she is messaging us on WhatsApp**, so
  asking which channel she would prefer is asking a question we can already see the
  answer to (their wording: *"Do not ask the communication preference again if WhatsApp
  has already been selected"* — for a helper it always has been). Both stay on every
  employer flow, where a client may genuinely want profiles emailed. 18 fields → **15**,
  and the salary answer now goes straight into the briefing with nothing in between.
  **Accepted cost, recorded not buried:** `candidate_notes` is what produced *"I do smoke
  and i can't leave that"* in their own test the day before — a real matching fact a
  consultant will now meet at the interview instead.
  (F) **And the other half, for when she asks it earlier.**
  `CANDIDATE_PROCESS_COMES_LAST_NOTE` turns a mid-collection process question into one
  sentence of reassurance plus the next question, with no numbered steps. Live: *"Yes,
  Ruru. Once we have the last few details, I'll guide you through each step clearly.
  Would you need your own room...?"* A **documents** question is deliberately excluded —
  answering that one at any point is its own agency instruction from 2026-09-10.
  (G) **The closing message offers further help**, asked for by name: *"If you need any
  further help or have any questions, please let us know."* It is rule 2's standing offer
  and this message is a handover, so it belongs — and the note says outright that it does
  not reopen the collection, which is the 2026-09-09 *"would you like to go ahead?"*
  defect.
  (H) **Verified live end to end against the real model**, eight cases: the decline, the
  three follow-ups, the correction, a supported country carrying on normally, the SGD
  question, the premature-process question, and the close — which now reads *"Thanks,
  Ruru — that is everything we need from you for now. Your registration with Ming Hwee is
  complete, and here is what happens next:"*, six steps one per line, the consultant line,
  and the offer of help. No figure anywhere.
  (I) **Eight faults injected, eight red — after one came back GREEN for a reason worth
  keeping.** The injection meant to prove the undecided state replaced `return
  "undecided"` in **`Gate.state()`** instead: three functions in `ticket.py` end on that
  same line, and the needle matched the first. So the check was never exercised and the
  run said nothing. Re-anchored on `nationality_state`'s own tail, it goes red naming all
  seven unrecognised answers. Second time in two days that a fault injection was itself
  the thing that was wrong — **a green injection is a result about the injection, not
  about the code.**
  `selfcheck_flows.py` is **369 assertions**; `smoke_nodes.py` is **46 states**.

- **2026-09-11** — **The agency's WhatsApp number changed, and the `.env` line was the
  easy half.** Asked whether updating the number on the live server was enough. Read
  against the Whapi dashboard they sent: channel **`SPRWMN-VC9N4`**, number now
  **+65 6534 2277**, and the token in `.env` is **the same token** — so this is one
  channel re-paired to a new handset, not a new channel. `WHAPI_API_TOKEN` does not move,
  and neither does `WHAPI_WEBHOOK_SECRET`, which is ours rather than Whapi's and rides in
  the URL path. **`WHAPI_SENDER_PHONE` is the only line that changes.**
  (A) **What that setting actually does, checked rather than assumed**, because the name
  invites the opposite conclusion: it drops self-chat in `parse_webhook` and stamps
  `to_number`/`from_number` on stored rows for the portal. It authenticates nothing and
  routes nothing. Had this been a new channel the answer would have been different, which
  is why §7 now says how to tell the two apart in one command.
  (B) **And then the half that is not configuration at all.** Swept the knowledge base:
  **14 live rows named the old number, 13 of them `contact_type='candidate'`** — the
  helper-rights material. Among them **`NOT EMERGENCY — Call Ming Hwee`** and
  **`27.8a If Someone in the House Touches You or Pressures You`**. A helper reporting
  abuse was being told, in simple English, to message a line the agency no longer
  answers. Nothing in the codebase could have caught that: the number is content.
  (C) **All 14 are `document_chunk` rows with no `question`, so `UPDATES` could not reach
  one of them.** §9.15 predicted this exactly — *"If one ever does surface, it needs a
  chunk-level correction path, not another `UPDATES` entry"* — and assumed it would be a
  stale transfer timeline. `TEXT_REPLACEMENTS` is that path: it keys on the TEXT, applies
  to `question`/`answer`/`content`, and **re-embeds**, for the reason `UPDATES` re-embeds.
  Idempotent by construction rather than by bookkeeping — it finds its targets by
  searching for the old string, so the second run finds nothing. Run twice, 14 edits then
  **0**.
  (D) **One row told us something we had not asked.** `Section E — My Rights & Where to
  Get Help` read *"(WhatsApp: 80119456 / Tel: 6534 2277)"* — so **6534 2277 was already
  the office telephone line** and WhatsApp has simply moved onto it, which is what the
  agency confirmed when asked (*"same number"*). A blind digit swap there produces
  *"(WhatsApp: 65342277 / Tel: 6534 2277)"* — true, and daft — so that sentence gets its
  own specific rewrite, **ordered before** the general swap. The ordering is now a rule
  rather than a coincidence: a needle contained in a LATER needle is dead, because the
  earlier rule rewrites the text the later one was looking for.
  (E) **Verified live, on the rows that matter most.** Through the real retriever and the
  real model as a candidate: *"my employer has not paid my salary who do i call"* →
  *"Please WhatsApp Ming Hwee at +65 6534 2277"*; *"someone in the house is touching me
  what do i do"* → the police line first, then a live agent; *"what number do i contact
  ming hwee on"* → *"6534 2277"*. Swept the whole KB for Singapore phone numbers
  afterwards: **one number, 24 mentions, all of them the new one.**
  (F) **The repo named it too**, and that is swept rather than listed:
  `scripts/TEST_SCRIPT.md` told a tester to message the old number, and three parser
  fixtures used it to stand for "us". The check reads the needles **from** the loader, so
  it generalises to the next replacement — and the first version spelled the digits out
  in its own comment and caught itself, which is the right answer to the wrong question.
  (G) **One injected fault came back GREEN and the check was right.** The ordering
  assertion was stated backwards on its first run — it flagged the correct arrangement —
  and the injection that was meant to prove it moved the wrong rule, so neither the check
  nor the test of the check meant anything. Both corrected; injecting the real hazard
  (the short general needle first) now goes red naming the pair. Five faults, five red.
  **Not done, and it is theirs:** the portal is subscribed to this same channel, so it
  needs the same look-over; and Whapi's safety meter flags *Lifetime of phone number —
  Needs Attention*, which is ordinary for a fresh number but means it is more ban-prone
  under heavy outbound volume in its first weeks.
  `selfcheck_flows.py` is **354 assertions**; `smoke_nodes.py` is 43 states.

- **2026-09-10** — **Third pass as a job seeker: two questions she asked twice, a fee
  the agency has now put a number on (none), and a guard missing from a whole reply
  path.** Their words: *"if the bot knows the documents required, then why didn't it
  tell me when I said 'Tell me the documents I needed'"*, *"at this point if the
  candidate is asking 'Are there any fees?' the bot has to tell them there is no
  fees"*, and *"the documents needed response should be in a list, like 1, 2, 3, not in
  this raw message"*.
  (A) **The same question, asked twice, answered once — and the deterministic net
  caught neither phrasing.** *"Tell me the documents I needed"* got *"I'll check with
  the team and come back to you shortly."*; two messages later *"No i ask for what are
  the documents I required"* got the full correct answer, off records that had been
  there the whole time. Measured before touching anything: **both** phrasings were
  `False` on `asks_general_info` (does a parked topic answer this?) **and** on
  `asks_for_process` (may the answer be a list?). So the turn that worked was the
  classifier happening to return `document_question`, and the net that exists precisely
  for when it does not was blind to both. The old alternations wanted *"what documents"*
  adjacent — *"what ARE THE documents"* missed — or *"documents needed"* adjacent —
  *"documents I needed"* missed — and the imperative branch knew only about a process,
  because it was written for *"tell me the process"* on 2026-09-10 and nobody asked it
  about documents. Third time this exact shape has cost a client an answer: *"what is
  THE cost"* (2026-09-08), *"what is the FURTHER process"* (2026-09-10).
  (B) **One definition, read by both, rather than the same words typed into two
  files.** `_DOCUMENTS_QUESTION` lives in `guards.py`; `asks_for_process` and
  `asks_general_info` both call it. Those two disagreeing about one sentence is what
  produced a holding line and then, on the phrasing that did get through, a paragraph
  — because the second detector missed it too, which is (C). §9.8 is the reason it is
  shared and not copied.
  (C) **And that is why the answer was a wall of text.** The reply that did land read
  *"For your application, we need a copy of your passport, medical report and school
  certificate..."* — correct, and one paragraph, because `asks_for_process` was False so
  `PROCESS_ADDENDUM` never applied and the two-sentence path did. Verified live after:
  the same sentence now returns a lead-in, four numbered items one per line, and a
  closing sentence — **including when the classifier returns `other`**, which is the
  half that was luck before.
  (D) **The fee question was lost to a missing letter.**
  `\bis\s+there\s+(?:a|any)\s+(?:fee|cost|charge)\b` cannot match *"fees"* — there
  is no word boundary inside it — so *"is there any fee"* was answered and *"Is there
  any fees I need to pay"* was handed to a human. `do i have to pay any fees` and
  `what fees do i need to pay` matched nothing either.
  (E) **What a helper pays us is now a fact, not a gap — and it is worded around the row
  that was already there.** This had been an open item in §9 since the day before. The
  agency's answer is *no fee*, so there is a row for it, `general` + `candidate`.
  **The care is in what it does NOT say.** `27.1a Your Placement Loan` is also
  `contact_type='candidate'` and tells her *"Often you do not pay cash — instead, money
  is taken from your salary for the first months"*, listing **"Ming Hwee?"** among the
  possible creditors. A flat *"there are no fees at all"* would contradict a row she can
  retrieve in the same breath, which is §9.14 in a new place. So the row says exactly
  what the agency said — she pays **us** nothing — and routes any loan question to a
  consultant, which is what the loan row itself instructs. No figure appears in it, and
  that is asserted. Measured after loading: *"Is there any fees I need to pay"* **0.561**,
  *"do i have to pay any fee"* **0.597**, *"do i need to pay money to ming hwee"*
  **0.763**, top row every time, and it beats the employer's direct-hire cost comparison
  that used to win at 0.488. Live: *"No, you do not need to pay Ming Hwee any fee to
  register, apply, attend an interview or get placed."*
  (F) **The closing briefing landed as a non-sequitur, and then the bot disowned it.**
  The last question was *"Would you prefer updates by email or here on WhatsApp?"*, she
  answered *"Here"*, and the next thing she read was the numbered hiring process. She
  wrote *"Here I mean WhatsApp why did you tell the process"* — and the reply was
  *"Sorry, Ruru, I misunderstood — you meant WhatsApp for updates, not that you wanted
  the hiring process."* Nothing had been misunderstood: that briefing is the closing
  message the agency asked for on 2026-09-10. The message simply never said her
  registration was **finished**, so a list of steps arriving on the back of a one-word
  answer read as a mistake. Fixed at the cause: the opening line now does two jobs.
  Live after: *"Thanks, Ruru — your registration is complete and that is everything we
  need from you for now. Here is what happens next:"*, then six steps, then the
  consultant line, and no figure anywhere. The apology itself is recorded as §9.19
  rather than prompted against — it is written a turn later by a node with no way of
  knowing the message was deliberate, and a broad "never disown an earlier reply" rule
  would also suppress genuine corrections.
  (G) **Running the employer controls found a defect nobody reported, and it is the
  worst thing in this commit.** With a **hiring** ticket parked, *"Is there any fees I
  need to pay"* came back *"The approximate total service fee and third-party costs are
  $4,225, with a combined total of about $4,285."* — a new hire's price, which has been
  forbidden before a salesperson speaks to the client since 2026-09-04. Every guard
  passed it, correctly: those figures **are** in Form A, so `ungrounded_figures` waves
  them through — that is the entire reason `quotes_hiring_package_cost` exists
  separately. It was wired into `info_collector` and `response_generator` and never into
  `blocked_topic_responder`, which is the path used **after** the handover — i.e. the
  exact moment the rule is about. Not caused by this round's changes: the intent alone
  already made that turn answerable. Now first in that node's guard chain, so the client
  gets the deferral, which says why, rather than the bare holding line.
  (H) **A check that was green with the guard switched off.** The new assertion asked
  whether every reply-writing node *imports* the guard — derived from which nodes ground
  a reply, so a fourth path cannot reopen the gap. Injecting `if False:` left the import
  in place and both scripts stayed green: **imported and never called is precisely the
  state that guard had been in.** `smoke_nodes.py` states can now name the reply the
  model would have written (`_stub_reply`) and what the reply must contain
  (`_expect_reply`), so that state executes the guard and reads the result. Seven faults
  injected, seven red — the first version of this list was six red and one green.
  (I) **Employer controls, all unmoved or improved.** New hiring, passport renewal and
  transfer documents questions now come back as numbered lists on phrasings that
  previously fell through entirely; passport renewal still quotes its own **$450**
  (`FEE_STATED_SERVICES` is untouched); the helper's fee row is `contact_type='candidate'`
  so an employer can never retrieve it.
  **Found, measured and deliberately NOT changed**, all three in §9: an unfilled
  `[INSERT — Ming Hwee to complete before launch]` placeholder sitting in a live
  candidate-facing row (§9.17); the candidate consent-form preamble outranking her own
  journey rows, with both of hers still in the set and the live replies using hers
  (§9.18); and the apology above (§9.19).
  `selfcheck_flows.py` is **349 assertions**; `smoke_nodes.py` is **43 states**.

- **2026-09-10** — **Retested as a job seeker: a cooking question she never invited,
  and no explanation of what happens next.** Their words: *"when the employee says that
  she can work in elderly care and childcare, the bot should not separately ask about
  cooking ... Also, the bot did not explain the next steps/process to the candidate."*
  (A) **The cooking question presumed an answer she never gave**, and she said so:
  *"but i am not going to do cooking work then why asked me cooking related question i
  am applying for childcare and eldercare jobs"*. Cooking is now one of the DUTIES she
  is asked whether she is willing to take on, in the agency's own words. The detail
  question — which cuisines, and pork or beef — survives, because the EMPLOYER is asked
  it and it has to be matchable, but it is **gated**, the same shape as `pets` →
  `pet_detail`.
  (B) **Gated on `work_scope`, and the first attempt is why.** Keying it on the duties
  answer was tried and measured: `Gate` matches on substrings, so *"no i dont want to
  cook, only the window cleaning"* contains "cook" and opened it — asking the cooking
  question of someone who had just refused it in writing, which is the complaint again.
  Catching that needs a list of every way a person writes a negation, which is the trap
  the note on `Gate.excludes` describes for pets. `work_scope` has a controlled
  vocabulary, so the test is decidable. **Accepted cost, recorded rather than hidden:** a
  childcare-only helper who volunteers in the duties answer that she would also cook is
  not asked which cuisines. A consultant can ask her; that is the right way round.
  (C) **"The bot did not explain the next steps" was three defects stacked, and the
  first is the one nobody would have found by reading.** Counted: **27 rows carry
  `contact_type='candidate'` and every one is rights, behaviour or settling-in advice**
  — what she is owed on food, rest days, her passport, who to call in an emergency.
  There was nothing at all about the journey she is on. Measured through the real
  retriever: `candidate_new_hiring` is not a `service_type` any row uses, so
  `_labelled_filter` narrows her to `general` (the §9.15 shape, one service along), and
  the top match for *"what is the process"* was the **candidate application checklist**
  at 0.440; *"what happens next"* returned *"I am applying of my own free will, without
  being forced"* at 0.426; *"what is the further process I have to follow"* returned
  **"Do I need to attend a course before hiring a helper?"** — an employer's question
  answered to a helper. Every one **above** the floor, so `_answerable()` read True and
  the widening retry never fired. Six rows written for her: what happens after she
  registers, the documents she provides, the interview, what happens once an employer
  chooses her, arrival, and how long it takes. **Rewritten, not copied** — every fact is
  already in the KB on the employer's side and is re-expressed from hers.
  (D) **Filed `general` + `candidate`, and the alias was measured and REJECTED.** Pointed
  at `new_hiring`, *"what is the process"* returns *"What is the process for **hiring** a
  new helper"* (0.455) and the documents question returns *"What documents do I need to
  provide **to hire** a helper?"* (0.584) — both `contact_type='all'`, both written to the
  employer, and both would have told a job seeker to produce her NRIC and her income tax
  assessment. `general` is in scope for every service, so her rows are reachable with no
  routing change at all, and `candidate` means an employer never sees them — so none of
  this can displace an employer's own row, which is the collision the transfer checklist
  had to be reworded for. **Six employer controls re-measured, every one unmoved.**
  (E) **And the reason SHE got a holding line was none of the above.** With the rows
  loaded it still failed, and the diagnosis is worth keeping: `effective_contact_type`
  puts a master record above anything one message says — rightly — but the tester's
  number is on file as an **employer**, so `contact_type` narrowed her search to employer
  rows and **all 27 helper-facing rows were invisible to her**. *"What is the process"*
  came back at **0.397**, four thousandths under the 0.40 floor. As a candidate the same
  question scores 0.437 and returns her own row. `_retrieval_audience` reads the
  candidate's shelf whenever the flow in hand is a candidate service — the service key is
  the stronger evidence, being the questionnaire we have been putting to her for a dozen
  turns. **Retrieval only**, exactly like `_RETRIEVAL_ALIASES`: the lead, the ticket and
  every master record are untouched. This is not only a tester's problem — a helper
  messaging from the household phone produces the identical state.
  (F) **The closing briefing quoted her $450, and the guard is what caught it.**
  `SERVICE_BRIEFING_NOTE` is written for somebody buying a service and **requires** a
  cost section, so pointed at a registration it did as it was told and offered the
  passport renewal's fee as the price of applying for work. `ungrounded_figures` binned
  the whole reply and `briefing_lost` logged it, so what she would have seen is the bare
  handover line — the 2026-09-08 lost-briefing signature. Two causes: the note, and
  `BRIEFING_QUERY` literally containing *"how much does it cost"*, which matches
  `_PRICE_QUESTION` and **drops the service filter**, which is how another service's
  fee was in reach at all. She now has her own note and her own query, and the note
  forbids every figure outright — no fee, no salary, no deduction — because **there is no
  helper-side fee anywhere in the knowledge base**, so every number within reach belongs
  to somebody else. It also forbids promising her a job or a date for being matched.
  (G) **A condition I added and then took back out.** `_briefing_turn` was given a
  "collection nearly done" test to stop the briefing query hijacking retrieval for the
  nine optional turns of the new flow. It broke an existing assertion, and looking at why
  showed the change was worse than the thing it fixed: if a client answers two fields at
  once, the briefing turn arrives with no records and the briefing is silently lost,
  which is the 2026-09-09 defect. The hijack is benign by comparison — those are turns
  where she is plainly answering, a question from her stands the briefing down already,
  and the rows are only used as grounding. Reverted, with the trade-off written at
  `BRIEFING_AFTER` rather than left as a silent choice.
  (H) **Verified live end to end.** The closing message now reads *"Here is what happens
  next, Muang:"* followed by eight steps one per line, nationality-correct (*"our partner
  in Indonesia"*), a closing sentence, and no figure anywhere. On the parked path the
  exact turn that failed — *"what is the process"* — returns her eight steps; *"what are
  the documents required"* returns **her** documents rather than an employer's NRIC; and
  *"any update on my application"* still gets the holding line. The duties question goes
  out as *"Would you also be willing to do duties like cooking, high-rise window
  cleaning, car washing, gardening, grocery shopping, or hand-washing laundry?"* and a
  childcare-and-eldercare helper is never asked about cuisines.
  Eight faults injected, eight red — and two of them exposed a check that **crashed**
  rather than failing, which tells you less than one that goes red; that assertion now
  uses `.get()` and names itself.
  The loader is a no-op on two consecutive runs. `selfcheck_flows.py` is **333
  assertions**; `smoke_nodes.py` is **40 states**.

- **2026-09-10** — **Tested as a job seeker: the candidate flow read her name off
  WhatsApp and then ended after nine questions.** The agency's words: *"bot didnt ask
  the name at first like all services then it should greet after taking name with
  followup question as flow has also it didnt ask for the age and any other question
  that are needed it end the conversation by taking few details"*.
  (A) **The name half is the same defect for the fifth time, and the rule written on
  2026-09-10 to stop it could not see this flow.** That rule is derived from
  `EMPLOYER_LEAD_SERVICES` — correctly, for what it covers — and a job seeker is not in
  that set, so the sweep passed while the flow opened *"Hi Vaidik Dubey, I'm Claire ...
  Which country are you from?"* with no name question at all. Filed under
  `NAME_FROM_RECORD_ONLY`, which behaves differently here on purpose:
  `get_record_name()` reads `employers` and a helper has no employer record, so
  `record_name` is **always** empty and the question is **always** asked. That is the
  right outcome — this is the name that goes on a Work Permit application, and a
  WhatsApp display label is not it. A helper who gave us her name on an earlier
  enquiry is still greeted rather than asked: that comes off `leads_candidate.full_name`
  in `_known_fields`, which runs before the push name is ever considered. The rule is
  now asserted from **both** sides — `CANDIDATE_LEAD_SERVICES` as well.
  (B) **The missing questions were an asymmetry, and it is measurable.** The EMPLOYER is
  asked 25 questions about the helper they want — her age and experience, the languages
  spoken at home, whether she would have her own room, whether she can handle pork or
  beef, which extra duties are needed, how rest days would work, what they would pay.
  The HELPER registering was asked **9**, six of them identity and logistics. So a
  consultant holding a hiring ticket that reads *"no pork, sharing with a child, weekly
  day off, around $600, window cleaning needed"* had, on her side of the desk, her
  country, her work scope and her years — and had to ring her back for the rest. This is
  the 2026-09-04 exercise (*"the employer flow now asks what the candidate form
  profiles"*) run in the one direction it was never run in. **9 fields → 18**, 17
  questions asked in practice, and the eight that identify and place her stay first so a
  helper who stops answering has still told us the things that matter most.
  (C) **Asserted as a RULE, not as the list of fields that were missing.**
  `_MATCHED_PAIRS` maps each employer question about a helper to the one she is asked
  about herself, and the self-check fails when one side gains a question and the other
  does not. The option lists are taken FROM the employer's `Field` rather than retyped
  (`_matched_options`), for the reason `_hiring_field` exists: *"eldercare"* against
  *"caring for the elderly"*, or *"$600-700"* against *"600 to 700 dollars"*, is a match
  made by eye — which is what the note on `work_scope` has said since that field was
  written. **`preferred_nationality` is the one pair that deliberately cannot share a
  list**, and it is named rather than skipped: an employer picks from the three
  nationalities we place plus "no preference"; a helper states the country she is
  actually from, and constraining her to those three would turn a Sri Lankan applicant
  away at the first question.
  (D) **Every new key is new on purpose.** `languages` and `budget` are in
  `_PORTABLE_ACROSS_SERVICES`, so reusing them would carry an employer's *"Mandarin
  spoken at home"* into a helper's file as a language **she** speaks — the same trap the
  direct-hire flow avoided with its `helper_` prefix, from the other side. Her notes are
  `candidate_notes` and not `additional_notes` for a related reason: `_WHY_WE_ASK` is
  keyed on the field key with no idea which flow is asking, and that entry reads *"so
  anything that matters to them is agreed with THE HELPER up front"* — said to the
  helper herself, a sentence about somebody else. Both are asserted.
  (E) **Deliberately NOT asked, each for its own reason.** Her health and any illness:
  `biodata.health` holds it and the MOM medical examination is what establishes it, so a
  self-report over WhatsApp is neither reliable nor ours to collect. Her passport number:
  Rule 4a, the same reason `passportNo` is never read out of biodata even though it sits
  beside the expiry we do read. Marital status and children: on the form, but the
  employer flow asks no question they would be matched against, so they fail the rule in
  (C) — the office takes them on the registration form.
  (F) **The bracket sweep was widened from the seven services to every service there
  is**, because the seven ARE the agency's employer-facing list and a candidate flow was
  outside it — the same "written for the set that was reported" shape that row was
  created to fix, one level up. Measured before widening: only `expected_salary` is new,
  and it earns its digits for exactly the reasons `budget` does (the bands are salary
  bands, and they are the grounding `ungrounded_figures` reads), so it is named in
  `_DIGITS_ON_PURPOSE` rather than quietly allowed.
  (G) **Two of the new assertions were wrong about correct code, and the run caught
  them** — the nationality pair above, and one requiring every matching question to be
  optional when her country, her scope and her age are deliberately not. Both are now
  stated as decisions with their reason, which is the 2026-09-09 (C) lesson: a check that
  fails on correct code is noise, and noise is how a real failure gets ignored.
  (H) **Verified live against the real model, both halves and both directions.** A new
  number gets *"Hi, I'm Claire, Ming Hwee's AI assistant. May I know your name so we can
  match you with the right employers?"* and, on the very next message, *"Thanks, Siti.
  Which country are you from?"* — the agency's own two-part rule. A helper already on
  file is greeted rather than asked (*"Hi Siti Rahayu, I'm Claire ... May I know your
  age..."*). The matching half runs (*"which languages do you speak, and how well?"*),
  and the ticket a consultant receives now reads **Age / Languages she speaks / Cooking
  she can do / Extra duties she will do / Comfortable with pets / Room / Rest days she
  wants / Salary she is looking for** beside the employer's own headings.
  The five new assertions were proved by injecting five faults — the flow dropped from
  the name set, the age question removed, an option list retyped instead of derived, her
  notes filed under the employer key, and the salary bands renamed past their allowance
  — and each went red naming the problem.
  `selfcheck_flows.py` is **311 assertions**; `smoke_nodes.py` is **39 states**.

- **2026-09-10** — **"the bot is not telling the process" on home leave — and the
  process was in the knowledge base all along.** The agency asked me to check whether it
  was there and to load it if not, and sent the full six steps. It is there, and the
  stored row already says all six of them: intake and nationality, checking embassy
  appointment availability and the lead time (PH 4 weeks / ID 2 weeks), the documents by
  nationality, the endorsement forms and signatures, **the levy waiver and the deferred
  six-monthly medical**, and the flights and the return. Nothing was loaded — a second
  copy is how two rows drift apart (§9.8), and `selfcheck_flows.py` now asserts the six
  are present so nobody "fixes" this by adding one.
  (A) **The defect was that the bot would not USE it.** On a parked topic
  `_answerable()` requires the intent to be one of `KB_QUESTION_INTENTS` **or**
  `asks_general_info()` to match the message. Both missed, which is why the documents
  question one message later was answered in full and this one was not:
  the classifier returned **`intent=home_leave`** — the SERVICE, not a question type —
  and the deterministic net wanted *"what is (the) process"* with nothing in between,
  while the client wrote *"Ok but tell what is the **further** process"*.
  (B) **On its own, "what is the further process" classifies correctly** as
  `process_question`. It is the *"Ok but tell"* preamble that tips the model — which is
  the entire argument for having a deterministic net underneath it, and the net had a
  gap. Exactly the 2026-09-08 failure, where this pattern required *"what is THE cost"*
  and *"Ok what is cost"* was handed to a human for a $450 answer.
  (C) **Fixed by allowing an adjective and an imperative**: `further`, `next`, `whole`,
  `entire`, `full`, `complete`, `overall`, `remaining`, `rest of the`, plus
  *"tell me the process"* / *"just tell the steps"* / *"what are the next steps"*.
  `_CHASING_STATUS` still gates the whole thing, so a real chase is unaffected — verified
  in both directions.
  (D) **Verified live on the exact failing turn**, with the intent the classifier really
  returned: it now answers with the six steps, one per line, lead-in and closing sentence
  — and *"any update on my case"* still gets the holding line.
  (E) **And a new assertion was, again, green for the wrong reason.** "A chase is still a
  chase" listed six phrases, none of which reaches `_GENERAL_INFO` at all, so it passed
  whether or not the chase guard existed. It now also tests a COMPOUND — *"any update?
  and what is the cost"* — which hits both patterns, so deleting the guard flips it.
  Second time in one day that injecting the fault found an assertion proving nothing.
  **Noticed while doing that and NOT changed:** that compound is currently held as a
  chase, so the cost question inside it goes unanswered. Arguably the same class as the
  defect above; not reported by anyone, and the guard is there for a reason, so it is
  recorded rather than tinkered with.
  `selfcheck_flows.py` is **300 assertions**; `smoke_nodes.py` is 36 states.

- **2026-09-10** — **The name rule closed across every flow that asks about a helper,
  and asserted as a rule instead of a list.** Shown the three flows the entry below
  recorded as still open, the agency's answer was to close them: *"fill that gap in all
  of these three services as well ... in direct hiring also if this gap is there"*. It
  was: `direct_hiring`, `insurance` and `transfer_employer` all ask `full_name` FIRST and
  all three had it pre-filled from the WhatsApp profile, so the question was skipped and
  the flow opened by greeting the client with a label they set on their own account and
  then asking about their helper.
  (A) **That is the whole shape of the complaint, and it has now arrived four times** —
  passport renewal (2026-09-08), renewal and home leave (2026-09-09), replacement and
  now these three (2026-09-10). *"May I know your current helper's name?"* reads as
  though we already know who the client is, when all we know is a WhatsApp display name.
  (B) **Verified live on all three, both ways.** A new number is asked
  (*"...May I know your name?"*) and greeted on the very next message (*"Thanks, Vaidik.
  May I know the full name of the helper you would like to hire?"*), and a client on file
  is greeted rather than asked (*"Hi Ratna Choukade, I'm Claire..."*). No other change:
  `_contact_block` already drops `customer_name` for this whole set when no record name
  exists, which is the 2026-09-08 fix that stopped the model saying "Hi Vaidik" and then
  asking for the name.
  (C) **The check is now a RULE, not a list.** *"No employer flow asks for a helper's
  name while reading the client's own off WhatsApp"* is derived from
  `EMPLOYER_LEAD_SERVICES`, so a flow added tomorrow cannot reopen the gap — proved by
  injecting a new service that asks a helper's name and watching it go red by name,
  rather than by reading the assertion. The hard-coded list of the seven stays alongside
  it **on purpose**: it is the tripwire, and it has already caught one field-set change
  it was written for.
  (D) **`new_hiring` is deliberately still out**, and is now the only employer flow
  reading the name off WhatsApp. It has no existing helper to ask about, so it never
  produces the shape that drew all four complaints, and filling the name there is itself
  the 2026-09-01 fix ("stop asking for a name it just used in its greeting"). Asserted
  explicitly so it reads as a decision rather than an omission.
  `selfcheck_flows.py` is **294 assertions**; `smoke_nodes.py` is 36 states.

- **2026-09-10** — **A replacement asks the client their name instead of reading it off
  WhatsApp — the same request, in almost the same words, for the third time.** The
  agency, retesting after the two fixes below: *"i also want the chatbot to ask name of
  user before asking helper name and then greet by name and then with followup question
  of helper name like other flows"*.
  (A) **It was the push name, and the live row proves it.** The flow opened *"Hi Vaidik
  Dubey, I'm Claire ... may I know your current helper's name?"* — read as a greeting it
  looks right, but conversation 3766 has `matched_employer_id` **NULL**, so there is no
  employer record and no record name. That name came off the WhatsApp profile, which is
  the 2026-09-08 passport-renewal complaint exactly: a label the client set on their own
  account, used as the name that goes on the Replacement form.
  (B) **It was left out of `NAME_FROM_RECORD_ONLY` deliberately on 2026-09-09**, on the
  reasoning that *"nobody has objected to the push name on these two"*. They have now.
  The comment saying so has been replaced rather than left to contradict the code.
  (C) **Verified both halves, live.** A number with no record now opens *"Hi, I'm Claire,
  Ming Hwee's AI assistant. May I know your name so we can match you with the right
  replacement service?"* and, on the very next message, *"Thanks, Vaidik. May I know your
  current helper's name?"* — the agency's own two-part rule. A client on file is still
  greeted rather than asked (*"Hi Ratna, I'm Claire..."*), and a returning one still gets
  *"Hi Ratna, welcome back"*.
  (D) **Three flows still have this gap, and they are recorded rather than quietly
  changed.** `direct_hiring`, `insurance` and `transfer_employer` all ask for a HELPER's
  name while taking the client's own off the WhatsApp profile — the exact shape objected
  to twice now. They were not what the agency tested, and `direct_hiring` in particular is
  a ten-field intake they have signed off, so changing it unasked is not this session's
  call. `selfcheck_flows.py` asserts that list **by name**, so it is a decision on the
  record rather than an oversight, and a fourth complaint has its answer ready.
  (E) **The existing tripwire did its job.** Adding `replacement` to the set turned the
  2026-09-09 assertion red on its hard-coded list of three — which is what that assertion
  is for, and why the counts in these entries are worth keeping honest.
  `selfcheck_flows.py` is **293 assertions**; `smoke_nodes.py` is 36 states.

- **2026-09-10** — **The replacement flow, tested end to end now that the bot can see
  who is messaging it. Two defects, and the one nobody reported is the worse one.**
  (A) **A documents answer arrived as a wall of text.** The agency's screenshot: the
  *process* answer came out as a properly broken-up list, and the *documents* answer one
  message later — same conversation, same parked path, same template — arrived as a
  single paragraph with `1. ... 2. ...` buried inside it. Nothing was stripping the line
  breaks (`clamp_reply` has sliced rather than re-joined since 2026-09-08); the model
  simply was not told to put them in. `SERVICE_BRIEFING_NOTE` has carried
  *"Every numbered item goes on ITS OWN LINE, with a real line break between them"*
  since 2026-09-08, when exactly this reached a client — and **neither of the two general
  answering paths ever got it**. That is the same "written for the one flow that was
  reported" shape §9 has already forced twice. Both now carry it; three live runs, three
  correctly formatted lists.
  (B) **The ticket said "Wants in the replacement: replace her", and that field was never
  asked.** CB-2026-0006. The client wrote *"I have not decided yet but I don't want her
  anymore you do whatever you want just replace her"*, the extractor filed
  `replacement_preferences = 'replace her'`, the field looked answered, and the
  collection went straight from the timeline to the handover. So the one field that
  exists to tell a consultant **who to look for** reached them saying nothing, and the
  transcript gives no hint that anything was missed — this is only visible in the ticket.
  Identical in shape to the 2026-09-07 care-type defect (a value that restates the
  ENQUIRY, filed as the answer to it), one field along. `_PREFERENCE_FIELDS` +
  `_states_a_preference` mirror `_CARE_TYPE_FIELDS` + `_states_a_care_type`, with **their
  own filler** so `requirement` is untouched — adding words to the shared one makes that
  test stricter and would start dropping real care types.
  (C) **And "you do whatever you want" should have been caught anyway.** `_NO_PREFERENCE`
  was anchored hard at `^`, so *"whatever you want"* matched and *"you do whatever you
  want"* did not — and the second is how people actually say it. A short filler lead-in
  is now allowed. **"want" is deliberately not in that prefix list**: *"I want any
  Filipino"* is a preference, not the absence of one, and it is asserted both ways.
  (D) **A new assertion was green for the wrong reason, and the fault injection caught
  it.** The formatting check tested for the words "own line" — but `PROCESS_INSTRUCTION`
  already said the LEAD-IN sentence goes *"on its own line"*, so the test passed with the
  per-item rule deleted. It now tests "real line break", the phrase unique to the rule it
  is about, and deleting the rule turns it red. **A check that passes for a reason
  unrelated to what it is checking is worse than no check**, and the only thing that
  found it was injecting the fault rather than reading the assertion.
  Verified: the exact live extractor output — `{'current_helper_exit': 'not decided yet',
  'replacement_preferences': 'replace her'}` — now keeps the first and drops the second,
  so the field stays open and gets asked. `selfcheck_flows.py` is **290 assertions**;
  `smoke_nodes.py` is 36 states.

- **2026-09-10** — **The LID had no phone number behind it, so we asked Whapi for one.**
  Follow-up to the entry below, which shipped a fallback and a diagnostic. The diagnostic
  answered the question on the first message: the payload carries **only** LIDs —
  `{'chat_id': '116909177569373@lid', 'from': '116909177569373@lid'}` — so there was
  nothing to fall back to, and the fallback stood down exactly as designed.
  (A) **Whapi can resolve it, and only one endpoint can.** Probed read-only against the
  live channel: `GET /chats/116909177569373@lid` returns
  `{"id":"...@lid","phone":"917970027379", ...}` — the tester's real number — while
  `GET /contacts/<lid>` returns the push name and **no phone**, and `GET /chats/<lid>`
  without the suffix is a 400. So `resolve_lid()` reads `/chats` and nothing else, and
  swapping it to `/contacts` makes it return None silently — verified by doing exactly
  that.
  (B) **It happens in the webhook, not the parser.** Parsing is sync and this is an HTTP
  call, and everything downstream is keyed on the phone — the allowlist, `get_by_phone`,
  `identify`, the lead, the ticket — so the number has to be right before any of them
  run. `parse_message` flags the message (`IncomingMessage.lid`) and
  `handle_payload` resolves it before dispatching to either handler, which covers the
  agent-detection path as well as the client one.
  (C) **The cache is bounded, which the four in §9.13 are not.** A LID identifies one
  WhatsApp account and cannot change, so the mapping is cached — oldest out first at 500,
  because a re-lookup is one cheap GET and a runaway LID stream must not grow it forever.
  (D) **Unresolvable means stand down, never guess.** If Whapi returns no phone the
  message keeps the LID and behaves exactly as it did before, with a log line saying so.
  Guessing whose number it might be is the one outcome worse than silence.
  (E) **A check that passed while the thing was broken, caught by injecting the fault.**
  The first three LID checks called `_resolve_lid` directly, so deleting the call from
  `handle_payload` left all three green — the exact failure mode `smoke_nodes.py` exists
  to prevent, and the same shape as the 2026-09-10 self-check that ran an old copy of
  itself. There is now a fourth that goes through `handle_payload` and reads what the
  inbound handler was actually handed; re-injecting the fault turns it red.
  Verified end to end against the live channel with the exact production payload:
  `+116909177569373` → **`+917970027379`**, allowlisted **True**, and the second lookup
  served from cache. `selfcheck_flows.py` is **283 assertions**; `smoke_nodes.py` is
  **36 states**.

- **2026-09-10** — **The bot went silent on an allowlisted tester, and the number in
  the log was not a phone number.** Reported from the server: every message logged
  *"Bot standing down on +116909177569373: number not in BOT_ALLOWED_NUMBERS"* while the
  tester was messaging from **+917970027379**, which is in the gate.
  (A) **116909177569373 is a Meta LID, not a mangled phone number.** WhatsApp identifies
  some senders by an opaque `@lid` instead of a phone JID, and the trigger is visible in
  the client's own chat: *"This business uses a secure service from Meta to manage this
  chat"*, dated the Monday. `normalize_phone` splits on `@` and keeps whatever is in
  front — by design, so `917970027379@s.whatsapp.net` works — so `116909177569373@lid`
  became the phone number `+116909177569373`. Reproduced exactly: that function turns
  the LID into the precise string in the production log.
  (B) **The gate did the right thing; minting the fake number was the bug.** Every
  downstream lookup is keyed on the phone — the allowlist, `get_by_phone`, `identify`,
  the lead — so a LID reaching them does not merely fail a gate. Allowlisting it, which
  is the obvious "fix", would open a SECOND conversation keyed on a non-number: the
  split-conversation bug `fix_split_conversations.py` exists to repair. Recorded in §9.16
  as a thing not to do.
  (C) **The counterparty is now resolved from the first identifier that is actually a
  phone** — `@s.whatsapp.net`, `@c.us`, or a bare number — trying `from` then `chat_id`
  inbound, and `chat_id`, `to`, `from` outbound. On every payload that already worked
  this changes nothing, which is asserted both ways; on a LID payload that carries the
  phone anywhere, it resolves.
  (D) **What could NOT be verified from here, and is written down rather than assumed:**
  whether Whapi still puts the phone in one of those fields. No raw payload is stored or
  logged, the stand-down path deliberately writes nothing, and the test conversation had
  been reset to zero messages — so there was no evidence to read. If a payload carries a
  LID and nothing else, the bot logs a WARNING naming **every identifier the payload
  did carry** and stands down as before. That line is the whole point: it is what makes
  the next occurrence diagnosable instead of a second round of guessing.
  `selfcheck_flows.py` is **279 assertions**; `smoke_nodes.py` is 32 states. The eight
  new assertions were proved by injecting two faults — the old counterparty logic, and
  treating every JID as a phone — and each went red naming the case.

- **2026-09-10** — **§9.15 closed: an employer transfer can finally read its own
  knowledge base, and the four competing timelines are one.** Asked why this was still
  broken the day after the checklist landed. The answer was four causes stacked, and
  measuring them is what showed that the objection holding the fix open no longer stood.
  (A) **Why it happened at all.** `service_type` on the KB is free-form `varchar(60)`
  with no CHECK, and the rows were labelled by a pipeline that never heard of
  `transfer_employer`. `_labelled_filter` handles an unknown service by narrowing to
  `general` rather than widening — correct, and bought with a real incident (widening once
  quoted the **$1,568** new-hire package as a passport renewal fee) — so this one service
  was *permanently* restricted to the generic bucket. And it cannot simply BE `transfer`,
  because the blocked-topic key is the service key: that mapping is what answered a
  brand-new request with "a live agent will connect with you shortly" indefinitely (live,
  2026-09-02, §8).
  (B) **Why nobody noticed.** The widening retry fires only BELOW 0.40. Measured as an
  employer saw it: timing **0.472**, steps **0.650**, cost **0.453** — every one *above*
  the floor, so `_answerable()` read True and nothing widened. A wrong answer that scores
  well is indistinguishable from a working one, which is the same silent-success signature
  as the dead briefing condition and the budget guard.
  (C) **The objection that kept it open does not survive counting.** §9.15 argued an alias
  was risky because `transfer` also holds helper-facing rows an employer should not be
  answered from. Counted: **18 rows — 12 `employer`, 5 `all`, 1 `candidate`** — and the one
  helper-facing row is already `contact_type='candidate'`, which `contact_type` filtering
  excludes from an employer's search. The audience column was already doing the separating
  the service key was doing badly. So `_RETRIEVAL_ALIASES = {"transfer_employer":
  "transfer"}`, applied in `_service_filter` and **nowhere else** — the ticket, the lead,
  the field list and the topic key all still see `transfer_employer`, asserted four ways.
  (D) **The alias alone would have shipped a coin flip.** With it, the agency's corrected
  row (**1 to 2 weeks**) and a row saying **2-4 weeks** arrived in the SAME retrieved set,
  0.587 against 0.558, and the model could quote either. The 2026-09-08 correction had gone
  through `UPDATES`, which keys on question + service_type — so it corrected the one row it
  named and left ten others alone. The KB stated **four** transfer timelines across eleven
  rows: 2-3 weeks in six, 2-4 in three, 3-4 in one, against the agency's 1-2 in one, almost
  all from a single bulk import. Three rows corrected, each with its reason. **The
  comparison rows now name both SPANS**, not just two numbers — "1 to 2 weeks from the
  interview" against "4 to 6 weeks from signing" — because they are not the same clock, and
  a bare pair invites exactly the reordering that produced "approximately weeks or months"
  on 2026-09-09. Their 6-8 weeks half was also corrected to the agency's own 4-6.
  (E) **Verified live, and the before/after is the whole point.** *"How long does a
  transfer take"* was **"Around 2 to 3 weeks"**; it is now **"Around 1 to 2 weeks from the
  interview to her starting work with the new employer. MOM approval usually takes 1 to 3
  working days."** *"What are the steps"* returned nothing usable and now returns the real
  eight-step list with a lead-in and a closing sentence. Cost still defers to a consultant,
  which is `COST_WITHHELD_SERVICES` doing its job. The helper side is unchanged and still
  never sees an employer row. **Ten timing phrasings swept: no stale figure reaches an
  employer.**
  (F) **What is left, and it is recorded rather than half-fixed.** The raw
  `document_chunk` rows still carry 2-3 / 3-4 / 6-8 weeks; `UPDATES` keys on `question`
  and they have none, so they need a chunk-level path if one ever surfaces — none did, in
  any of the ten probes. And the helper-rights "2-4 weeks" is probably a different span
  rather than a contradiction (§9.15).
  `selfcheck_flows.py` is **271 assertions**; `smoke_nodes.py` is 32 states. The ten new
  assertions were proved by injecting two faults — the alias removed, and an extra service
  aliased — and an existing assertion caught the second one independently.

- **2026-09-10** — **The transfer document checklist, and the bucket it had to go in
  for anyone to read it.** The agency sent the two halves — what they ask the client
  for, and what Ming Hwee prepares — and asked that a documents question inside a
  transfer be answered from them.
  (A) **Transfer was the only service with no document rows at all.** Every other one
  carries the same pair, "what I provide" and "what we prepare"; a transfer carried
  neither, so the most practical question about it had nothing to retrieve. Three rows
  now: the employer's four items (her Work Permit number and expiry, the current
  employer's release, the new employer's NRIC or IC, and their income proof with the
  foreign-employer variants), the seven forms we prepare, and a third for the employer
  who is **releasing** rather than taking on.
  (B) **Filed as `general` and NOT as `transfer`, which is the whole decision.** An
  employer asking about a transfer runs under `transfer_employer`, which is not a
  `service_type` any row uses, so `_labelled_filter` narrows to `general` and every
  `transfer` row is invisible to them (§9.15). This checklist is written from the
  employer's side of the desk — their NRIC, their income proof, the forms the new
  employer signs — so filing it under `transfer` would have put it in the one bucket the
  person it is for cannot read, and the change would have looked done and done nothing.
  Measured before the load, under `transfer_employer`: *"what documents do i need for the
  transfer"* **0.359**, below the floor. Worse, *"what documents does ming hwee prepare"*
  scored **0.570 — above** the floor, topped by the **PDPA privacy notice**, and *"what
  do i need to give you to release my helper"* **0.497**, topped by *"What if my helper
  goes missing?"*. Three of six probes were confidently answerable from the wrong record,
  which is worse than a holding line and is the 2026-09-08 direct-hire shape again.
  After: **0.679, 0.772, 0.788**, every one on the right row. `general` is also
  forward-compatible with the *other* fix §9.15 names — if `transfer_employer` is later
  aliased onto `transfer`, a `general` row is still reachable, so none of this has to
  move again.
  (C) **The cost of the general bucket showed up immediately, and the control caught
  it.** Worded *"What **documents** does Ming Hwee prepare for a transfer?"* the row was
  top for **new_hiring's own** question — 0.754 against its 0.726 — so a new-hiring
  client asking what we prepare would have been read a transfer form list. "documents" is
  the colliding word; **"forms"** separates them (0.708 vs 0.717, and 0.535 vs 0.551 on
  the other phrasing) and loses nothing on the transfer side, and it is what `replacement`
  and `passport_renewal` already call their own version of this row. **13 controls across
  all seven services, every one keeping its own document row on top; 14 transfer probes,
  every one on a new row above the floor.** The row was reworded in place and re-embedded
  rather than left, and the loader is a no-op on two consecutive runs.
  **The margin on one control is thin and is recorded rather than rounded up:** on
  *"what documents does ming hwee prepare (new hiring)"* the new_hiring row leads at
  **0.717 against this row's 0.708**, so the transfer row is still rank 2 in the set the
  model receives. That is the accepted state — the same shape as the 2026-09-08 note that
  the older requirements row outranks the five-stages row, and both are in the top 5 — but
  it is 0.009, so a future reworking of either row can flip it. The wording that widens
  the gap properly (*"What forms do I sign to transfer a helper to a new employer?"*,
  0.494 on that control) was measured and rejected: it drops the transfer side from 0.772
  to 0.578, which trades a real answer for a comfortable margin.
  (D) **The rows say whose documents they are**, because `transfer_employer` serves both
  directions and retrieval cannot know which. A releasing employer told to produce the
  *new* employer's income proof has been asked for a document that is not theirs to give.
  (E) **The first live run found a defect the retrieval numbers could not show, and it
  was one I had just introduced.** Every probe above measures whether the right ROW comes
  back; none of them reads the reply. Run against the real model, the employer paths were
  right — lead-in sentence, the four items, the seven forms, the release correctly
  attributed to the *current* employer — but the **helper** path was not. `resolve_service`
  leaves `service_type='transfer'` only for a CANDIDATE (an employer always becomes
  `transfer_employer`), so `transfer` is the HELPER's key, and with `contact_type='all'`
  she retrieved an employer's checklist. Live: *"Your NRIC or IC and proof of income..."*
  addressed to the helper, in the same reply as *"The new employer provides their own
  identification"* — the message contradicted itself about who was being spoken to. Fixed
  with the column that exists for it: the three rows are `contact_type='employer'`, which
  narrows a search to that audience plus `all`, so a candidate's search never returns
  them. The loader's `contact_type` was hardcoded `"all"` and is now per-row, defaulting to
  `"all"` so nothing else changed audience — asserted both ways. After: the employer paths
  are unchanged (0.669 / 0.617 / 0.713, all three rows in the set) and the helper gets
  *"I'll confirm the documents needed for the transfer and get back to you"* — a holding
  line, which is the honest outcome for content we do not have, and strictly better than a
  confident answer aimed at somebody else. **The gap that leaves is worth naming: there is
  no helper-facing transfer document list.** The agency sent the employer's; if a helper
  asking what SHE needs should get an answer rather than a human, that content has to come
  from them.
  (F) **Found while reading the existing rows, NOT fixed: the transfer timeline now has
  THREE contradicting figures.** §9.15 recorded two — the FAQ's *"2-3 weeks"* against the
  agency's corrected *"1 to 2 weeks"*. The release FAQ adds a third: *"The transfer
  process typically takes **2-4 weeks**"*. Left alone deliberately — which one is right is
  the agency's to say, and §9.15 already carries the question.
  Verified: **8 new assertions, 261 in total, and `smoke_nodes.py` 32 states, ALL PASS**.
  The assertions were proved by injecting four faults rather than by reading them — the
  colliding wording, the checklist filed under `transfer`, one item dropped from the list,
  and one row back to `contact_type='all'` — and each went red naming the problem. The
  replies above are quoted from a run against the real model, not from a stub.

- **2026-09-10** — **The same four fixes, checked against all seven services
  instead of the one the agency tested.** Their question on reading the round below:
  *"have you done these things for all services whichever services needed these
  things"*. No behavioural change came out of it; what came out of it was one measured
  defect (§9.15) and two deliberate non-changes, all three of which are worth having
  written down.
  (A) **The name and the list rule are structural, and that was verified rather than
  reasoned.** `full_name` is **question 1 on every one of the seven**; `RECORD_NAME_NOTE`
  fires off the turn the name becomes known and reads no service key; both
  `PROCESS_INSTRUCTION` and `PROCESS_ADDENDUM` carry the lead-in and the closing rule,
  and `asks_for_process` never looks at `service_type`. Run live against the model on the
  six flows yesterday's round never touched: work permit renewal, home leave and the
  employer transfer greet a client on file by name in the opening line (*"Hi Ratna,
  welcome back to Ming Hwee"*), and passport renewal, replacement and direct hire ask a
  new client for their name and greet them with it on the very next message (*"Thanks,
  Sarah — may I know your current helper's name?"*). Five more list paths — passport
  documents, home leave process, replacement documents, transfer process, and home leave
  **while parked with an agent** — every one with a lead-in sentence and a closing
  sentence.
  (B) **The bracket fix was only ever two fields, and three others were left alone on
  purpose.** Every option set on the seven services was dumped and read. Three still
  carry digits: `budget` (`$500-600`, `$600-700`…), `home_type` (`HDB 1-3 room`,
  `HDB 4-5 room`) and `start_timeline` (`within 2 weeks`, `within 1 month`). None is the
  shape the agency objected to — a salary band is a real thing to pick from, *"HDB 4-5
  room"* is what the flat is **called** rather than a bracket someone invented, and a
  timeframe is not a count. `budget`'s options are also load-bearing in the other
  direction: they are the grounding that stops `ungrounded_figures` binning the whole
  reply (2026-09-09 D), so removing them would silently reintroduce that defect. Flagged
  for the agency rather than changed. The §5 row is now asserted **as a set across all
  seven**, which is the correction §9 already forced once on the client's-name row — a
  rule written about the one flow that was reported is a rule that is false everywhere
  else until somebody checks.
  (C) **And the check found what checking is for: `transfer_employer` cannot see one of
  its own knowledge-base rows.** Recorded in full as **§9.15**. Short version: it is not
  a `service_type` any row uses, so the filter narrows to `general`; on *"how long does a
  transfer take"* the filtered set is five generic FAQ rows at **0.472**, which is
  **above** the 0.40 floor, so the widening retry never fires and the client is told
  *"Around 2 to 3 weeks"* from an old FAQ — against the agency's own corrected row, filed
  under `transfer`, which says **1 to 2 weeks**. Same shape as the 2026-09-08 direct-hire
  defect. Not fixed here: it is a live routing change, and the `transfer` bucket also
  holds helper-facing rows, so pointing an employer at it needs a decision rather than an
  alias.
  (D) **A false line was put on `main` and taken off again.** The 2026-09-01 entry was
  rewritten to read *"Model switched to `anthropic/claude-sonnet-5` (from gpt 5.6
  luna)"*, which the log disproves two entries further up — luna arrived on 2026-09-03,
  from `moonshotai/kimi-k3`. It reached `main` inside a documentation commit that staged
  with `git add -A`. Restored to `(from Kimi K2.6)`, and the rule is now in §10: commit
  by name, because this file is edited from an IDE and from scripts at once.
  (E) **The set-wide check is real, not a claim.** Saying in §5 that the rule is checked
  across all seven was false when it was written — the assertion named `household` and
  `helper_profile` on two flows. It now sweeps every field on all seven and fails on any
  numeric range in an option list **or** in a written question, with exactly three keys
  allowed through by name and a comment saying what each one earns. Verified the way this
  file requires rather than by reading it: a bracket question was injected onto
  `replacement.helper_tenure` — a flow neither of the old assertions looked at — and the
  self-check went red on it and exited non-zero.
  Deployed and verified in the container: **32 smoke states and every assertion, ALL
  PASS**, safety gate unchanged at 17 numbers. The count is now **253**; the entry below
  says 252 and the same count on that commit measures **251**, so that figure was one
  out, and it is corrected here rather than carried forward — these counts are a
  tripwire (2026-09-04 caught a field-count change by exactly this), and a tripwire
  nobody trusts is not one.
  (F) **`PENDING_CHANGES.md` is gone, and §9 is the queue.** The agency asked whether
  it was still needed. It was not: every item on it except one was already a §9 entry
  said twice, and the copy had **drifted into contradicting the original** — it still
  listed the passport-renewal and work-permit fees as the outstanding content gap when
  both landed on 2026-09-08 and are asserted in `selfcheck_flows.py`, and it still
  repeated the claim that *"MOM's own figure is $15,000"*, which §9.14 corrects at
  length (the $60,000 minimum has stood since October 2023). That is §9.8's duplication
  hazard applied to prose, and prose has no self-check to catch it. The one thing on it
  that lived nowhere else — whether Shirley should take ordinary leads, given she is in
  the portal's sales department but carries the `admin` archetype the assault escalation
  targets — is preserved in the new **"Waiting on Ming Hwee, not on code"** block at the
  end of §9, together with the agency decisions that were scattered across the change
  log. `reset-ui/README.md` and §0 both pointed at the deleted file and now point at
  §9.5 and at §9. Nothing is lost: the file is in git history.
  (G) **And the deploy check was verifying an old copy of itself.** `scripts/` is not in
  the image and has to be copied into the container, and `docker cp` into a directory
  that already exists copies the source *inside* it — so the first copy after a recreate
  lands correctly and every later one writes `/app/scripts/scripts/`, printing
  `✔ Copied` all the same. The run reported **ALL PASS** against a script several commits
  old. Nothing about the bot was affected — `app/` is in the image and had been rebuilt —
  but the check that exists to catch a bad deploy was itself the thing quietly out of
  date, which is the same silent-success signature as the dead briefing condition and the
  budget guard. Caught only because two assertions known to be in the file were missing
  from the output. §10 now carries the `scripts/.` form and the reason.

- **2026-09-10** — **Four things from the agency's new-hiring test, and the name one is
  the same defect from both ends.** Their words: *"the flow runs good but with some
  issues ... first thing they didnt ask user name at starting and then after taking the
  name it didnt greet user by name so we want these thing also in every flow."*
  (A) **The greeting was gated behind the two notes that fire most often.**
  `RECORD_NAME_NOTE` was added on 2026-09-09 with `not returning_note and not
  recognised_note`, reasoned as "one opener, never two". That silenced it for every
  RETURNING client — which is most of them — so an existing client got *"Hi, I'm Claire
  ... Welcome back — may I know how many children you have"* with the name on their file
  never used, and asked outright: *"You didn't ask me for my name. What is the reason
  behind it?"* The bot then had to explain *"We already have your name recorded as Project
  Manager Growwstacks"*, which is the worst possible way for them to find that out. It is
  **not** a competing opener: `returning_note` and `recognised_note` decide what the
  message opens WITH, and this decides that whatever it opens with carries their name.
  (B) **And the other end of it: a NEW client got no greeting at all.** *"Vaidik Dubey"*
  → *"How many people live in your household?"*. The note only ever considered
  `record_name`, so a name the client had just typed did not count. The test is now "the
  name became known on THIS turn", which is true on the opening turn for a client whose
  name is on file **and** on the turn after a new client types it — the agency's rule
  covering both halves in one sentence: *"if user is existing then it should greet by name
  at starting then move forward to our flow, if user is new then ask th user name then in
  next message greet the user with our followup question."*
  (C) **A bare name with a comma is not a greeting.** First attempt produced *"Vaidik
  Dubey, how many people live in your household?"* — correct by the letter and a form
  calling out a row by the sound of it. The note now requires the name inside a greeting
  or acknowledgement (*"Thanks, Vaidik."*), says the first name alone is the friendlier
  address when they gave a full one, and still forbids changing the SPELLING of what they
  wrote. Live after: *"Hi Project Manager Growwstacks, welcome back..."* and *"Thanks,
  Vaidik. How many people live in your household?"*
  (D) **The bracket questions are gone.** *"do not ask for no. like 1-2, 3-4, 5-6 which is
  looking wierd so only how many family members are there"*, and *"dont now write these
  numbers 30-40 just normaly ask age and experiece in good manner"*. Both were
  `_field_guidance` reading the field's own `options` into the question, so the fix is to
  remove the OPTIONS, not to reword the question — a question with no options takes any
  answer, including the household of seven that the brackets were added to accommodate on
  2026-09-08. That earlier assertion is inverted rather than deleted, and named, because it
  was right for its day. `languages` keeps its options: there they ARE the answer.
  (E) **Every numbered list now says what it is first, on every service.** *"the bot is
  directly listing the documents and process like 1 2 3 so on so it should firstly write
  the heading in same message."* Exactly the 2026-09-09 briefing rule, applied to the two
  general answering paths instead of one service — `PROCESS_INSTRUCTION` for an ordinary
  answer and `PROCESS_ADDENDUM` for a question asked while a topic sits with an agent.
  Both also **close on a sentence rather than on step 8**, which is the *"ending should be
  satisfied for user"* half; the parked one is explicitly told that closing line does not
  reopen the topic. Verified live on new hiring, work permit renewal, direct hire and the
  parked path: lead-in present, list intact, closing sentence present.
  `selfcheck_flows.py` is 252 assertions; `smoke_nodes.py` is 32 states.

- **2026-09-09** — **"approximately weeks or months", and three checks that were wrong
  about a bot that was right.** Follow-up to the end-to-end run above.
  (A) **The Myanmar timeline said nothing.** From the agency's screenshot: *"It can take
  approximately weeks or months for an appointment slot to become available."*
  Reproduced twice. The rows were not wrong — they read *"approximately a day in person,
  though the wait for a slot can run to weeks or months"* — but putting "approximately"
  next to a range with **no number in it** invited exactly that reordering, and it was
  the first line of the briefing a Myanmar client reads. Both timing rows are reworded so
  "approximately" can only attach to the part we can be approximate about, and the
  unpredictable half is stated as unpredictable. The word **"appointment" stays**: unlike
  the process rows the 2026-09-09 meeting stripped, here the wait for a slot IS the
  timeline, and removing it leaves a sentence that cannot explain itself. After:
  *"The waiting time for an appointment can be several weeks or sometimes months."*
  (B) **Two `UPDATES` entries were fighting over the same row.** Adding a new entry for
  a question that already had one meant the later of the two won on every run — so the
  fix silently did not take, **and the loader stopped being idempotent**: two consecutive
  runs each "corrected" 4 rows, flip-flopping the text between two wordings forever. That
  is §9.8 in a new place, and the documented rule that a script claiming idempotency must
  be RUN twice is what caught it. The existing entries are now edited in place, and two
  consecutive runs correct 0.
  (C) **Three of the end-to-end checks were wrong, and the bot was right in all three.**
  Worth recording because each was a plausible-looking check that would have sent someone
  chasing a defect that does not exist. *"Says why it is about to ask a lot"* tested the
  first message's LENGTH and failed a reply that says exactly what it should — 136
  characters against a threshold of 140. *"Disambiguates take-on vs release"* asserted
  `transfer_direction` was collected, but a client who opens with *"I am looking for a
  transfer helper"* has already answered it, the extractor takes it straight off that
  message, and putting the question anyway would be asking them something they just said;
  it now checks that the take-on branch ran and that the direction is never re-asked.
  And the small-ticket overview was graded on whether the MODEL used what it was given,
  which is a coin flip — it is now graded on the half that is deterministic, that the
  turn fires and has records, with the model's use of it reported rather than failed.
  **A check that fails half the time on correct code is noise, and noise is how a real
  failure gets ignored.**
  (D) **Confirmed, not assumed: the embassy step is gone from the client's steps.** The
  screenshot's *"4. Holabola attends the embassy appointment"* does not reproduce — three
  runs across Myanmar and Indonesian, no runner, no accompaniment, no embassy appointment
  anywhere in the steps the client is given. The Filipino route is clean too.
  (E) **Checked and NOT a defect: the helper's name being re-asked.** *"Holabola"* is not
  extracted on the first try and the flow asks once more. Measured across eight names,
  it is specific to that invented word — `Ana`, `Siti`, `Nyein Nyein`, `Tara rara` and
  `Liza Fernandez` all extract first time, as do *"her name is Holabola"* and *"Holabola
  is her name"*. Recorded so it is not chased as a systematic bug.

- **2026-09-09** — **All seven services walked end to end, and the small-ticket
  briefing had never once happened.** The agency asked for a full check that every
  service talks the way they want. `scripts/e2e_services.py` is that check: it runs each
  service from the opening message to the ticket through the real nodes and the real
  model, with a scripted client that answers whatever it is actually **asked** (by field
  key, so a reworded question still gets a sensible answer and a NEW field shows up as
  unscripted rather than quietly derailing the run), and grades the transcript against
  the rules this file records.
  (A) **The harness found its own bug first, which is the reason to trust the rest.**
  `collected_info`, `asked_field_counts` and `briefed_services` are LangGraph reducer
  fields — the graph merges them, it does not overwrite them. A plain `dict.update()`
  threw away everything collected on earlier turns, so the collector re-asked the
  helper's name and the run graded a conversation that cannot happen in production. The
  harness now applies the real reducers.
  (B) **`_SMALL_TICKET_SERVICES` has been dead since 2026-09-04.** The condition was
  `brief_on_turn = 1 if _is_first_contact(state) else 0` tested against
  `sum(asked.values()) == brief_on_turn` — and `_is_first_contact` is only true while the
  history is empty, which is only true while nothing has been asked. So `brief_on_turn`
  was 1 exactly when the sum was 0, and 0 exactly when the sum was 1 or more: **the two
  sides could never be equal.** Neither `renewal` nor `passport_renewal` has explained
  itself to a client since the day the "wait a turn" fix landed. Nothing caught it
  because a briefing that never happens looks exactly like one working quietly — the
  client gets a perfectly reasonable question either way. Same signature as the budget
  guard. Now a named predicate, `briefs_on_this_turn`, asserted across a whole turn
  sequence rather than as one call, which is the only shape that would have caught it.
  (C) **Fixing the condition was not enough: the turn had no records.** That turn's
  incoming message is the answer to the first question — a NAME, usually — so the query
  built from it matched nothing at all: `renewal` measured **0.000**. The note is
  strictly grounded, so it correctly stayed silent. `OVERVIEW_QUERY` searches for the
  SERVICE instead, exactly as `BRIEFING_QUERY` does for the closing briefing, and
  deliberately avoids the word "process" for the same reason. Measured after: 0.000 →
  **0.536**.
  (D) **And that still was not enough: a general instruction beats a specific one.**
  `COLLECTOR_INSTRUCTION` says "ask for that one detail and nothing else", which is a
  flat contradiction of "tell them what the job involves first", and it won every time —
  the 2026-09-04 introduction defect exactly. The note now names the rule it is
  overriding, the way `COLLECTOR_INTRO_NOTE` does. **Partly fixed, and it is worth being
  honest about the number: it produces the overview on roughly two runs in four.** When
  it stays quiet the client simply gets the plain question, which is what they got every
  time before, so the failure mode is unchanged and strictly better than never.
  (E) **`passport_renewal` was REMOVED from the opening overview, and that was a
  regression caught the moment (B) started working.** Its first attempt read *"We handle
  the passport renewal from the embassy appointment through to the renewed passport being
  returned to you"* — the embassy and the appointment, which the 2026-09-09 meeting
  removed from this flow by name, arriving before the client had even given the helper's
  name. The overview query retrieves the process rows and those rows describe OUR
  processing. It also had nothing to add: `BRIEFING_AFTER` already gives that flow a full
  closing briefing. So no service briefs at both ends, and that is asserted over
  `BRIEFING_AFTER` as a set rather than by naming passport renewal.
  **Also found, NOT fixed, and needing a decision: `insurance` is unreachable.** It is a
  defined service — 4 fields, small-ticket, its own lead type — but the classifier does
  not produce it: *"i need insurance for my helper"* lands on `other` with no service,
  and *"renew my helper insurance"* lands on **`renewal`**. The §5 row claiming `insuran`
  is matched before `renew` is about the alias table, which only ever runs against the
  model's returned intent STRING, so it never gets the chance. Insurance is not one of
  the agency's seven services, which is why this is recorded rather than fixed.

- **2026-09-09** — **"it still didn't ask name" — it knew the name and would not say
  it.** The agency tested a passport renewal and got *"Hi, I'm Claire, Ming Hwee's AI
  assistant. May I know your helper's name?"* — straight past them to the helper, exactly
  as on 2026-09-08, and reported in the same words.
  (A) **Nothing was broken about the skip.** Read from the live row rather than assumed:
  conversation 3766, number 917970027379, matched to employer **"tunaktun"** —
  `get_record_name` returns that, `_known_fields` fills `full_name` from it, and the
  question is correctly not asked. That IS the rule the agency gave on 2026-09-08: *"ask
  for the name first if the name is not in the database. If the name is in the database,
  greet them before moving forward."* The first half worked and the second half never
  happened.
  (B) **Why the greeting needed its own note.** `full_name` reaches the prompt inside
  *"Already confirmed by the client (do not ask again)"* — an instruction NOT to ask.
  Nothing there says to USE it, and prompt rule 1c loses to `COLLECTOR_INSTRUCTION`'s
  "ask for that one detail and nothing else" — the same mechanism that was dropping the
  AI introduction on 2026-09-04, fixed the same way: in the instruction that actually
  wins on a collector turn.
  (C) **The two existing notes could not cover it.** `recognised_note` requires a
  `placed_helper` and `returning_note` requires a positive `prior_hires`. This client is
  an employer on file with **no placement**, so both were silent — and that is the
  commonest shape there is, because the portal creates an `employers` row the moment a
  lead is converted, long before anyone is placed. `RECORD_NAME_NOTE` is gated behind
  both, so there is one opener and never two.
  Verified live across all six shapes: a new number still gets *"May I know your name?"*
  on both renewals; a name on file is greeted (*"Hi tunaktun, I'm Claire…"*,
  *"Hi Ratna Choukade…"*, *"Hi Manish M…"*); a returning client still gets the single
  *"Hi Ratna, welcome back"*; and the WhatsApp push name leaked into none of them.
  **Also found while reading the row, and NOT a bot bug:** `reset_conversation.py` had
  been run and the lead deleted, yet the number was still recognised — because the
  **portal** had converted that lead at 12:16 and created an `employers` row *and* a
  synthetic `profiles` row (`employer+…@no-email.local`). Neither is chatbot data and
  neither reset touches them, by design. A reset therefore does NOT make a converted
  number look new again; the master records have to go too, and that is a portal-side
  decision, not one this repo should take on its own.

- **2026-09-09** — **Case IDs: the bot now knows which cases a client has, resolved
  silently and read-only.** The agency's brief: resolve the case in the backend rather
  than asking for it, hold it for the conversation, make it available across all seven
  services, and change nothing that currently works.
  (A) **Only ONE of the eleven `case_*` tables was ever used, and only barely.** An audit
  of the screenshot they sent found `cases` referenced twice — both SELECTs in
  `contact.py` — and the other ten (`case_stages`, `case_tasks`, `case_requirements`,
  `case_candidate_suggestions`, the four task tables, the two salary-schedule tables) not
  referenced anywhere at all. What the resolved id produced was **one line** in the
  prompt: *"They have an active case with us."* No number, no stage, no helper. The
  plumbing was half-built rather than missing.
  (B) **`cases` has no `employer_id` column**, and `placement_id` is NOT NULL — so the
  only structural route is `employers → placements → cases`, which is what
  `find_active_case` walked. But the agency's own lifecycle is *lead → employer → case*,
  and that route does not mention a placement. **`leads.converted_case_id` exists** (with
  `converted_employer_id` and `converted_at`), and it is exactly their lifecycle; so does
  `employer_service_requests.converted_case_id`, whose own column comment describes the
  returning-employer path — "actioned by creating a CASE directly, rather than first
  spinning it into a lead". The bot already creates and owns the `leads` row. `get_cases`
  reads all three and dedupes, so a case created by either conversion is visible without
  waiting for a placement row to appear.
  (C) **The `status = 'active'` filter was a guess that had never run.** `cases` has been
  empty on every check, so it had never once been evaluated against a real row. Probed
  against the live CHECK constraint, the column takes **active | completed | cancelled |
  on_hold** and rejects open, closed, in_progress, new, pending and draft — so 'active'
  was real, but filtering on it hid three quarters of the vocabulary, including the
  `on_hold` client who is the likeliest of the four to be chasing us. Status now only
  ORDERS the list. `cases.country` turned out to be **PH | ID | MM** and rejected
  "Philippines" outright, which is how the first seeding run failed.
  (D) **Read-only is enforced, not intended.** `selfcheck_flows.py` asserts there is no
  insert, update, delete or upsert against any of the eleven tables anywhere in `app/`,
  and that none of them is so much as **named** outside `contact.py`. The first version of
  that assertion failed for the right reason — a `case_[a-z_]+` pattern also matches
  `case_enquiry`, `case_id` and `case_summary`, which are an intent, a field key and a
  state key — so the check names the eleven tables explicitly.
  (E) **No user-facing change, which is the constraint that shaped the prompt block.**
  The case detail rides on every turn, for every service, via `_contact_block`, and is
  worded to be USED and not recited: know what is already under way, do not ask about a
  service the office is plainly handling, answer if they ask — and never read a case
  number, stage or status out unprompted. That is `RETURNING_NOTE`'s rule applied to the
  most file-like thing we hold. Verified live: the case context is in the system prompt
  and neither an ordinary answer nor an intake turn leaked a number, a stage or a status.
  The old single line is still emitted when an id resolved but the row did not, so nothing
  that used to be in the prompt can go missing.
  (F) **The ticket carries the case number.** `cb_tickets` has no `case_id` column, so it
  goes in `captured_info` (jsonb, no migration) with a `_DETAIL_LABELS` entry, and the
  agent picking the ticket up sees the reference the client will quote at them. The ban
  has always been on ASKING a client for a case ID — `_case_id()` is still uncalled by
  every flow, still asserted — not on using the one we already hold.
  (G) **Deliberately NOT done: the case does not fill any field.** A case names its
  placement, so it could fill the helper's name and skip a question — but that changes the
  shape of a conversation, which the brief ruled out. `get_placed_helper` stays the only
  thing that fills a helper from records.
  (H) **`scripts/seed_case_testdata.py`** creates a throwaway employer with three cases,
  one reachable down each path, runs the real lookup, and deletes everything. The two
  conversion-path cases are given placements belonging to a **decoy** employer, so the
  structural path cannot reach them — which is what proves the two `converted_case_id`
  columns are doing the work rather than coincidence. Run twice, both runs identical and
  the database back to `cases`=0 with every other count unchanged.
  **Found and NOT fixable here (section 9.11): there is no case type for a passport
  renewal or a replacement.** Two of the seven services cannot be opened as a typed case
  at all. That is the portal's constraint to widen.
  `selfcheck_flows.py` is 227 assertions; `smoke_nodes.py` is 32 states.

- **2026-09-09** — **`reset-ui/` cut down to one button, and two claims in the
  2026-09-08 entry below are now WRONG — read this instead.** The client used the page,
  then asked for most of it removed: *"we don't want the check this right person part and
  3 lead to clear part, we just want clear chat button and don't want tick check for lead
  clearance — we directly clear the lead from particular number"*, and then *"make that
  button clear chat, by clicking that button chat and lead should be cleared, nothing to
  lookup, directly clear"*.
  (A) **Leads are no longer ticked. Every lead on the number goes automatically.** This
  supersedes (A) of the entry below, which described the protection as "only a lead
  explicitly ticked by id, only after its number, name, status and age have been shown".
  The client declined that after using it. What remains is the protection that is not a
  matter of taste: a lead something else references is **refused with its reason and left
  in place** while the conversation still clears (the three `ON DELETE NO ACTION` foreign
  keys are unchanged and still checked twice), and every lead `DELETE` is keyed on **one
  resolved lead id, never on the phone** — which is what stops the loose last-four-digits
  `ilike` fallback in `find_by_phone` sweeping up a stranger's lead off the same four
  digits. `selfcheck_reset_ui.py` asserts that keying mechanically.
  (B) **The API now accepts a phone number and nothing else**, which supersedes (E)
  below. The conversation and every lead are resolved server-side, so no request can name
  a row belonging to somebody else — strictly narrower than the old shape, which took a
  conversation id and a list of lead ids from the browser. The stale-tab guard went with
  it and is no longer needed: there is no id from the page to disagree with.
  (C) **Pressing Clear chat on an already-cleared number says so**, rather than walking
  the client through a confirmation reading "0 messages, 0 tickets" and then reporting
  success — which reads as though the first clear had not worked. The conversation row
  **survives** a reset (it is updated, not deleted), so a second press finds a real
  conversation with nothing in it; that is the case this distinguishes, and it is
  deliberately worded differently from "Nothing found", which is a number with no
  conversation at all.
  (D) **The per-step result list is gone** — a clean run reports one line. A step that
  did NOT complete is still named, because "Cleared" printed over a lead the database
  refused would simply be untrue, and two of the four real employer leads are in exactly
  that state.
  (E) **The confirmation dialog was kept, against the direction of every other change
  here.** Every delete is irreversible, there is no dry run, and the only thing
  identifying the target is a phone number typed by hand — so the dialog naming the
  contact is what catches a mistyped digit. The lookup still runs; it is invisible, and
  its only job is to fill that dialog in.
  (F) **The password is now built into `lib/env.ts`** (`DEFAULT_PASSWORD`) at the client's
  request, so the page works with no configuration. **The repository was public** when
  this was written (private since 2026-10-12, but old copies may persist in forks or
  caches), so treat that value as exposed: `RESET_UI_PASSWORD` in the Vercel project overrides it and
  should be set before this is pointed at live client numbers. Deployed as its own Vercel
  project with **Root Directory `reset-ui`** — the repo root is a Python service and
  building it there fails.
  Verified against the live database on seeded contacts covering all three shapes: a
  candidate lead, a deletable employer lead, and one blocked by a `lead_activities` row.

- **2026-09-09** — **"Why did you remove that?" — it was never there.** The agency tested
  a **work permit renewal** and got *"May I know your helper's name?"* as the opening
  question: *"the chatbot is asking directly name of helper, not saying that before, may I
  know your name."* Nothing had been removed. `renewal` was two fields, `helper_name` and
  `permit_expiry`, and had never held the client's own name. Only `passport_renewal` asks
  it, because that was added on 2026-09-08 when they raised it against that one flow.
  (A) **The invariant in §5 was false in four places.** *"Every employer flow asks the
  client's name"* has been in this file since 2026-09-08 and was written about
  `transfer_employer` alone — nothing checked the others. `renewal`, `home_leave`,
  `replacement` and `insurance` all opened without it, so rule 1c had nothing to greet
  anyone with and each lead reached sales carrying a phone number and a **helper's** name.
  It is now asserted over `lead.EMPLOYER_LEAD_SERVICES` as a set, so a new flow cannot be
  added without one.
  (B) **Adding the field alone would have changed nothing, and that is the whole trap.**
  `_with_push_name` fills `full_name` from the WhatsApp profile whenever it looks like a
  person's name, so the question is skipped before it is ever asked — which is exactly the
  defect the agency reported against passport renewal on 2026-09-08, reported the same way
  both times. `renewal` and `home_leave` join `NAME_FROM_RECORD_ONLY`: asked when our
  records do not hold it, greeted when they do. Both put the client's name on official
  paperwork, which is the same reason passport renewal is in there.
  (C) **`replacement` and `insurance` got the field but NOT that rule.** They were the same
  gap and are fixed with it — but nobody has objected to the push name on those two, and
  filling it from the profile is itself the 2026-09-01 fix. There the question is only a
  fallback for when there is no usable push name, so the lead always carries a name.
  (D) **`fee_enquiry` and `salary_enquiry` are deliberately left alone**, and the assertion
  excludes them by name. They are a money QUESTION, not an intake — two fields, and
  `route_after_rag` only lets them collect when nothing else is in hand. Asking a name
  there turns a price question into a form, which is the 2026-09-07 defect that produced
  *"But I come here for passport renewal not for care"*.
  Verified live: a new number gets *"I'm Claire, Ming Hwee's AI assistant. May I know your
  name?"*, a client on file gets *"Hi Vaidik, welcome back — may I know your helper's
  name?"*, and home leave behaves the same. `renewal` is 3 fields, `home_leave` 4,
  `insurance` 4, `replacement` 8.

- **2026-09-09** — **The first briefing to reach a real client, and three things wrong
  with it.** The agency's own reading of the transcript, in their words.
  (A) **A numbered list arrived with nothing said in front of it.** The reply went from
  *"The cost is approximately $450."* straight into *"1. Copy of your NRIC"* — no sentence
  naming what the list was. Their question is the whole argument: *"it didn't acknowledge
  that these are the documents, so how will the user know these are the documents?"* Every
  list now gets a lead-in sentence, written by the model rather than fixed, because a
  fixed one repeated twice in the same message is the formula `strip_repeated_opener`
  exists to stop.
  (B) **The process is back — but only the client's half of it.** *"After the document,
  tell the user, this is the further process you have to follow."* This is NOT the process
  removed at the 2026-09-09 meeting: that was the embassy appointment and the runner, our
  own processing, and it stays out. What they are asking for is the other half — confirm,
  pay, send the documents, sign the forms, hear back — and **nothing in the knowledge base
  said it.** Every row that answers "what is the process for renewing a passport" describes
  the embassy visit, so widening the instruction alone would have been an invitation to
  improvise a process, which is the single worst thing this bot can do. One row was written
  (*"What happens next once I confirm my helper's passport renewal?"*) and it names no
  appointment, no runner and no embassy — asserted mechanically. `BRIEFING_QUERY` asks for
  it and still deliberately never says **"process"**, which is the word that pulls the
  embassy rows to the top of the set. The payment step is the agency's own, from the same
  meeting: confirm → payment → forms → processing. **Nothing in the bot takes money**; the
  row only tells the client who will raise it and when.
  (C) **`BRIEFING_MATCH_COUNT` 8 → 10, and this was the trap.** With the query asking for
  next steps as well, the **cost** row fell off the end of the retrieved set — measured at
  rank 9 (0.461) for all three nationalities. The briefing would then have said the price
  was not in our records, which is precisely the 2026-09-08 defect. Verified at 10: the
  next-steps, timing, cost, documents and nationality rows all survive for PH, ID and MM.
  (D) **It asked for a decision it had already acted on.** *"Would you like to go ahead? I
  have passed everything to our team, and a live agent will connect with you shortly. In
  the meantime, is there anything else I can help you with?"* — three endings, two of them
  contradictory. The agency: *"If it is asking, would you like to go ahead, then why is it
  telling, I have passed everything to our team?"* The ticket **is** raised on that turn, so
  the handover line is the true half and the question is the one that goes. The go-ahead
  question was Thomas's ask on 2026-09-09 and lasted one live conversation; it was right in
  a flow where the briefing came before the handover, and this briefing does not.
  (E) **The clamp had to grow with the message.** 14 → 20 sentences on a briefing turn.
  `clamp_reply` masks a list MARKER's full stop but not the one ending the step, so two
  lists of five spend ten of the budget before a word of prose.
  **Checked, and already correct: the ticket is raised.** Their last line was *"We have to
  raise the ticket after all the information we have collected"*, so the conversation in the
  screenshot was read from the database rather than assumed — **CB-2026-0003**, opened
  10:45:44, four seconds before the briefing was sent, carrying all four collected fields, a
  description and a lead. It reached the portal **unassigned**, which is §9.1 and needs two
  business decisions, not code.
  Verified live for all three nationalities: heading, timing, cost, an introduced document
  list, an introduced list of the client's own steps, and one closing line. No runner, no
  appointment being booked, nobody accompanying her.

- **2026-09-09** — **Warmth, from Thomas's note: *"she currently feels quite
  transactional — like a form, not a conversation. Since she has persistent memory, we'd
  like to use that to make her warmer and smarter."*** Three asks; two done as asked, one
  refused with evidence, and a latent defect found underneath.
  (A) **A returning client is greeted by what we last talked about.** `returning_note` had
  forbidden ALL detail — *"no details of who, when or how many, we are not showing them
  their file"* — written to stop the bot reciting somebody's record at them. Thomas asked
  for the opposite of the half that matters: *"Recognise them by name if known, reference
  their last enquiry ... This alone will make repeat customers feel remembered rather than
  processed."* It now refers to **one** enquiry, the most recent, and only what it was
  about, then asks whether this follows on or is new. The rest of the ban stands: no
  dates, no counts, no history read back. Verified live on three states — with a previous
  enquiry (*"Welcome back — is this for the childcare arrangement you previously enquired
  about, or something new?"*), with nothing on file (welcomes back, invents nothing), and
  a first-timer (no welcome back at all).
  (B) **The intrusive questions say why.** `_WHY_WE_ASK` supplies the REASON and not the
  wording, the same rule `_COLLECTION_PURPOSE` follows, because a fixed lead-in repeated
  four times in one conversation is the formula `strip_repeated_opener` exists to stop.
  Live: *"Got it — do you have any pets at home, such as dogs or cats? We ask so we only
  recommend helpers who are comfortable around animals."* and *"so we can set clear
  expectations with her beforehand, how would you prefer to arrange her rest days…"*.
  **The plain ones are untouched**, which he was equally explicit about: home type and
  household still go out short and direct. Keyed on the field key, so the three carry into
  `transfer_employer` through `_hiring_field` with no second copy (§9.8).
  (C) **`budget` is deliberately NOT in that set, and Thomas named it.** Measured four
  times: told to explain why it wants a budget, the model supplies a helpful salary range
  from its own knowledge, `ungrounded_figures` discards the entire reply, and the client
  receives the bare question **with no reason at all** — worse than not explaining, plus a
  wasted call. Rewording the reason to contain no money word did not help. The way to
  close it is data: a grounded salary band in the knowledge base would survive the guard
  and carry the explanation with it. That is Ming Hwee's to supply.
  (D) **And that testing found a live defect that predates all of it.** Every `budget`
  turn was already being discarded. `budget`'s own **options are the salary bands**
  (`below $500, $500-600, $600-700, $700-800, above $800`) and `_field_guidance` tells the
  model to offer two or three as examples — but `ungrounded_figures` checks the message,
  the history, the records and the collected values, and **never the field list the
  question came from**. So the bot was instructed to say a figure and punished for saying
  it, on every hiring conversation, silently, because a guard falling back to a correct
  question looks like nothing going wrong. `_write` now takes the asked field's options as
  grounding. After: *"Do you have a monthly salary budget in mind, such as $500–600 or
  $600–700?"* — and an invented *"$1,200"* is still caught.
  (E) **A bare "no" to the extra-duties question was being re-asked.** `_YES_NO_QUESTION`
  only recognised an auxiliary **opening** the question, and `special_duties` is written
  *"Beyond the usual cleaning and cooking, **would** she need to…"* — a yes/no question
  wearing a subordinate clause. Exactly the anchoring mistake `_ASKS_SOMETHING` made in
  the other direction on 2026-09-08. `_yes_no_question()` now also tests the clause after
  a comma; `helper_profile` has no auxiliary anywhere and still re-asks, which is the case
  the rule was written for.
  **Not done, and it needs a decision.** Thomas suggested a closing line with timing —
  *"A live agent will reach out within 24 hours"*. `strip_handover_talk` removes promised
  times on purpose, and a promise the agency cannot keep is worse than none. If 24 hours
  is a commitment Ming Hwee wants to make, say so and it becomes a deliberate carve-out;
  it should not be smuggled in as a prompt tweak. The rest of his closing ask — reassuring
  next steps — is already the handover line.
  **Also observed working:** the acknowledgement he asked for more of. Every verified turn
  opened *"Got it"* / *"Got it, no smoking"* before the question.

- **2026-09-09** — **Passport renewal, rebuilt around what the client actually needs to
  know.** From the client meeting: *"the bot should not leave the client confused. By the
  end of the conversation, the client should know what the service costs, how long it
  takes, what documents are required, what they need to do next."*
  (A) **Two questions removed.** *"Is she currently in Singapore, overseas, or on home
  leave?"* was called **irrelevant** to a passport renewal outright, and the work permit
  question goes with it because *"passport renewal and work permit renewal are completely
  separate processes"* — asking about one inside the other invites a client to think we
  are handling both, when a renewal is its own enquiry with its own $695. Both were added
  on 2026-09-02 on reasoning the client has now corrected. Removed from the LIST, not the
  codebase, exactly as `_case_id()` was: a volunteered permit expiry is still extracted
  and still reaches the ticket. 6 fields → **4**.
  (B) **The briefing is now timeline → cost → documents**, Shirley's own summary, and it
  **ends by asking whether they want to go ahead** — Thomas's point that a passport
  renewal is straightforward enough to price up front and ask for a decision. The cost
  came first as of 2026-09-08; the meeting reordered it.
  (C) **It no longer explains how we do the work.** Their exclusion list is explicit: no
  appointment being booked, no description of how it is arranged or attended, no runner,
  nobody accompanying or collecting her. It is internal processing and it was arriving
  before the client had even said yes.
  (D) **The rows were edited, not just the instruction.** The briefing quotes them, and an
  instruction not to mention a runner sitting beside a record that describes one is a
  fight the record usually wins — the cost row literally read *"the runner who takes her
  through the appointment"*. Five corrections: `roughly` → **`approximately`** (asked for
  by name) on all three timelines, and the embassy/printing/shipping/operating-hours
  detail out of each. **The nationality-specific process and embassy rows are deliberately
  LEFT** so a client who asks outright still gets a straight answer — the exclusion is
  about what we volunteer. Flagged for the agency in case they want those gone too.
  (E) **`BRIEFING_QUERY` stopped asking for "the process".** It was putting the process
  rows at the top of the retrieved set, which is the model's strongest hint about what to
  write. It now asks for the timing, the cost and the documents.
  Verified live for all three nationalities: heading, timeline, cost, documents, then
  *"Would you like to go ahead?"* — with no embassy, appointment or runner anywhere, and
  Myanmar still correctly deferring the price to a consultant.
  **Not built, and it needs the agency:** payment. Their stated end state is a payment
  link in the flow, then forms, then internal processing. Nothing here takes money.

- **2026-09-08** — **`reset-ui/`: clearing a conversation from a web page instead of a
  terminal, and the foreign keys that made "also delete the lead" a real question.**
  A separate Next.js app in its own folder, deployed to its own Vercel project. It
  imports nothing from `app/`, calls no chatbot endpoint, and changes nothing in `app/`
  or `portal-ui/` — deleting the whole folder cannot affect the running bot. The delete
  path mirrors `scripts/reset_conversation.py` step for step and in the same child-first
  order, including the LangGraph checkpoint, which it reaches over a direct Postgres
  connection for the reason the script gives: those three tables are created outside
  PostgREST's schema cache and the REST client is not a reliable way to reach them.
  (A) **It can delete an employer lead, which the script refuses to do.** That refusal is
  deliberate and documented — `leads` holds real sales pipeline — so the client's
  instruction was honoured with conditions rather than by removing the protection: only a
  lead **explicitly ticked by id**, never a phone sweep; only after the lead's number,
  name, status and age have been shown; and only when nothing else references it.
  Deleting the lead **and** the checkpoint together is also the procedure §10 already
  prescribes, since deleting the lead alone is what broke conversation 36.
  (B) **`leads` has THREE inbound foreign keys and every one is `ON DELETE NO ACTION`** —
  `cb_tickets.created_lead_id` (§9.5), `lead_activities.lead_id` and
  `employer_service_requests.converted_lead_id`, confirmed against the live database
  rather than assumed. So a lead delete fails outright on any of them. All three are
  checked **before** the lead is offered as deletable and **again** at the moment of
  deletion, because the page may have been open a while. Not theoretical: of the four
  employer leads in the database, **two were blocked by `lead_activities`**, and without
  the check the client would have been shown a raw Postgres foreign-key error. Tickets on
  the conversation being cleared are deliberately NOT blockers — they are deleted first,
  in the same operation, which is the whole reason the two happen together.
  `leads_candidate` has no inbound foreign keys and is never blocked.
  (C) **A lead can be cleared with no conversation.** Found while testing: a number with a
  lead but no thread showed the lead and offered no way to remove it.
  (D) **`lib/phone.ts` is a line-for-line port of `app/utils.py`** and each function names
  its Python original. The two must stay in step — a mismatch means the tool reports "no
  conversation" for a client who has one, or offers up somebody else's row. This is the
  §9.8 duplication risk accepted knowingly, because the alternative was making the
  chatbot service a dependency of the page. For the same reason the lead-blocker rule is
  **one module with two callers**, not two copies.
  (E) **Safety.** The service-role key never reaches the browser (no `NEXT_PUBLIC_`
  variable exists); one shared password, compared timing-safely; the API accepts only a
  phone number, one conversation id and lead ids, and table names are never taken from
  the request; the reset re-resolves the conversation from the phone and refuses if it no
  longer matches what the page was showing; and an optional `RESET_ALLOWED_NUMBERS` gate
  fails closed exactly as `BOT_ALLOWED_NUMBERS` does. There is no unscoped delete in the
  codebase. `wp_chat_summaries` is left alone — nothing in `app/` reads it and the script
  does not touch it.
  (F) **The drift is caught mechanically, not by intention.**
  `scripts/selfcheck_reset_ui.py` parses both implementations and asserts they clear the
  same tables and blank the same 13 columns, and **compiles `lib/phone.ts` and runs it**
  against `app/utils.py` on 12 inputs rather than reading it. Add a table to the Python's
  `WIPE_TABLES` and forget the TypeScript and it fails, naming the table — verified by
  injecting exactly that fault plus a dropped `contact_type`, and confirming both were
  caught. `scripts/seed_reset_ui_testdata.py` creates and removes a disposable
  conversation on a reserved number for testing the UI by hand.
  Verified against the live database with a seeded conversation (4 messages, 1 ticket,
  1 handover, 2 checkpoint rows, 1 lead), deleted afterwards: every row confirmed gone by
  direct SQL, the conversation back at `bot_active` with a fresh thread and identity
  cleared, and the other 55,802 messages untouched. Also verified: the lead-only path, a
  blocked employer lead refused with its reason, a stale conversation id refused with
  nothing deleted, and both wrong and missing passwords rejected.

- **2026-09-08** — **A broadcast silenced the bot on a live conversation, and the
  client's next message got nothing back.** Not a flow bug — the agent detector.
  (A) **What happened.** The agency broadcast a number-migration notice to about fifty
  clients. `handle_outbound` treats any outbound message we did not send as a human agent
  taking over, and stands the bot down. `is_auto_reply()` exists to stop exactly that, and
  it worked for most of the estate — the log is full of *"Ignoring WhatsApp Business
  auto-reply on conversation N"* — but conversation 3766 was read as an agent, went to
  `bot_status=human_active`, and the client's *"hi i want to renew my helper passport"*
  was answered with silence. Confirmed by reading the row, not inferred.
  (B) **Why the detector cannot catch the start of a broadcast.** It is retrospective: it
  counts how many conversations ALREADY hold this exact body, and needs three. So the
  first copies of a brand-new broadcast are, by construction, indistinguishable from an
  agent typing — every broadcast the agency ever sends takes the bot down on the first
  conversations it reaches.
  (C) **And a negative verdict was cached forever.** `_AUTO_REPLY_VERDICTS[normalised] =
  verdict` stored the "no" as well as the "yes". If the very first copy of a broadcast is
  evaluated before three rows exist — which is the normal case — that "no" is pinned, and
  every one of the remaining forty-nine copies short-circuits to it. That is the whole
  estate silenced by one broadcast, and it is luck rather than design that it did not
  happen this time. Only positive verdicts are remembered now.
  (D) **Two fixes, because one is not enough.** The same body seen on **two** different
  conversations within one process run is a broadcast — a human does not send sixty
  identical characters to two clients in the same breath — so recognition no longer waits
  on database writes. And `_undo_broadcast_standdowns` reverses the stand-downs the
  earlier copies already caused, via a new `handover.undo_agent_takeover` that restores
  `bot_active` **without** minting a fresh thread: `back_to_bot` does mint one, which
  would throw away a collection the client is four questions into. Verified: copy 1 is
  still missed (nothing exists to distinguish it), copy 2 onward is caught, copy 1 is then
  un-silenced, and a genuine agent reply still stands the bot down.
  (E) **`scripts/unsilence_conversation.py`.** `--list` shows stood-down conversations on
  numbers the bot actually serves — 208 threads sit in `human_active` and almost all of
  them are the portal doing its job, so the allowlist is the only filter that means
  anything. Naming a number puts the bot back on it, thread and checkpoint kept.
  Deliberately not `reset_conversation.py`, which deletes.
  **Checked after the fix: zero allowlisted conversations are stood down** — but that was
  run against a local `.env` with 11 numbers while the server's gate has 17, so run
  `--list` in the container to confirm the other six.
  (F) **And the first copy, once the agency showed us the text.** The counting rules
  above catch a broadcast from its second conversation; the first has nothing to compare
  against. `_BROADCAST_MARKERS` closes that with the one thing a mass announcement cannot
  hide — who it is addressed to. Nobody writes *"Dear Valued Customer"* to a client they
  are already talking to about their helper's passport. Kept strictly to that test:
  **"operating hours" is deliberately NOT a marker**, because an agent answering *"what
  time do you open"* would say it, and a rule that swallows a real agent is worse than the
  bug it fixes — verified against four genuine one-to-one agent replies, one of which
  quotes the opening hours in full. A one-off announcement carrying none of these phrases
  can still be matched outright by putting its exact text in `WHATSAPP_AUTO_REPLY_TEXTS`
  in `.env` (`||` separated).

- **2026-09-08** — **The passport-renewal briefing moves to the end of the collection,
  gets a heading, and can no longer be lost or priced from another nationality.**
  (A) **It never reached the client at all, and the transcript says why.** After the
  client answered *"myanmar"* the reply was *"When does her current passport expire?"* —
  which is `passport_expiry`'s hand-written question **word for word**, i.e. the
  fallback `_write` returns when a guard discards the generated reply. So the briefing
  WAS written and then thrown away (most likely on formatting: `looks_like_document`
  still bans bullets and bold even with `allow_steps`). The turn then recorded
  `briefed_services = ['passport_renewal']` **regardless**, so it was never tried again
  and the client went from nationality straight to handover having been told nothing.
  `briefing_lost` compares the outgoing reply against the fallback and only records the
  briefing as given when it actually survived; a discarded one is logged as an error and
  retried on the next turn.
  (B) **It now happens after ALL the questions, not after the nationality.** Agency's
  instruction on seeing the above: *"After all the questions it should reply with that
  process message ... so that the user would be able to understand what is happening
  next."* It is now part of the closing message — everything collected, then the
  explanation, then the handover line. That also removes the mid-flow interruption
  entirely.
  (C) **Heading, then cost, then timing, then process**, their order: *"the cost should
  be first, then the estimated time, and then the process ... Also, add the heading of
  the message."* The heading was optional in the first version and appeared in one reply
  out of three, so it is now required outright; and the steps are explicitly told to take
  their own lines, because one run-through came back as a single paragraph with
  *"1. ... 2. ... 3. ..."* inline, which is unreadable on a phone.
  (D) **$450 was quoted for a MYANMAR helper.** The fee row reads *"$450 for a Filipino
  helper and $450 for an Indonesian helper ... if your helper is of another nationality,
  tell us and a consultant will confirm the cost for her embassy"* — so the figure is
  genuinely in the retrieved records and `ungrounded_figures` passed it happily.
  **Grounded is not the same as true:** it is the other two nationalities' price, quoted
  to a client whose price we do not have. `FEE_BY_NATIONALITY` records which
  nationalities each service actually has a price for (`passport_renewal` and
  `home_leave`: PH and ID only), and where hers is not among them the briefing is told
  outright not to quote, adapt or range the one beside it, and to say a consultant will
  confirm. Verified live: Myanmar now opens *"A consultant will confirm the cost for her
  embassy"* and gives the timing and the three-form route in full.
  Verified end to end for all three nationalities: heading present, cost then timing then
  process, line breaks intact, and no route crossing — Indonesian gets the runner
  collecting her from home and a passport copy, Filipino gets attending in person with
  her ORIGINAL passport and the five signed forms, Myanmar gets the Undertaking of
  Employer Form, Standard Employment Contract and Information Sheet.
  `selfcheck_flows.py` is 177 assertions; `smoke_nodes.py` is 32 states.

- **2026-09-08** — **The passport-renewal name comes from our records or from the
  client, never from WhatsApp; and the briefing leads with the money and the time.**
  Both from the agency's test of the new flow.
  (A) **"Hi Vaidik, I'm Claire ... May I know your helper's name?"** went to a number we
  had never spoken to, skipping the employer's own name entirely — because
  `_with_push_name` filled `full_name` from the WhatsApp profile (2026-09-01, to stop the
  bot asking for a name it had just used in its greeting). Their rule now: *"ask for the
  name first if the name is not in the database. If the name is in the database ... greet
  them before moving forward."* `NAME_FROM_RECORD_ONLY` makes the push name no evidence
  at all on this flow — it is a label the client set on their own profile, and this flow
  collects the name that goes on embassy paperwork.
  (B) **"In the database" needed a source, and `customer_name` is not one.** It is
  written from the push name when the conversation row is created, and the identity patch
  only fills it *when empty* — so for a known employer it is still the push name, not the
  name on their file. New `contact.get_record_name()` reads `employers` directly and the
  webhook puts it on every turn as `record_name`; `_known_fields` fills `full_name` from
  it before anything else. Verified live: a new number gets *"Hi, I'm Claire, Ming Hwee's
  AI assistant. May I know your name?"*, a client on file gets *"Hi Vaidik, ... may I know
  your helper's name?"*. Every other flow is untouched — the old behaviour was itself a
  fix, and they asked for this flow.
  (C) **Suppressing the field was not enough.** `_contact_block` prints
  `- WhatsApp name: Vaidik` into the system prompt, so the model would have written "Hi
  Vaidik" and then asked for the name. The prompt state drops `customer_name` on these
  flows when no record name exists.
  (D) **The briefing now opens with the fee and the lead time.** Their words: *"It is
  going straight forward, like 'We handle it for you.' We don't want this thing: We have
  to tell the estimated time and the cost. and then We move forward to the process."* Both
  nationalities now open *"The fee is $450, and it usually takes about 3 working days"* /
  *"about 6 to 8 weeks"*, then the steps, then the invitation to ask.
  (E) **It also claimed a figure it had was missing.** The live briefing said *"The fee
  is not stated in our records, so I'll check the exact amount with the team"* — and the
  client asked in the next message and was told **$450**, which had been in the retrieved
  set all along. The note now says outright not to claim something is missing without
  reading for it, and not to soften an exact price into "approximately".
  (F) **`UnboundLocalError` a second time in two changes**, and caught the same way: the
  push-name suppression read `system_prompt_state` a hundred lines above where it is
  built. `smoke_nodes.py` failed seven states. The flag is set early and applied at the
  build, the same shape as `client_asked`. **Twice in one day is the pattern, not the
  accident: this file is long enough that any new flag read in more than one place needs
  `smoke_nodes.py` run before it is believed.**
  `selfcheck_flows.py` is 169 assertions; `smoke_nodes.py` is 31 states.

- **2026-09-08** — **Passport renewal now explains itself.** Agency: *"firstly ... ask
  for the employer's name by greeting them by name and ... the helper's name ... then the
  nationality ... then we have to tell them the whole process, the documents required, the
  cost/fees, and how long it takes ... a new user doesn't know how the process is going
  on."*
  (A) **The flow asks the client's own name, first.** It was the only thing rule 1c
  needed and the one field this flow never had, so on a number we do not already know
  Claire opened cold. Portable and filled from the WhatsApp push name. 5 fields → 6:
  name, helper's name, nationality, then the rest.
  (B) **`BRIEFING_AFTER` — a service that stops and explains itself, once, on the turn
  the field it depends on is answered.** For a passport renewal that is the nationality,
  and the agency's reasoning is the design: the documents, the embassy visit and the lead
  time all differ by it, so there is nothing honest to say before we know it and no
  reason to make the client drag it out a question at a time afterwards. Deliberately NOT
  the opening turn — briefing before the nationality produces *"it depends on her
  nationality"*, the exact defect fixed on 2026-09-04.
  (C) **The briefing turn retrieves what the client is about to be told, not what they
  just said** — they said "Indonesian". `BRIEFING_QUERY` asks for the process, the
  documents, the cost and the timing together, at **8 rows rather than 5**: measured, at
  5 the TIMING row was the one that fell off the end, so the briefing could not say how
  long it takes. Verified end to end against the live model for both nationalities, and
  every claim in both replies was checked back to the row it came from — the Filipino
  reply's *"processed and printed in the Philippines, shipped back"* is verbatim from the
  KB, not invented.
  (D) **It is route-correct, which is the whole point.** An Indonesian client is told the
  runner collects her from the home, a copy of the passport is enough, $450, about 3
  working days. A Filipino client is told she attends in person, her **original** passport
  is required, the five embassy forms need original signatures, $450, 6 to 8 weeks.
  Neither reply named the other's route, even though the retrieved set contains rows for
  both (the Myanmar no-embassy-contract row comes back inside a Filipino search at 0.445).
  (E) **Two things had to be gated, and the second was a real design flaw.** The briefing
  waits a turn if the client asked us something — answering them comes first. And it never
  fires on a **parked** topic: only the collector briefs, `blocked_topic_responder` never
  sets `briefed_services`, so without that test every remaining turn of a ticketed
  conversation would have retrieved the briefing set instead of its own answer — which is
  precisely the transcript the agency sent. Found by a self-check going red, not by review.
  (F) **Cross-questioning after the briefing, which is what they asked for.** Five
  follow-ups run live: *why do you need my NRIC*, *original or copy*, *is $450 final*,
  *what if her work permit expires too*, *can she go by herself*. Two failed and are
  fixed. *"what if"* carried no question mark and none of `_ASKS_SOMETHING`'s openers, so
  the client's question was simply ignored — and `_VALUE_IS_QUESTION` already read it as a
  question, so the two patterns disagreed about the same words, the exact mismatch the note
  between them warns about. And *"can she go to the embassy by herself"* was answered
  **"Yes"** for an Indonesian helper, reversing a fact the bot had stated three messages
  earlier; `ANSWER_THEN_ASK_INSTRUCTION` said how to answer but never said not to
  contradict the records, and a yes/no question is the shape most likely to be flipped by
  an agreeable model. It now leads with the runner accompanying her. **Not claimed as
  fully solved:** the reply still opens *"Yes, she can go by herself, but..."* — the
  operative fact is now there, the hedge is model style.
  (G) **`UnboundLocalError` again, caught again.** The briefing block reads whether the
  client asked a question ~100 lines above where `answer_first` was assigned — the same
  shape as 2026-09-04. `smoke_nodes.py` failed three states on it. Fixed the same way that
  one was: one value, `client_asked`, computed once and read by both.
  `selfcheck_flows.py` is 162 assertions; `smoke_nodes.py` is 29 states.

- **2026-09-08** — **Six defects from the agency's live round on new hiring and
  passport renewal. One is a regression shipped the same morning.**
  (A) **`requirement` was asked three times and the client had to say so.**
  *"General house work"* → re-asked → *"Only general housework"* → re-asked → *"I have
  tell several time I need general housework"*, and the flow only moved on because
  `max_asks` ran out. Cause: `_undecidable_gate_keys`, added that morning for the
  transfer gate deadlock, assumes a field's gates cover its whole answer space. They do
  on `transfer_direction` — two opposing gates, two options, every valid answer opens
  one. They do **not** on `requirement`, whose gates are `children_detail` (childcare)
  and `elderly_detail` (eldercare) while its own declared options include *"general
  housework and cooking"* — a complete, correct answer that opens neither. So a good
  answer was read as "the gate did not understand this", blanked, and asked again.
  `_gates_are_exhaustive` now derives the test from the field's **own options** — the
  rule fires only where every declared option opens some gate — so a new gate or a
  reworded option cannot leave it stale, and a field with no options is left alone. The
  transfer deadlock the rule exists for still fires.
  (B) **A promise to answer a question nobody asked.** *"6 bedroom and 6 bathrooms are
  there"* matched `_ASKS_SOMETHING`'s `are there`, so the collector believed a question
  was outstanding and closed with *"I'll confirm your question with the team and come
  back to you"* — leaving the client waiting for a reply that could never come. `is
  there`/`are there` now only count when they **open** the message, which is what they
  do as interrogatives; trailing, they are ordinary Singaporean and Indian English for
  "there are". `_VALUE_IS_QUESTION` anchors all of its own alternatives at `^` for
  exactly this reason — these two were the pair left unanchored.
  (C) **A bare "Yes" closed an open question.** *"Any preference on her age or how much
  experience she should have?"* → *"Yes"*, field closed, and the agent was handed a
  preference with no content. `_BARE_YES_NO` (a bare yes/no and **nothing else**, so
  *"Yes all"* still answers the extra-duties question) plus `_YES_NO_QUESTION` (does the
  question open with an auxiliary verb) re-ask once. `<=` on the ask count, not `<`: both
  fields this was written for, `helper_profile` and `additional_notes`, are `max_asks=1`,
  so the ordinary limit would have ruled out the re-ask on precisely the two cases.
  (D) **A parked passport renewal refused a price question we can answer.** *"Ok what is
  cost"* and *"I'll ask you the feesa"* both got the holding line. `_GENERAL_INFO`
  required *"what is **the** cost"* and listed no fee/price/charge in that branch, so a
  $450 answer was passed to a human. Both fixed.
  (E) **The widening retry reopened the wrong-price hole closed hours earlier.**
  `_service_filter` keeps the filter for `FEE_STATED_SERVICES` so another service's fee
  cannot be quoted — but the retry below it drops the filter whenever the filtered score
  is under the floor, and a terse *"what is cost"* inside a **passport** renewal scores
  0.361, so it widened and the top row was the **work permit** renewal at **$695** where
  the answer is **$450**. Scoped to a PRICE question via `_PRICE_QUESTION`, deliberately
  excluding timing words: the 2026-09-03 case this retry was written for is *"How much
  time it takes in renewal"*, and it still widens exactly as before.
  (F) **A fee question is tagged with the service's COST, not the service.** The KB
  phrases these rows *"How much does it cost to renew my helper's passport?"*, and
  `"(passport renewal)"` alone put *"what is cost"* at **0.367** — under the floor, so
  `_answerable()` read False and the client got a holding line for a figure we hold.
  Measured across six phrasings and every service: `"(cost of passport renewal)"` scores
  **0.503–0.566** against 0.362–0.465 and returns the right row every time. Renewal,
  transfer, replacement and direct hire all improve; home leave and replacement move by
  under 0.02 and keep the same top row.
  (G) **"okayyyyyyyyyyyyyyyyyyyyyyyyyyy" was answered** with the handover line the client
  had already been given twice. `_ACK` ends its alternatives on `\b`, and "okay" inside
  "okayyyy" has no word boundary after it. `_unstretched` tries the message as written
  and both de-elongated readings — collapsing a run to **one** letter recovers "okayyyy"
  → "okay", collapsing it to **two** recovers "goooood" → "good", and no English word
  carries three identical letters in a row, so neither reading can invent an
  acknowledgement.
  **What worked, verified in the same transcripts:** the stepped six-step process answer
  went out correctly on a parked topic, the per-nationality documents answer was right
  for an Indonesian helper, and the timing answer (3 working days) was grounded.
  `selfcheck_flows.py` is 148 assertions; `smoke_nodes.py` is 27 states.

- **2026-09-08** — **The consolidated cost + timeline table: the last content gap
  closed, three stale rows corrected, and the money-question defect that would have
  quoted the wrong price anyway.** 7 rows, 3 corrections, 2 code changes.
  (A) **The work permit renewal fee exists: $695.** *"No agency fee for work permit
  renewal anywhere in the KB"* has been the standing gap since 2026-09-04 and is why a
  cost question on that service could only ever be deferred. `renewal` is a small-ticket
  service and is not in `COST_WITHHELD_SERVICES`, so it goes straight out. **That was the
  last content gap.**
  (B) **A fee is stated only where the agency stated one.** Their instruction: *"the
  service which do not have the timeline and cost that means we dont have to open that
  live agent will handle that"*. New hiring, direct hiring, replacement and transfer get
  no figure — the first two were already withheld mechanically, and `replacement`,
  `transfer` and **`transfer_employer`** joined `COST_WITHHELD_SERVICES`. The employer
  key matters: an employer transfer runs under its own service key, so leaving it out
  would have withheld nothing on the half that actually asks about cost. Deferral rows
  were written for replacement, transfer and direct hire so the bot says *why* rather
  than going quiet.
  (C) **Three existing rows ANSWERED these questions with different numbers, and were
  corrected rather than stacked.** *"How long does it take to hire a domestic helper"*
  said **6-8 weeks** overseas and **3-4 weeks** for a transfer already here; the table
  says **4-6 weeks**, and that 3-4 also disagreed with the transfer rows (1-2 weeks).
  *"How do I renew my helper's work permit"* said **4 weeks**; the table says about a
  week, ~3 days processing. *"How long does a transfer take"* gave only the MOM approval
  window (1-3 working days) as the answer to how long a transfer takes, which understates
  it — the client is asking about interview-to-deployment, which is 1-2 weeks. Direct
  hire (2-3 / 4-6 weeks) and passport renewal already matched and were left alone.
  (D) **Loading the fees would not have worked on its own.** Measured after loading,
  before any code change: a bare *"how much does it cost"* returned **Form A's hiring fee
  schedule** (0.472) as the top record **inside every service** — renewal, passport
  renewal and home leave included, none of which withholds a price. Two causes, both
  already documented here in another form.
  First, `_search_query` tagged the query *"(fee enquiry)"* — **tagging it with itself**,
  exactly the 2026-09-07 `process_question` defect. The money intents were deliberately
  excluded from that fix on the grounds that "money IS a subject", and that is half
  right: *what we charge for X* is a question about X. `fee_enquiry` is now in
  `_SUBJECTLESS_INTENTS`; **`salary_enquiry` is not**, because what a helper earns is
  about the helper, and service-tagging it measured **worse** (0.505 → 0.446 on *"what
  salary should I budget"*, swapping a direct answer for a general one). A fee question
  with nothing else in flight still searches bare.
  Second, `_service_filter` drops the filter on any money turn — right when the figures
  live somewhere else (the 2026-09-02 salary case), wrong when this service states its
  own price. Unfiltered, *"how much does it cost"* inside a **passport** renewal returned
  the **work permit** renewal row: **$695 quoted where the answer is $450**, and the same
  on *"what is the fee"* and *"how much do you charge"*. That is not a vague answer, it
  is a false one. `FEE_STATED_SERVICES` keeps the filter for those three; none of them
  collects a money field, so the other two widening rules cannot want it dropped either.
  After both: every service returns its own cost row — renewal 0.466, passport renewal
  0.486, home leave 0.588, replacement 0.603, transfer 0.595, transfer_employer 0.626,
  direct hire 0.668 — **16 probes, none below the floor**, and the salary probes unmoved.
  `selfcheck_flows.py` is 130 assertions. **No content gap remains.** Still open and
  needing Ming Hwee, not code: the medical insurance minimum (§9.14), the Settling-In
  Programme window, the Myanmar passport route, and who receives leads (§9.1).

- **2026-09-08** — **Replacement: the document checklist and the nine steps, and the
  contract clause that was answering every question in their place.** 9 rows plus 1
  shared.
  (A) **Fourteen rows already carried `service_type='replacement'` and not one of them
  said how a replacement is done.** Two are FAQ answers (the guarantee, and what to do
  about performance); the other **twelve are raw clauses lifted from the Client Service
  Agreement** — refund percentages, entitlement tables, *"subject to the conditions in
  Clause 4"*. With nothing operational to compete, **clause 3.1 was the top match for
  seven different questions**, measured under `service=replacement` before anything was
  loaded: *"what is the process"* 0.417, *"what documents are needed"* 0.443, *"what
  forms do I have to sign"* 0.438, *"how does a replacement work"* 0.483, *"what happens
  when she arrives"* 0.489, *"how long does a replacement take"* 0.484. **Five of those
  clear the 0.40 floor**, so `_answerable()` read True and the widening retry never ran —
  a client asking what paperwork to gather would have been read a refund-entitlement
  clause, confidently. This is the 2026-09-08 direct-hire defect again with a worse
  source: not a wrong row, a *legal* row.
  After: **0.427–0.805, all 23 probes above the floor**, every one of the seven now
  returning a real replacement row, and the four service controls unmoved (new hiring
  0.473, direct hire 0.661, passport 0.502, home leave 0.623).
  (B) **Nothing shared was copied.** The agency's own line is that the incoming
  candidate's half *"mirrors New Hiring"*, and those steps were moved to `general` on
  2026-09-08 for direct hire — so they are already reachable here, verified rather than
  assumed (*"what is an IPA"* 0.530, *"what is the Settling-In Programme"* 0.554, both
  unchanged by this load). Only what is genuinely replacement-specific was written: the
  two forms that stand in for the new-hire fee schedule, the document checklist, and the
  nine steps.
  (C) **One `general` row added, because a real gap showed up while measuring.** *"Do I
  need to buy insurance"* scored **0.000** under `replacement` — nothing in the entire
  knowledge base matched it, because the only row that answers it is phrased *"for a
  direct hire"* and the service filter excluded it. Filed as `general` rather than copied
  three ways (§9.8). It is now top for that question under `direct_hiring`, `new_hiring`
  **and** `replacement`, with the direct-hire-specific row still second at 0.512, so
  nothing was displaced out of the set the model receives. **No insurance minimum is
  stated** (§9.14); the $5,000 bond is phrased the way the existing direct-hire row
  phrases it, deliberately clear of the words `quotes_hiring_package_cost` fires on.
  (D) **That exposed a hole in the vetting.** A `general` row is retrieved from inside a
  `new_hiring` or `direct_hiring` conversation, where the cost guard runs on the reply —
  but the row checks only tested `COST_WITHHELD_SERVICES` rows, because until now no row
  was deliberately written into `general`. `selfcheck_flows.py` now asserts no `general`
  row trips it, and that none states an insurance minimum.
  Kept OUT as internal: creating and attaching the employer account, the dashboard that
  shows the matched profiles, the partnering agent by that name, notifying the transport
  company, and case closure. **No replacement fee is stated** — the source names a
  "Replacement Services & Fees form" but gives no amount, and the existing FAQ row
  already says a replacement inside the guarantee period carries no additional agency
  service fee; a figure invented beside that is how the KB starts contradicting itself.
  `selfcheck_flows.py` is 114 assertions. **Remaining KB gap: the agency fee for work
  permit renewal.**

- **2026-09-08** — **Home leave: the per-nationality checklist, the fees, the process,
  and the question the whole service turns on.** 12 rows, one new field, one guard.
  (A) **The knowledge base held three home-leave rows and none of them was
  operational** — is it compulsory, who pays for the flights, and one untitled chunk.
  No documents, no process, no fee, no lead time, so every practical question about a
  home leave got the holding line. Retrieval through the real path after loading:
  **0.502–0.811, all 17 probes above the floor**, with the new rows top for 12 of them
  and the three controls unmoved (passport process 0.502, new-hiring process 0.473,
  passport cost 0.551).
  (B) **`home_leave` did not ask the helper's nationality**, and it is the field
  everything follows from — more so than on a passport renewal, where the nationality
  changes only the paperwork. Here it changes the paperwork **and the lead time and the
  price**: a Filipino helper needs her ORIGINAL passport, a ticket itinerary and six
  embassy forms returned with original signatures, takes about 4 weeks and costs $400; an
  Indonesian helper needs copies and one form we provide, takes about 2 weeks and costs
  $250. Without it the ticket does not say which embassy, and the retrieval filter is
  dropped when the nationality is unknown, so both routes compete and the top row is
  whichever phrasing scored best. Quoting Indonesia's $250 and 2 weeks to an employer of
  a Filipino helper is the wrong budget against the wrong deadline. The agency's own step
  1 is "confirm nationality and intended travel dates", so this is their question, not an
  invented one. Portable, and the same key `passport_renewal` uses, so a client who has
  already told us is not asked twice. 2 fields → 3.
  (C) **The route caveat generalised from one service to a table.**
  `_ROUTE_BY_NATIONALITY` maps a service to its own pattern **and its own list of what
  not to name**, because the two services are route-split on different things.
  `_HOME_LEAVE_ROUTE_DEPENDENT` carries the timing and the money words that
  `_NATIONALITY_DEPENDENT` deliberately leaves out — and the passport pattern is
  **unchanged**, on purpose: a passport renewal is $450 for either nationality, so making
  it fire on "how much" would suppress an answer it can safely give. Verified by the
  branch actually taken, not by reading it: the caveat is present for a cost, a timing
  and a documents question with the nationality unknown, absent once she is Filipino,
  absent on an ordinary answer, and absent for another service. 10 route-dependent
  phrasings fire, 9 ordinary answers stay quiet.
  Kept OUT as internal: *"confirm embassy appointment availability with the runner"* —
  that instructs our staff. The client-facing fact underneath, that we check what is
  available before giving them a date, is in the timing row.
  **No Myanmar fee, timeline or document list was given, so none is stated** — the same
  rule as the passport fee, and `home_leave` is not in `COST_WITHHELD_SERVICES`, so
  whatever is here goes out and an invented third would go out too.
  `home_leave` is 3 fields. `selfcheck_flows.py` is 106 assertions; `smoke_nodes.py` is
  25 states. **Remaining KB gap: the agency fee for work permit renewal.**

- **2026-09-08** — **A transfer collection drifted into `new_hiring`, and "returning
  client" was offered as an answer to a question our own database answers.** Both from
  the client's retest of the expanded transfer flow.
  (A) **The drift.** Deep into a `transfer_employer` collection the bot asked *"Any
  preference on her age or how much experience she should have?"* and the client answered
  *"yes i want 3 year experienced maid"*. "maid" beside a hiring preference classified as
  `new_hiring` — a **hard `SERVICE_INTENT`**, so it simply won — and the very next
  question was `new_hiring`'s own `hire_source`: *"Are you open to a first-timer, or would
  you prefer someone who has worked in Singapore, worked abroad, or is a transfer helper
  already here?"*, offering a transfer helper to a man who had opened with *"i am looking
  for a transfer helper"*. He replied *"in starting i started with the query i want
  transfer helper then why you asking me again ?"*. **`hire_source` is not in
  `transfer_employer`'s field list at all**, which is what made it diagnosable: the only
  way to be asked it is to no longer be in the transfer flow. The three existing
  stickiness rules all rescue a turn the classifier *could not label* — `other`, no
  service, or a money question — and none of them helps when it picks a different real
  service. `guards.answering_our_question` (already in place from the "3-4" fix that
  morning) now also holds the SERVICE: if our last line ended in a question and theirs is
  not one, the live collection keeps the turn. Guarded on `_named_service`, so *"I also
  want to renew my helper's passport"* is still a genuine switch — verified both ways.
  (B) **"returning client" was one of `referral_source`'s options**, and the model read
  the options into the question: *"How did you hear about Ming Hwee, such as through
  Google, a friend or family member, social media, or are you a returning client?"* —
  put to someone whose `placements` we count on every single turn. Offering it as an
  **answer** is the same defect as asking it outright, which has been banned since
  2026-09-04. Option removed.
  (C) **A returning client is no longer asked how they heard about us at all.**
  `_known_fields` fills `referral_source` from a positive `prior_hires`, the same way
  `first_time_hire` has been filled since 2026-09-04. Only on a positive count: zero
  means "no placement on record", which is not evidence of how a first-timer found us, so
  they are still asked.
  `selfcheck_flows.py` is 99 assertions.

- **2026-09-08** — **The take-on transfer branch asks what a hire actually needs.**
  Agency, after retesting: *"if user is new then ask every question that is related and
  needed for the hiring ... if user is existing then greet them by name and then ask
  further questions accordingly, not end conversation in 4 questions only ... after
  raising the ticket user should be satisfied that yaa i have provided enough details."*
  (A) **4 questions became 18 for a new client.** Working out which helper suits a
  household is the same job whether she is a transfer or a new hire, and the office
  filters on the same form (`candidates.biodata`), so the take-on branch now asks what
  `new_hiring` asks: who the care is for and their ages, the home and its size, her own
  room or sharing, pets, languages at home, nationality, age and experience wanted,
  cooking, extra duties, budget, rest days, anything else, and how to stay in touch.
  **Reused, not copied** — `_hiring_field()` takes `new_hiring`'s own `Field` and swaps
  the gate via `dataclasses.replace`, because duplicated constants that then diverge are
  already a live problem here (§9.8) and both `languages` and `household` have been
  reworded once each. Left out are the three things a transfer has already settled:
  `hire_source` (choosing a transfer IS the answer), `start_timeline` (the agency's own
  2026-09-07 instruction that asking a transfer client when they want it is not
  required), and `first_time_hire` (never asked of anyone).
  (B) **An existing client is asked 9, not 18**, six of them optional — ten of the keys
  are in `_PORTABLE_ACROSS_SERVICES`, so anything answered in an earlier enquiry carries
  over untouched.
  (C) **`returning_note` now fires on every flow.** It was gated on `first_time_hire`
  being in `known`, and `known` is filtered to the current service's own field keys — so
  a key only `new_hiring` defines meant a returning client asking about a transfer, a
  renewal or a passport was never welcomed back. It now also fires on the opening turn,
  which is the same say-once test `purpose_note` uses. Verified: new client gets the
  purpose note and no welcome-back, an existing one gets both, and neither repeats
  mid-collection.
  (D) **A releasing client is untouched** — still 2 questions. The dependent fields
  (`children_detail` off `requirement`, `pet_detail` off `pets`, `email` off
  `update_channel`) keep their own gate rather than `_TAKING_ON_TRANSFER`; their parents
  are take-on fields, so for a releasing client those gates stay *undecided* and the
  questions are never asked. One gate per field is all the dataclass allows, and this is
  why it is enough.
  `transfer_employer` is 25 fields defined. `selfcheck_flows.py` is 92 assertions;
  `smoke_nodes.py` is 23 states.

- **2026-09-08** — **Transfer, round 2 after the client's retest.** The 2026-09-08 gate
  fix worked: the same conversation that produced CB-2026-0004's two useless fields now
  produces `requirement: childcare, preferred_nationality: Myanmar, household: 5,
  budget: $500, full_name: Vaidik Dubey` — an agent can actually match against that. Two
  things the agency had already asked for were still not honoured, and the retest
  transcript showed a third.
  (A) **The timing question is gone from `transfer_employer`.** Their instruction on
  2026-09-07 was explicit — *"A person looking for Transfer helpers are naturally urgent
  to seek for help urgently. This question asked is not required."* — and the retest
  still ended *"When are you hoping to have this sorted?"* → *"ASAP"*, which is the
  answer they said was worthless. Removed from the list, not the codebase, the same way
  `_case_id()` was on 2026-09-04: the objection is to **asking**, and a volunteered date
  is still in the transcript and the ticket's `bot_note`.
  (B) **The household question showed three of its four brackets** — *"roughly 1 to 2, 3
  to 4, or 5 to 6?"* — so a household of seven is told the largest bracket is 5-6. The
  written question named none of its options, so `_field_guidance`'s general "drop two or
  three in as examples" rule applied. Identical to the `languages` defect they flagged on
  2026-09-07 and fixed the same way: the options go into the question, and the
  enumerated-options rule takes over. Fixed in **both** definitions, `new_hiring` and
  `transfer_employer`.
  `transfer_employer` is 8 fields; a take-on client answers four after the direction is
  known. `selfcheck_flows.py` is 88 assertions.

- **2026-09-08** — **Passport renewal: the per-nationality checklist, the fee at last,
  and the first submission that CONTRADICTED rows already loaded.** 4 new rows, 6
  corrections.
  (A) **The conflict.** The agency's document checklist disagrees with their own
  process-flow document loaded on 2026-09-07, in two places that both bite at an embassy
  counter. The Philippines needs the helper's **ORIGINAL passport**; the old rows said
  *"a copy of her passport"* for every nationality, and turning up with a copy wastes an
  appointment that is roughly 2 months out. And the old rows made the **Undertaking of
  Employer Form exclusive to helpers WITHOUT an embassy contract** — i.e. Myanmar — while
  the new checklist lists an Undertaking Form among the **Philippines** embassy
  documents, alongside Annex A and the OFW Information Sheet, neither of which appeared
  anywhere before. The newer document is the explicit per-nationality checklist, so it is
  taken as authoritative for PH and ID and the conflicting rows were **corrected rather
  than stacked** — leaving both would put a flat contradiction in front of a model that
  quotes either. Myanmar is not covered by the new document, so the Myanmar rows are
  untouched; only the claims that those forms belong *only* to the no-contract route were
  rewritten. **For Ming Hwee, not resolvable here: whether the Myanmar three-form route
  still stands as the 2026-09-07 document described it.**
  (B) **The fee exists.** *"No agency fee for passport renewal anywhere in the KB"* has
  been the standing gap since 2026-09-04 and is why a cost question on this service could
  only ever be deferred. **$450** for a Filipino and for an Indonesian helper. No Myanmar
  fee was given, so none is stated — `passport_renewal` is a small-ticket service and is
  not in `COST_WITHHELD_SERVICES`, so whatever is here goes out, and an invented third
  would go out too. Verified the quote does not trip `quotes_hiring_package_cost`.
  (C) **Three more rows**: original-passport-or-copy (the difference PH/ID that decides
  whether we hold her passport), when to start, and the forms we prepare. The process row
  was corrected to the agency's six steps.
  Kept OUT as internal: *"always confirm the appointment date with the runner first"* and
  *"check available appointment dates with the runner before advising the client"* —
  those instruct our staff. The client-facing fact underneath, that we confirm the
  appointment before committing to a date, is in the when-to-start row.
  Retrieval: **0.496–0.628, all 9 probes above the floor**, and every correction verified
  present in the stored text rather than assumed. `selfcheck_flows.py` is 86 assertions.
  **Remaining KB gap: the agency fee for work permit renewal.** Passport renewal's half
  of that long-standing pair is now closed.

- **2026-09-08** — **Work permit renewal: the document checklist and the full process,
  10 rows.** Same treatment as the new-hiring and direct-hire sets. The KB already held
  general FAQ material on renewals — permit validity, what happens if one lapses, the
  6-monthly medical — but not the agency's own checklist, and **not the MOM Renewal
  Notification**, which the source calls essential to apply at all. An employer who does
  not know to look for it cannot start, so it now has a row of its own alongside the
  documents, the steps, when to start, the e-authorisation and its two windows, what
  happens after authorising, the confirmation, what the employer personally does, and
  the medical. Retrieval through the real path: **0.464–0.724, all 15 probes above the
  floor**, with the new rows top for 13 of them.
  Dropped as internal: creating and attaching the user account, and the instruction to
  buy the insurance before 5pm so it clears overnight. The overnight wait itself is
  kept, because it is why the submission happens the following day and that is the
  client's business; the cutoff is ours.
  **No existing row was corrected.** The older FAQ answer to *"How do I renew my
  helper's work permit?"* frames it as what MOM requires (updated contract, insurance,
  medical, application) while the new rows say what we need **from the employer** —
  checked in context and they complement rather than contradict, with the new checklist
  inside the top 4 for that question.
  `renewal` is a small-ticket service and is not in `COST_WITHHELD_SERVICES`, so it may
  quote costs freely — but there is **still no agency fee for work permit renewal
  anywhere in the KB**, so no row names one and `selfcheck_flows.py` asserts none does.
  Load the fee and it will quote it with no code change. `selfcheck_flows.py` is 81
  assertions.

- **2026-09-08** — **The transfer flow collected one field and handed over. Three
  defects from the agency's testing, all reproduced from the live ticket before being
  touched.**
  (A) **A gate deadlock emptied the whole flow.** `Gate.state()` ends
  `return "open" if _mentions(value, matches) else "closed"` — an unrecognised value
  **closes** the gate. `transfer_employer` puts two *opposing* gates on one field, so a
  value neither recognises closes **both**, and with it all six fields that qualify the
  request. The only ungated field left is `timeline`. Live: *"Hi I'm looking for a
  transfer helper"* was extracted as `transfer_direction='transfer'` — true, useless,
  matching neither gate — so the entire conversation was *"when are you hoping to have
  the transfer arranged?"* → *"Asap"* → complete → live agent, and **ticket CB-2026-0004
  reached the agent reading exactly**:
  `{'timeline': 'as soon as possible - within 2 weeks', 'transfer_direction': 'transfer'}`.
  The client's own words: *"Live agent won't be able to do any candidate matching just
  base on"* that. `_undecidable_gate_keys` now treats a value that opens **no** branch as
  not an answer: it is blanked and the disambiguating question is put again, bounded by
  `max_asks` so it cannot loop. Deliberately generic — every gated service
  (`insurance`, `direct_hiring`, `new_hiring`) can hit this the moment the extractor
  returns a plausible-sounding value the gate does not know.
  (B) **An answer to our own question was answered with "what is your question about?"**
  Mid-intake the bot asked the household-size question, the client replied **"3-4"**, and
  got back *"Hi, I'm Claire, Ming Hwee's AI assistant. Could you share what your question
  is about?"* — a re-introduction and a request for the question, in reply to the answer
  we had just asked for. The client had to retype their request to restart the intake.
  Cause: the classifier misread a bare "3-4" as a money intent; its stickiness rule
  correctly put `service_type` back to `new_hiring` but **does not touch `intent`**, and
  the 2026-09-07 money branch in `route_after_rag` reads `intent` — so the correction
  never reached the routing, the turn went to `response_generator`, and its "nothing
  asked yet" path invited a fresh question. `guards.answering_our_question` (our last
  line ended in `?`, theirs does not) now blocks that diversion. It is the mirror of the
  rule `closure.needs_no_reply()` has held from the start. **Two theories were checked
  and disproved first** — a split conversation (one row, one thread) and the webhook
  payload overwriting `service_type` (it does not send it).
  (C) **`transfer_employer` never asked the client's name.** The only employer flow with
  no `full_name`, so rule 1c had nothing to use and the lead carried a phone number and
  nothing else. Added first, portable, and filled from the WhatsApp push name — so a
  client we already know is still never asked.
  **Order now matches what the agency asked for**: name, direction, then *what they
  need* — requirement, nationality, household, budget — with `timeline` last and
  optional. Their objection (*"A person looking for Transfer helpers are naturally
  urgent... this question is not required"*) was really that timing was the only thing
  asked; it was the only ungated field. It is kept, asked once, at the end.
  `selfcheck_flows.py` is 78 assertions, thirteen of them on this; `smoke_nodes.py` is 21
  states. **Still open, seen again on CB-2026-0002:** the client's name recorded as
  `claire` — the bot's own name written into the data. Rule 1b covers the reply text but
  not the extraction layer.

- **2026-09-08** — **Direct hire mirrors new hiring after sourcing, so the shared steps
  are filed once instead of twice.** The agency's own line: *"No candidate sourcing,
  matching or interviews. Everything else — MOM submission, bond, insurance, medical,
  embassy (overseas only), SIP, handover — mirrors New Hiring."*
  (A) **Those steps were invisible from inside a direct-hire conversation.** They were
  all filed under `new_hiring`, and the match function filters
  `service_type in (filter, 'general')`. Measured with the filter set to
  `direct_hiring`: *"what is an IPA"* **0.474**, *"do I need to attend a course"*
  **0.499**, *"what happens at the embassy after the IPA"* **0.551**, *"what happens
  when she arrives"* **0.702**. **Every one clears the 0.40 floor**, so `_answerable()`
  read True and the widening retry — which only fires BELOW the floor — never ran. The
  bot would have answered confidently from whichever `direct_hiring` row scored best:
  the top match for the arrival question was *"How long does a direct hire take?"*.
  A filter burying an answerable question is the 2026-09-03 defect again, except this
  time it does not even trigger the widening. Eight rows moved to **`general`**, the
  established catch-all (95 rows before this). After: **0.558–0.762**, and the
  sourcing/matching/interview rows verified as still NOT reachable from direct hire.
  Filed as `general` rather than duplicated under `direct_hiring` because duplication is
  how two copies drift apart (§9.8), and these are MOM steps that change for both
  services at once.
  (B) **The loader's "idempotent" claim held for exactly one run, and it inserted eight
  duplicates proving it.** The ROWS skip check keys on question + service_type; once a
  row moves to `general` it no longer matches the `new_hiring` its ROWS entry still
  declares, so the second run re-inserted all eight. Found by running the script twice
  rather than once. The duplicates were deleted (identical content, verified before
  deleting), and `_RELOCATED` — derived FROM `UPDATES`, so the two cannot disagree — now
  makes the skip check look where a row was moved to. Two consecutive runs are now a
  no-op. **A script that claims idempotency must be run twice, not once.**
  (C) **`UPDATES` generalised** from `{question, service_type, answer}` to
  `{where, set, reason}`, so it can change any field. It re-embeds whenever `answer`
  changes — a row updated without that is still retrieved on its old wording — and
  skips when already applied, in either the old or the new bucket.
  (D) **A duplicate Settling-In Programme row I added was removed.** One already existed
  under `new_hiring`, better written; it was moved to `general` instead.
  (E) **The seven-day SIP deadline was taken back out of both rows that stated it.** The
  agency's flow gives seven days; MOM's requirement for a first-time helper is tighter,
  and a missed registration is a penalty **on the employer** — so this was an unverified
  regulatory deadline stated as fact to the person who would pay for it being wrong.
  Replaced with "within the window MOM allows", which is true whatever the number turns
  out to be and costs the client nothing, since we register her either way. Put the
  figure back once Ming Hwee confirms it.
  `selfcheck_flows.py` is 65 assertions, five of them fixing the sharing boundary and
  the relocation map in place.

- **2026-09-08** — **Direct hire: the document checklist, the full process, and the
  route branch that decides the timeline.** The format work was already done that
  morning (`asks_for_process`, `PROCESS_INSTRUCTION`, the clamp and `allow_steps`), so
  this is content plus one guard.
  (A) **13 knowledge-base rows.** Four cover documents — what the employer provides,
  what we prepare for signature, what comes from the helper, and the extra a helper
  already in Singapore needs — and nine cover the process: the six steps, what happens
  after the client confirms, the two timelines, the two post-approval routes, the bond
  and insurance, the Settling-In Programme, and the handover. Rewritten from the
  client's side as before: the source routes a ticket to sales/admin, warns staff that
  a filing error costs two weeks, and names an internal owner per step, none of which is
  the client's business. Retrieval through the real path: **0.595 to 0.777, all 17
  probes above the floor**.
  (B) **`How long does a direct hire take?` was corrected, not duplicated.** That row
  said outright *"There is no fixed timeline for a direct hire"* — written on 2026-09-07
  because none had been given and inventing one would have been binned by
  `ungrounded_figures`. The agency has now supplied it, so leaving the old row in place
  would have put a flat contradiction in front of the model, which quotes either. The
  loader gained an **`UPDATES`** list for exactly this: keyed on question + service_type,
  it rewrites the answer, the content and **the embedding** (re-embedding matters — a row
  updated without it is still retrieved on its old wording), skips when already correct,
  and requires a stated `reason` per entry. It is for facts that have changed or arrived,
  never for rewording.
  (C) **The branch is where she is, and unlike the passport branch it changes the
  TIMELINE.** A helper already in Singapore on a valid permit skips the embassy and the
  flight (2 to 3 weeks); one overseas goes through both (4 to 6). Both routes are filed
  under `direct_hiring`, so the service filter does not separate them and whichever
  phrasing scores best wins. Quoting "2 to 3 weeks" to an employer whose helper is still
  in Manila is a delivery date they will plan around. `_LOCATION_DEPENDENT` +
  `_known_helper_location` mirror the passport `nationality_note`, with **timing words
  added to the pattern** — that is the whole reason it is a separate regex.
  `direct_hiring` already asks `helper_location`, so **no new question was added**.
  Verified by capturing the instruction actually built: present for a timing and a
  process question with the location unknown, absent once it is known, absent on an
  ordinary answer, and absent for another service.
  (D) **No insurance minimum was written into any row, deliberately** — see §9.14. The
  source states medical insurance at $15,000/yr, which is the pre-October-2023 figure,
  while Ming Hwee's own Service Agreement says $60,000. Picking a side in a legal
  minimum is not this repo's call, so the rows say "MOM's minimum coverage" and defer
  the figure. The vetting script asserts no row states one.
  **Also carried over without a figure:** the MOM application fee. **Carried over with
  one:** the $5,000 security bond, already documented as quotable — phrased to keep it
  clear of `quotes_hiring_package_cost`, which fires on a package term within 90
  characters of a figure ("cash deposit" beside it would have swapped the whole reply
  for the deferral line).
  `selfcheck_flows.py` is 60 assertions; `smoke_nodes.py` is 19 states.
  **Worth confirming with Ming Hwee:** the seven-day Settling-In Programme window in
  their flow. MOM's own requirement for a first-time helper is tighter than that, and
  the rows repeat the agency's figure.

- **2026-09-08** — **The new-hiring document checklist and the full hiring process,
  and the format needed to deliver them.** The agency supplied both. Loading the content
  alone would not have worked: **three separate mechanisms silently prevented a stepped
  answer from ever reaching a client**, and each had to be found by running the code.
  (A) **18 knowledge-base rows** via `load_service_notes.py` (idempotent on question +
  service_type; the 22 existing rows were skipped, not rewritten). Five cover documents —
  what the employer provides, what we prepare for signature, what comes from the helper,
  the foreign-employer set, and the additional-helper proof-of-care set — and thirteen
  cover the process: the five stages, matching, interviewing, what happens after the
  client confirms, what the employer personally has to do, the IPA, the EOP, the embassy
  stage plus one row each for PH/ID/MM, pre-departure, and arrival. Retrieval measured
  through the real path (`_search_query` + `_service_filter`, not `search()` — calling
  `search()` directly is the mistake that produced three bogus 0.000 readings on
  2026-09-07): documents 0.598–0.796, process 0.434–0.796, all 21 probes above the 0.40
  floor, and the two controls unmoved (passport process 0.444, cost 0.460).
  **Rewritten, not copied.** The source is staff-facing: it names an internal owner for
  every phase, the internal system, the page count of the MOM form and a retention
  target. None of that may enter the KB, because whatever is in the records is what the
  model quotes — the recorded failure is a "what's the process" question retrieving the
  internal pipeline brief and the bot reciting our own workflow to the person it is being
  run on. A vetting script asserted all 40 rows before they were loaded: no internal
  vocabulary, nothing over `rag_max_chunk_chars`, nothing tripping
  `quotes_hiring_package_cost`, no ungrounded figure, and **no duration in any new_hiring
  row** — the source gives none, so any would be invented and `ungrounded_figures` would
  bin the whole reply. The MOM application fee is described **without its amount** on
  purpose; the $5,000 security bond is carried over, being already documented as
  quotable.
  (B) **Two sentences cannot answer "what is the process".** `response_generator` clamped
  to 2 and asked the model for "one or two sentences — answer the question and stop", and
  `max_tokens=120` truncated anything longer regardless. `asks_for_process` +
  `PROCESS_INSTRUCTION` now widen that turn to a numbered list, on both answering paths
  (`response_generator`, and `blocked_topic_responder` via `PROCESS_ADDENDUM`, which
  explicitly does not reopen the parked topic). **Both halves of the trigger are
  required** — the detector AND retrieved records — because a long reply improvised from
  nothing is the worst of the three outcomes; verified, a process question with no
  records still gets the holding line.
  (C) **`clamp_reply` counted a list marker as a sentence.** `re.split` on `[.!?]\s+`
  ends a sentence at the `1.`, so a six-step answer scored twelve sentences and half of
  it was deleted. It now masks the marker while counting, and **slices instead of
  re-joining on `" "`** — the old join flattened every newline out of a clamped reply,
  precisely on the replies that most needed line breaks. Prose clamps exactly as before.
  (D) **`looks_like_document` binned every stepped reply and handed it to a human** —
  `_MARKDOWN` matches `^\s*\d+\.\s+`, so the numbered list this change exists to
  produce was read as a document dump. `allow_steps=` now drops that one branch for the
  callers that asked for a list; headings, bold and bullets stay banned everywhere,
  including on the stepped path.
  (E) **`asks_for_process` rejected the most natural phrasing of its own question.**
  "the full process **for** hiring a helper" matched the verb-usage exclusion on `for`.
  A determiner settles noun-vs-verb and the following word does not, so `_PROCESS_AS_NOUN`
  is tested first. 15 process phrasings fire, 12 ordinary messages stay quiet.
  **(D) and (E) were both caught by `smoke_nodes.py`, not by review** — on the run that
  first executed `response_generator`. Which is the real lesson: **this file had covered
  exactly one node**, so both reply-writing paths had no execution cover at all, while
  this change introduced a `process_question` flag read in three places — the same shape
  as the 2026-09-04 `UnboundLocalError` that silenced the bot. `smoke_nodes.py` is now 17
  states across three nodes; `selfcheck_flows.py` is 54 assertions.
  **Known and deliberately not changed:** "what is the process" under `new_hiring` still
  ranks the older 2026-09-07 requirements row top (0.473) ahead of the five-stages row
  (0.433). Both are inside the top 5 the model receives, and the stepped instruction
  orders it to lay out stages in sequence, so the fuller row is what gets used. Rewriting
  a row the agency signed off a day earlier was not in scope.

- **2026-09-07** — **Six defects from the agency's own testing round, five of them
  prompts or routing instructing the bad behaviour outright.** (A) **"(MDW)" after every
  mention.** `style.py` said *"use the format: Name (MDW). This is standard Ming Hwee
  practice"* with no scope, so a direct-hire intake said "Ruru (MDW)" six times — it reads
  like a case file being processed, not a person. First mention only now. (B) **A cost
  question started a second intake inside somebody else's flow.** `fee_enquiry` and
  `salary_enquiry` are real services with their own two fields (`nationality`,
  `care_type`), and `route_after_rag` sent every money question to the collector. Live:
  mid passport renewal, *"Ok and what is the cost"* came back *"I'll confirm the exact cost
  and come back to you. What kind of care would this be for?"*; the client asked *"Care??"*,
  the field was still empty so it asked **again**, and he wrote *"But I come here for
  passport renewal not for care"*. The same defect, after a finished hiring intake,
  produced *"For an Indonesian helper, the approximate salary is $550 to $600 ... Which
  nationality are you looking at?"* — `salary_enquiry`'s own `nationality`, asked in the
  same sentence as the answer that used it, because the hiring flow had stored it as
  `preferred_nationality`. A money question now routes to `response_generator` whenever any
  other service is in hand; a money question that IS the whole conversation still collects.
  (C) **The intent's name is not the question's subject.** The 2026-09-07 `other` fallback
  fixed one label and left three: `process_question`, `document_question` and
  `general_question` describe the SHAPE of a question, so `_search_query` tagged "what is
  the process" with "(process question)" — itself. Measured live at **0.394**, under the
  0.40 floor, so `_answerable()` read False and `blocked_topic_responder` answered *"a live
  agent is handling the direct hire process"* to a question the records answer at **0.680**.
  The identical words landed on `other` in a passport renewal the same afternoon and were
  answered in full — same question, opposite outcome, decided by a label. After: 0.680
  (direct hire), 0.507 and 0.579 (documents), 0.442 (new hiring). `greeting`/`smalltalk`
  still search bare, and the money intents stay out — money IS a subject.
  (D) **A care type was invented and filed as fact.** `requirement` was never asked in a
  25-field hiring intake (the collector opened on question six, 17 fields outstanding) yet
  the ticket read **"Care type: household chores"**, from an opening message that said only
  *"I want to hire a helper"*. `_states_a_care_type` existed for exactly this but was
  applied to the extracted VALUE — "household chores" has real content, so it passed. It is
  now applied to the CLIENT'S MESSAGE too, when the field was never asked: the bare enquiry
  fills nothing, while *"I need someone for my mum who is bedridden"* still does. Matching a
  helper against a requirement nobody gave is worse than having no requirement.
  (E) **A question mid-collection stranded the question already on the table.** Asked *"what
  is the best number to reach Ruru on?"*, the client replied *"What is MDW"* — classified
  `general_question` with **service=None**, so routing found no fields, `response_generator`
  answered the definition and ended. Correct answer, pending question gone, and the client
  volunteered the number unprompted. A live, unparked collection now survives any turn that
  resolves to no service at all, so the collector answers AND asks. (F) **The languages
  question still showed three of seven options** — rewritten on 2026-09-04 precisely to stop
  that, and still trimmed, because `_field_guidance` told it to: *"dropping two or three in
  as examples is how a person asks it. Never read the whole set out."* Two prompts pulling
  opposite ways and the general one won. Where the field's own written question already
  names 3+ of its options, they are now all named — a Tamil-speaking household shown three
  Chinese and Malay options can only conclude we do not place Tamil speakers.
  `selfcheck_flows.py` is 36 assertions. **Not a bug, recorded so it is not re-raised:**
  two tickets appeared to vanish mid-session (three tickets issued the number CB-2026-0003).
  `reset_conversation.py` deletes `cb_tickets`/`cb_handovers` for the conversation and was
  run between scenarios; ticket numbering is max+1, so a freed number is reissued. Nothing
  is lost in a real conversation, where tickets are never deleted.

- **2026-09-07** — **The FDW passport renewal process flow: documents, the embassy
  contract branch, and a guard against answering for the wrong nationality.** (A) **The
  document list existed nowhere.** This had been the open gap since 2026-09-04 and was
  measured at **0.000** the same morning the process rows went in — *"what documents are
  needed"*, asked under `service=passport_renewal` with `nationality=PH`, matched nothing
  in the entire knowledge base, so the single most practical question about a renewal got
  the holding line. Eight rows now carry it. After: 0.000 → **0.557**.
  (B) **The branch is the embassy contract, and it is decided by nationality, not by
  asking.** Philippines and Indonesia hold one; **Myanmar does not**, so three further
  forms — Undertaking of Employer, Standard Employment Contract, Information Sheet of
  Employer — are signed before anything is submitted. The visit differs too: a Filipino
  helper reports to the embassy **herself** and meets the runner there, while an
  Indonesian or Myanmar helper is collected from the employer's home and brought back.
  `passport_renewal` already collects `nationality`, so **no new question was added** —
  asking an employer whether their helper holds an embassy contract would be exactly the
  interrogation the agency objected to on 2026-09-04.
  (C) **The real risk was answering confidently for the wrong route**, and it is not
  hypothetical. The nationality filter is *dropped* when the nationality is unknown
  (deliberate — for most services a nationality-labelled row is still useful), so all
  three routes compete at once. Measured with nationality unknown: a bare *"what is the
  process"* returned the **Myanmar** row top at 0.472, and *"does someone go with her to
  the embassy"* returned the **Filipino** one at 0.609. Answer either to an employer of
  the other nationality and we have told them to prepare the wrong forms.
  `nationality_note` fires on a route-dependent question while `nationality` is unknown
  and tells the model to give only what is true for all three, say the documents depend
  on her nationality, and ask. Verified by capturing the instruction actually built: it is
  present for two process phrasings, absent once the nationality is known, absent on an
  ordinary answer, and absent for another service. The trigger is 10 phrasings firing and
  10 ordinary answers staying quiet. **`ungrounded_figures` is the second lock**: the
  source flow states outright that it gives the process and NOT a duration and warns
  against inventing one, so none of the eight rows contains a number or a duration word —
  asserted mechanically before they were loaded. The timings the bot may quote remain the
  separate 2026-09-03 rows from the agency's own timing table.
  `selfcheck_flows.py` is 27 assertions; `smoke_nodes.py` is 10 states, three of them new
  and covering this branch and the direct-hire flow.

- **2026-09-07** — **The agency's service process + timeline table, added end to end.**
  Purely additive: nothing was removed or reworded except where a question could not
  record the answer the table asks for. (A) **`direct_hiring` was an empty field list.**
  Not "no questions" — the intent routed to the collector, the collector found nothing to
  ask, `info_complete` fired on turn one, and the ticket that reached an agent said
  *"wants us to process a helper they have already chosen"* and nothing else. The agent
  restarted the conversation every time. It now collects the agency's own six — the
  helper's full name and number, her nationality, where she is (Singapore / home country /
  working abroad), her employment status, and when she can start — plus `full_name` and
  the update channel so the lead is contactable, and `notice_clearance` **gated on
  `_STILL_EMPLOYED`**: a helper already home has no notice to serve, and asking reads as
  though we did not listen. Keys are `helper_`-prefixed so none collide with the candidate
  flow's own `nationality`/`availability`, which mean the opposite person. (B) **`new_hiring`
  gained `home_size`** — "house type, bedrooms and bathrooms" in the table, and `home_type`
  only ever captured the first: a 5-bedroom landed house and a 2-bedroom condo are the same
  `home_type` answer and completely different jobs. Optional, asked once, portable. 24 → 25.
  (C) **`hire_source` widened from two options to four.** The table asks for the preferred
  *experience* type — first-timer / ex-Singapore / ex-abroad / transfer — and *"transfer, or
  a new hire from overseas?"* could not record it, because "new hire from overseas" collapses
  a helper who has never left home with one who has worked two contracts in Hong Kong.
  Different people, different salaries. Same key, so nothing downstream moved.
  (D) **Nine knowledge-base rows** via `scripts/load_service_notes.py` (idempotent on
  question + service_type; the five 2026-09-03 rows were skipped, not rewritten). The
  process half was simply absent: passport renewal held timings with no steps, and new
  hiring and direct hiring held nothing at all, which is the gap that produced a holding
  line in testing three times. Written from the client's side of the desk — the recorded
  failure here is a "what's the process" question retrieving the internal pipeline brief
  and the bot replying *"The process involves three main stages: first, we capture your
  requirements and match you with suitable candidates"*, our own workflow described to the
  person it is being run on. (E) **`_search_query` now falls back to `service_type` when
  the intent is `other`.** This was the real blocker and it is measured: three questions
  into a passport renewal, *"what is the process"* scored **0.000 filtered AND 0.000
  unfiltered** — no match at all, so even the widening retry had nothing to widen to. The
  subject was never missing, it just was not in the intent; `_service_filter` two functions
  down had trusted `service_type` for this exact reason all along. After: new hiring 0.473,
  passport renewal (MM) 0.472 returning the Myanmar steps, direct hire 0.661, transfer
  0.479. `greeting`/`smalltalk` are deliberately **not** included — they are not questions,
  and biasing them would go looking for an answer nobody asked for; an `other` with no
  service in flight still searches bare (verified 0.000, holding line). `selfcheck_flows.py`
  is 23 assertions now. **Still missing from the KB and not fixable in code:** the passport
  renewal **document list** ("what documents are needed" still scores 0.000) and the
  **agency fee** for passport renewal and work permit renewal.

- **2026-09-04** — **Two tone fixes, both prompts I had written badly.** (A) **The
  opening no longer promises a consultant.** `COLLECTOR_INTRO_NOTE` made Claire say *"and
  I'll bring in one of our consultants whenever needed"* on the first message; the client
  called it weird, and they are right — nobody has asked for a human and nothing has gone
  wrong, so offering one unprompted is hedging before the conversation starts. Rule 1
  already carries that line for when a client asks what she is, and a real handover is
  announced when it happens. The introduction is now the AI disclosure alone. (Thomas's
  original spec asked for both halves in the greeting; this drops one of them, so say if
  it should go back.) (B) **A question no longer lands with nothing said to the person who
  just answered.** *"Her name is Shushi"* → *"Which country is Shushi's passport from?"* →
  *"When does her passport expire?"* is three questions in a row and reads as a form
  advancing a field. `COLLECTOR_INSTRUCTION` was the cause: its no-echo rule ended with
  *"Most of the time just ask. If a short reaction is genuinely warranted..."*, which the
  model read as "do not acknowledge" — and it overrode `style.py`, which has said all
  along to vary "Noted"/"Got it"/"Sure"/"Okay". Rewritten to require a short varied
  acknowledgement and to name the actual ban: **repeating their answer** ("Noted, her name
  is Shushi. Which country...") is out; **reacting to it** ("Got it — which country is her
  passport from?") is what we want. `strip_repeated_opener` already enforces the variety,
  so the guard and the prompt now pull the same way instead of opposite ways.

- **2026-09-04** — **An empty extraction was being retried as a parse failure, and the
  opening message said three things where two would do.** (A) `complete_json` tested
  `if parsed:` — and `{}` is falsy. The extractor returns `{}` whenever the client's
  message fills no field, which is most of a conversation, so a **correct** result was
  logged as `JSON-mode response was unparseable` and the entire call re-run. Live: the
  warning fired on 5 of the first 6 turns of one passport renewal, doubling the LLM cost
  of each of those turns for an identical empty answer. Not a Luna problem and not a JSON
  problem. `try_parse_json()` now returns `None` for a genuine failure and `{}` for "it
  said nothing", and `complete_json` only retries on `None`. (B) The first message was
  *"Hi Vaidik, I'm Claire, Ming Hwee's AI assistant, and I'll bring in one of our
  consultants whenever needed. Passport renewal timing depends on your helper's
  nationality and embassy. May I know your helper's name?"* — the introduction, a
  briefing, and the question. The middle sentence said nothing, because on turn one we do
  not know the nationality it depends on, and the next thing we did was ask for it. The
  small-ticket briefing now waits one turn (`brief_on_turn`, exactly one turn per
  conversation either way), and the note tells it to **say nothing rather than something
  amounting to "it depends"** — if the records make the answer conditional on something
  we have not been told, there is no answer to give yet.

- **2026-09-04** — **HOTFIX: the bot stopped replying entirely.** `intro_note = ... if
  first_contact else ""` was placed eighty lines ABOVE `first_contact = ...`, so
  `info_collector` raised `UnboundLocalError` on every turn from the 14:02 deploy onward.
  The graph caught it as `bot_confused` and handed each message to a human, which is why
  the symptom was silence rather than an error — a client sent the same message twice and
  got nothing. `first_contact` is now `_is_first_contact(state)`, one function used by
  both sites, so the two can neither drift nor be ordered wrongly. **The lesson is the
  test, not the typo:** `selfcheck_flows.py` passed all 18 of its assertions in the
  running container while this was live, because it reads data structures and never
  executes a node. New `scripts/smoke_nodes.py` runs `info_collector` against seven states
  with the LLM and `_open_lead_early` stubbed — no network, no database — and fails all
  seven on this bug (verified by reintroducing it). Run it before every deploy.

- **2026-09-04** — **Three fixes from the agency's own testing.** (A) **"or swimming
  ability?"** went out to a client. It came from `additional_notes`' label, where
  *"must be able to swim"* had been written on 2026-09-03 as an illustration of the SHAPE
  of a volunteered requirement — and an example in a label is read as something to offer.
  Replaced with "phone use during work", which the office actually hears. **An example in
  a field label is a suggestion the client will be read; only put real ones there.**
  (B) **The bot picked the update channel for the client and then asked for the one detail
  that channel needs.** *"Do you have an email I can note down for updates?"* → *"please
  update through this phone number whatsapp"*. New `update_channel` field asks which they
  want, and `email` is gated behind choosing email — so a WhatsApp client is never asked
  for one. Agency's own suggested wording. (C) **Claire skipped her own introduction.**
  Live 19:39: a first message ("which nationality is the cheapest to hire") was answered
  with the salary range and the next question, no introduction at all. Rule 1 and
  `build_system_prompt`'s stage line both call for it, but on a collector turn they lose to
  `COLLECTOR_INSTRUCTION`'s "ask for that one detail and nothing else".
  `COLLECTOR_INTRO_NOTE` repeats it in the instruction that is actually winning, and the
  sentence budget goes to **4** for the one case that needs all three — introduction,
  answer, question. `response_generator` also clamped a first message to 2, which pushed
  the introduction off the end there; it gets 3 on first contact now. `new_hiring` is 24
  fields. `scripts/selfcheck_flows.py` is 18 assertions and **caught the field-count change
  itself** on the first run after this edit, which is what it is for.

- **2026-09-04** — **Stop interrogating people.** Three changes from the client's
  strongest piece of feedback. (A) **The case ID question is gone from every flow.**
  `passport_renewal` and `renewal` lost it earlier today; `home_leave` and `replacement`
  lose it now. Their objection is general — clients do not remember a reference from a
  case opened months or years ago — and `contact.find_active_case()` already finds it from
  the phone number, which is what they asked for. `_case_id()` is kept but uncalled: the
  objection is to *asking*, not to the concept, and a volunteered one is still recorded.
  `scripts/selfcheck_flows.py` asserts no flow ever gains one back. (B) **Rule 1c: use
  their name.** 1b was entirely negative — never call them Claire, use no name if you do
  not know theirs — with nothing saying to use the name when we DO have it, which we
  usually do (`employers.display_name`, the lead, or the WhatsApp push name). Once, at the
  top of the conversation, not sprinkled through every reply. (C) **`_COLLECTION_PURPOSE`
  — every qualification now says why before it starts.** Their words: *"question, answer,
  question, answer... feels like an interrogation and will increase the drop-off rate"*,
  and `new_hiring` is 23 fields deep. The note fires once, on the opening turn, gated on
  the same "nothing asked yet" test as the small-ticket briefing (the two sets are
  disjoint, so a flow gets one or the other). **The purpose is supplied, never the
  wording** — a fixed opening sentence is exactly the formula the no-repeat rules exist to
  prevent, so the model is told the reason and left to say it in its own voice, once,
  never again in that conversation. All six qualification flows are covered including
  `transfer` (the helper's own, six questions, and she has less patience than an employer);
  the self-check fails if any flow over four fields is left without one.

- **2026-09-04** — **Transfer: an employer looking FOR a helper stops being asked her
  name, and a helper asking for herself stops being run as an employer.** The client's
  definition: a transfer helper is one already in Singapore, available because the
  previous employer or recruitment arrangement ended — and **either side can start it**.
  (A) `transfer_employer` asked `helper_name` and `reason` unconditionally, so *"I'm
  looking for a transfer helper"* was answered *"May I know the helper's name?"* — of
  someone who has not met her. (Their analogy: you would not ask the developer's name of
  somebody looking to hire a developer.) Everything after the direction question is now
  gated: **`_RELEASING_HELPER`** opens the helper's name and the reason,
  **`_TAKING_ON_TRANSFER`** opens a short requirement set instead — what they need help
  with, preferred nationality, household, budget. All four keys are in
  `_PORTABLE_ACROSS_SERVICES`, so an employer who answered them in a hiring flow is not
  asked twice, and a first-time employer gets requirement questions rather than questions
  about a helper they do not have. The gate is *undecided* until the direction is
  answered, which means the name can never be asked before we know which of the two they
  mean. (B) **`_HELPER_SPEAKING`** overrides `_CONTACT_FALLBACK_BY_INTENT["transfer"] =
  "employer"` when the message is written in the first person about herself — "transfer
  me", "my employer", "find me a new employer". *"I want to transfer my helper"* is
  excluded by a lookahead, so the employer half is untouched. Verified against 6 helper
  and 6 employer phrasings. The KB already defines the term (retrieval 0.64-0.77 on
  "what is a transfer helper"), so no content was needed.

- **2026-09-04** — **The employer flow now asks what the candidate form profiles.** The
  client's instruction was to stop asking arbitrary questions and take the requirement set
  from the existing forms. The form is `candidates.biodata`: every helper answers 19
  `commitments` and 22 `skills`, and the `candidates` columns add age, experience_years,
  english_level and religion. Mapping the employer flow against it found **nine matching
  attributes with no employer-side question at all** — `share_room`, `window_clean`,
  `wash_car`, `gardening`, `go_marketing`, `hand_wash`, `handle_pork`/`handle_beef`,
  `age`, `experience_years`. Closed in **three questions and one rewording**, using the
  form's own wording so the extractor maps cleanly: **`helper_room`** (own room vs
  sharing — a hard filter, plenty of helpers will not share, and it was simply absent);
  **`helper_profile`** (age and experience in one question, since they are one thought);
  **`special_duties`** (the five extra-duty commitments in one question rather than five);
  and **`cooking`** widened to ask whether she would need to handle pork or beef. 20 → 23
  fields, two of the three optional. Still unresolved and NOT a code problem: D also
  requires that "a salesperson should engage with the customer first", and §9.1 means
  every ticket is still created **unassigned**.

- **2026-09-04** — **Insurance becomes a service; a new hire's cost stops being quoted.**
  (A) **`insurance` did not exist** — no field list, no intent, nothing — yet the client
  names it a small-ticket service beside permit and passport renewal. It now has its own
  service key (three questions, two optional), sits in `_SMALL_TICKET_SERVICES` and
  `EMPLOYER_LEAD_SERVICES`, and is filed under `renewal` by `TICKET_SERVICE_FALLBACK`
  since `cb_tkt_service_check` does not allow the value. Its own key, not a remap onto
  `renewal`, for the TRANSFER_EMPLOYER reason: the blocked-topic key IS the service key.
  In both alias tables `insuran` is matched **before** `renew`, so "renew my helper's
  insurance" is insurance. The knowledge base already answers it — *"A combined 14-month
  policy costs S$280-350; a 26-month policy costs S$400-520"*, retrieval 0.63-0.73 — so
  the cost requirement is met with no new content.
  (B) **The hiring cost is now withheld.** `ungrounded_figures` was passing the total
  happily, because it is genuinely in the records: *"approximately S$14,000-17,500"* and
  Form A's **$1,568** service fee. Grounded is not the same as wanted — the client's rule
  is that a new hire's price never reaches anyone before a salesperson has spoken to them.
  `quotes_hiring_package_cost` catches a total/package/placement-or-service-fee framing
  next to a figure and swaps in `COST_DEFERRAL_REPLY`, wired into both write paths.
  **Salary ($600-800), the levy ($300) and the $5,000 security bond are deliberately NOT
  caught** — they are not what a client means by "the cost", and withholding them would
  make the bot evasive about facts they are entitled to. Scoped to `new_hiring`,
  `direct_hiring` and `fee_enquiry`; small-ticket services quote freely.
  **KB contradictions found and NOT fixed** (we do not know which is right): one row says
  medical insurance minimum **S$15,000**/year and another says **S$60,000**/year (MOM's
  actual figure is $15,000, so the second looks wrong); and Form A prices insurance at
  **$590** while the FAQ says **$280-350 / $400-520**. The bot may quote either.

- **2026-09-04** — **Work permit renewal: no case ID, and it explains itself.** Thomas
  groups WPR with passport renewal and insurance as a *small-ticket* service — one we do
  end to end rather than qualify and hand off. (A) **`renewal` lost `_case_id()`**, same
  reasoning as passport_renewal, and `helper_name` now fills from `placed_helper`, so a
  recognised client answers **one** question (permit expiry) instead of three.
  (B) **`_SMALL_TICKET_SERVICES`** makes the opening collector turn lead with what the
  job involves before asking anything, and widens that turn's sentence budget to 3. The
  records already carry it: retrieval on "I want to renew my helper's work permit" scores
  **0.82** and returns *"you need an updated employment contract, current insurance
  coverage, a recent medical examination, and a renewal application submitted through
  MOM's e-Service portal. Ming Hwee handles the entire process. Total time on your end:
  less than 1 hour over 4 weeks."* — process, documents and duration in one row. The note
  is strictly grounded ("ONLY what the records above actually state... if the records say
  nothing, just ask") because there is **no agency fee for either service in the KB**
  (checked 2026-09-04): instructing it to quote a cost would be instructing it to invent
  one, and `ungrounded_figures` would bin the reply. Load the fee and it quotes it with no
  code change. Also confirmed while checking: 84 of 275 KB rows carry their text in
  `question`/`answer` with `content` NULL, and `rag._format_match` handles that correctly
  — not a bug, recorded so the next audit does not re-raise it.

- **2026-09-04** — **The bot says what it recognises.** Filling a field from the client's
  own file and saying nothing is indistinguishable, from their side, from never having
  asked: they see a bot that opened on question three. `recognised_note` now makes the
  collector open by naming the helper and the passport expiry we hold, on the one turn
  the records fill them — the same say-once mechanism `returning_note` uses (`known`
  carries only what was filled *this* turn). It **suppresses** `returning_note`, which
  instructs the opposite ("no details of who, when or how many, we are not showing them
  their file"); the specific note wins. The model is explicitly told to state the date and
  **not** to call it urgent or expiring soon — Liza Fernandez's passport runs to 2033, and
  the spec's own example phrasing ("expiring next May") is exactly the invention to avoid.

- **2026-09-04** — **Ask the database, not the client.** Six changes from one written
  spec. (A) **`passport_renewal` no longer asks for a case ID** — `_case_id()` removed
  from that flow entirely. Live, it was the *first* question a client got and the honest
  answer was "I don't have any case ID"; the number identifies them, a reference does
  not. (B) **The urgency question is gone** ("How soon does she need the new passport?").
  An expiring passport IS the urgency, the answer is always "as soon as possible", and
  the expiry date we already collect says it more precisely. (C) **"Have you hired with
  us before?" is never asked**, of anyone. `_known_fields` now fills `first_time_hire`
  from the `placements` count in **both** directions — a positive count reads "hired
  through us before - N placements on record", zero reads "first time with us - no
  placement on record". This reverses yesterday's "only a POSITIVE count is evidence" on
  the client's explicit instruction: not being in the database *is* the answer. The
  accepted cost is that a client who hired with us under a different number is filed as a
  first-timer; the wording keeps that legible to the agent, since "no placement on
  record" is a statement about our records rather than about the client. `returning_note`
  had to be re-keyed onto the count, since the field is now always present.
  (D) **`get_placed_helper()`** fills the helper's name and nationality from
  `placements` → `candidates`, so an existing client is not asked for someone already on
  their own file. Measured: an employer with one linked placement now skips two of five
  passport-renewal questions. Deliberately conservative — it returns nothing unless there
  is exactly ONE live placement AND it names a candidate, because `candidate_id` is null
  on 4 of 6 rows and one employer has 4 placements with a single candidate among them.
  (E) **The languages question stopped hiding four of its options.** The field already
  offered seven, but the question was a bare "What languages are spoken at home?" and the
  model picked three to show ("such as English, Mandarin or Tamil?"). The question now
  names the list and invites more than one, and `other` was added to the options.
  (F) **The passport expiry IS read from the database** — from
  `candidates.biodata.passportExpiry`, a jsonb blob, not a column. An earlier pass on
  this same commit audited the schema by COLUMN NAME, found no passport column anywhere,
  and reported the requirement as impossible; the client corrected it. All 6 candidate
  rows carry the expiry. Only the expiry is read — `passportNo` sits in the same blob and
  is deliberately left there, because anything returned lands in `collected_info` and so
  in the prompt, and Rule 4a keeps the Singpass block off WhatsApp. The stored ISO date
  is reformatted to "27 September 2033" since the model reads it back to the client and
  09/27 vs 27/09 is a real ambiguity here. Measured: an existing client with a linked
  placement now answers **2** passport-renewal questions instead of 7 — name, country and
  expiry come off their file, and the case ID and urgency questions are gone entirely.

- **2026-09-03** — **Replacement collects five more things; a parked service no longer
  starves retrieval; a volunteered requirement is acknowledged.** (A) **`replacement`
  went from 4 fields to 8**, at the client's request: how long the current helper has
  been with them, whether we placed her, what happens to her (home vs transferred out —
  the difference between a repatriation and a transfer, and it decides who picks the case
  up), a two-sided timeline, and what they want in the replacement. `helper_from_us` is
  deliberately a question and not a `prior_hires` read: that count says whether we have
  placed *anyone* with them, not whether we placed *this* helper, and
  `placements.candidate_id` is null on most rows so there is nothing to match her
  against. (B) **A service filter buried an answerable question.** Live: with a
  `passport_renewal` ticket parked, *"How much time it takes in renewal"* was filtered to
  the four `passport_renewal` rows, scored **0.385** and fell under the 0.40 soft floor,
  so the client got the holding line — while the rows that answer it (work permit
  renewal, filed under `renewal`) score **0.464** and were excluded by the filter, not by
  the question. The next message happened to contain the word "passport", scored 0.506
  and was answered, so from the client's side we ignored a question and then answered it
  a message late. `rag_retriever` now retries with **no service filter** whenever the
  filtered search comes back under the floor, keeping the better of the two. Handled here
  rather than as another `_service_filter` keyword because the trigger is not the wording
  of the question — it is the filtered search coming back empty-handed. **Nationality is
  deliberately kept** on the retry: the KB holds per-nationality passport timings and a
  confident answer about the wrong country is worse than a holding line. Measured after:
  0.385 → 0.443 (answers), and *"how much do you charge"* still correctly falls to the
  holding line, so the widening does not turn everything into a confident answer.
  (C) **A stated requirement was silently dropped.** *"She shouldn't do smoke and drinks
  not allowed in my home please"* got the next question with no reaction; the client
  asked *"Did you read this?"* and the model replied *"Yes, I read it"* while paraphrasing
  a **different** message, then admitted the skip only when pushed a second time. Three
  parts: `additional_notes`' label was widened from "anything else we should know" — which
  is not something an extractor reads a house rule into — to name requirements, house
  rules and preferences outright; `COLLECTOR_INSTRUCTION`'s "never repeat their sentence
  back" rule was **carved out**, since it was written about echoing the answer to the
  question just asked and was being applied to volunteered requirements too (another
  prompt instructing the bad behaviour); and `_VOLUNTEERED_REQUIREMENT` adds the
  acknowledgement note mechanically so it does not depend on the model noticing. The
  pattern is narrow on purpose — `can't` and `don't` are excluded because they are far
  more often about the client ("I can't say yet", "I don't have a case ID"). Verified: all
  6 requirement shapes fire, all 19 ordinary answers from that transcript stay quiet.

- **2026-09-03** — **The hiring flow asks the database before it asks the client, and an
  answer to our own question can no longer be swallowed by a parked topic.** Both from
  one live thread. (A) Mid-transfer, "Meanwhile I want to hire new helper" was answered
  **"Is this your first time hiring a domestic helper?"** — asked of a man who was in the
  middle of telling us about the helper he currently employs, and asked about hiring in
  general when what the agency needs to know is whether they are *our* client. Two
  changes: the question is now scoped to us (*"Have you hired a helper through our agency
  before, or will this be your first time hiring with us?"*), and it is only asked when
  the database cannot answer it. `contact.count_prior_hires()` counts an employer's
  non-archived `placements` rows — the only table that records an actual placement, as
  opposed to `employers` (the portal has their details) or `leads` (they once enquired) —
  and the webhook puts the count on every turn as `prior_hires`. A positive count fills
  `first_time_hire` in `_known_fields`, so the question is never put and the collector is
  told once to welcome them back before asking its next question. **Only a positive count
  is evidence:** zero covers "hired elsewhere", "no placement on file yet" and "we have
  never seen this number", so those still get the question — which is exactly why the
  wording had to change too. (B) On the next message the client answered **"First time"**
  and got **"Noted, a live agent is handling the transfer"** — the collection opened one
  message earlier was abandoned mid-question. Two words carry no topic, so the model read
  them against a thread that was mostly about the transfer, labelled them `transfer`,
  which was parked, and `blocked_topic_responder` took the turn. New rule in
  `intent_classifier`, the mirror image of the 2026-09-03 named-service correction: when a
  live, **unparked** collection exists and the turn lands on a **parked** topic, keep the
  live collection — unless the client **names** that service (the older correction's job)
  or **chases** it (*"any update on my transfer?"*), which is what parking a topic is for.
  Verified against six shapes. `_CHASING_STATUS` moved from `blocked_topic_responder` to
  `intent_classifier` rather than being duplicated — that module already imports
  `_named_service` from this one, and the reverse direction would be a cycle.
  `transfer_employer` deliberately did **not** gain a history question: it is documented
  as short on purpose, and the agent can read the placement history off the portal.

- **2026-09-03** — **Prompt audit: six contradictions removed.** Confirmed the live model
  is `openai/gpt-5.6-luna`, so the recent misclassifications were Luna's — but the audit
  found the prompts were instructing much of the bad behaviour outright, which no model
  change would fix. (1) **IDENTITY claimed to be human.** *"You are a real person on the
  team"* sat one sentence before *"you are Ming Hwee's AI assistant. You do not pretend
  to be human."* A leftover from the pre-Claire persona, and a standing instruction to
  lie about being an AI. Removed. (2) **Two contradictory sentence caps.** Rule 6 and
  `style.py` both said *"never three"*, while rule 2 requires a handover line **plus**
  the "anything else?" offer, first contact needs greeting + question, and
  `ANSWER_THEN_ASK` says "no more than three" — the guard was widened to 3 for exactly
  these on 2026-09-02 but the prompt still forbade it. Rule 6 now names the three cases
  where a third sentence is *expected*, and caps at four. (3) **`style.py` banned the
  offer rule 2 requires** — *"Never offer further help as a closing line"* vs rule 2's
  mandatory *"In the meantime, is there anything else I can help you with?"*. Now carved
  out. (4) **`style.py` banned the "I'll confirm the exact amount" that rule 5 requires**
  for money. Now exempted for fees/salaries/levies. (5) **`style.py` still said
  "hand over silently"** — the reverse of the announced-handover policy since 2026-09-01,
  and it also skipped rule 2b. Rewritten. (6) **`style.py` said agents "ask 2-3 things"**
  against rule 8's one-question-per-message; reconciled (one question may cover related
  details). Also: the unknown-contact block said only *"default to employer tone"*, which
  helped bury the job-seeker — it now says to read the message first. **Code:**
  `response_generator` never checked `near_duplicate`, so it sent *"I'll check with the
  team and come back to you shortly."* twice word for word to a job seeker (live), who
  replied *"what is something to check with your team"*. It now varies the wording and
  hands over — repeating ourselves means we are stuck.

- **2026-09-03** — **Transfer and job-seeker forced deterministically; the compound
  "transfer out + hire new → new_hiring" rule is REVERSED.** Two live failures, both
  from the client's own screenshots. (A) *"Hello"* → *"I need to transfer my maid to
  someone else because I need to find a new maid"* → **"Is this your first time hiring a
  domestic helper?"**. That was not a model slip: the classifier prompt explicitly
  instructed it, telling the model to classify a compound release-plus-hire as the
  collectible half, `new_hiring`. Per the client's written spec (transfer = an existing
  helper on a valid permit moving between employers; *"the word transfer near
  maid/helper/employer means TRANSFER — never New Hiring"*, and never ask a transfer
  client the first-time question), **transfer now wins whenever the word is used about a
  helper**, even in a compound message; the onward hire becomes an agent step. The
  new_hiring preference survives only for a compound with **no** mention of a transfer
  ("my helper is leaving, I want an Indonesian one"). (B) A job-seeker — *"I heard you
  provide some work to us so that we can earn money"*, *"I can go to someone's home and
  do some work"*, *"I said I need a job"* — was never read as `candidate_registration`
  and got the same holding line twice, prompting *"what is something to check with your
  team"*. Both are now keyword overrides beside `ASSAULT_PATTERNS`, because the prompt
  alone has now failed on each of them live. Neither fires while a different service is
  mid-collection, and the job-seeker net is skipped for a known employer so *"someone to
  work at **my** home"* stays `new_hiring` — verified against six employer phrasings.
  Both are English-only, so they inherit §9.2.

- **2026-09-03** — **Model switched to `openai/gpt-5.6-luna`** (from `moonshotai/kimi-k3`).
  Non-pro Luna deliberately — the `luna-pro` slug bakes in `reasoning.mode=pro` (heavy
  thinking billed as output, 7–55s latency), wrong for quick WhatsApp replies. On the
  benchmarks Luna is well above Kimi on intelligence/coding/agentic, has a 1M context, and
  a lower sticker price ($0.20/$1.20 vs $0.52/$2.45 per 1M) — though a reasoning model's
  real cost depends on how much it thinks. `llm.py` needed no change (model-agnostic,
  sends `reasoning` via `extra_body`, no `budget_tokens`). `.env.example` and
  `config.py` default updated; the **live server `.env` must be edited too** (it overrides
  the code default) — set `OPENROUTER_MODEL=openai/gpt-5.6-luna` and `docker compose up -d`
  (not `restart`). Rollback = set it back to `moonshotai/kimi-k3`. NOT YET VALIDATED: the
  guards (`leaks_internal_reasoning`, `ungrounded_figures`, the language rules) were all
  tuned against Kimi's failure modes; Luna fails differently and needs a full scenario
  pass. The Kimi-specific notes are kept as a switch-back hint.

- **2026-09-03** — **"Of course — which service can I help you with?" asked for a
  service the client had just named.** After a hiring + salary handover, "I am looking
  for transfer helper" read to the model as `other`; the stickiness rule (intent
  classifier, "an in-flight service survives an ambiguous follow-up") glued the parked
  service back on, so `_blocked_topic` matched and `blocked_topic_responder` sent
  `NEW_SERVICE_REPLY` — asking which service, for the one they had named. The client had
  to repeat "I want transfer service I have tell you that" before collection started.
  Root cause: the keyword map (`_INTENT_ALIASES`) only ever runs against the model's
  returned *intent string*, never the client's own words, so a plainly-named service was
  invisible to the deterministic layer. Fix: `_named_service()` matches the standalone,
  unambiguous service words (transfer, renew, replace, passport, home leave, direct
  hire) against the *message*, and the stickiness branch now overrides the parked service
  when the client both **names** such work and **asks for** it (`_WANTS_SERVICE`), gated
  on `blocked_topics` being non-empty. So the new request routes to its own collection
  instead of being parked. The two gates keep it from hijacking an ordinary
  mid-collection answer: "Filipino" and "her passport is expiring" (no want-verb) still
  stick; "I also want to renew my helper's permit" overrides. Verified against all seven
  shapes. The broad `new_hiring` net and the money words are deliberately excluded.

- **2026-09-03** — **Model leaked its own reasoning to a client on a salary-range
  question.** When retrieval came back empty, `rag.format_context` injected a block
  containing the literal string `(no relevant records found)` and the instruction
  *"You do not have information to answer this. Tell the client you will check..."*.
  Kimi copied it almost verbatim to the client: *"The client asked about salary range.
  Records say 'no relevant records found', so I can't give a figure ... never quote a
  figure that isn't there. Should I ask them the range, or handle this together?"* —
  the whole reply was internal monologue. It slipped every guard: fluent (not
  degenerate), unbracketed (`strip_meta_commentary` only cuts brackets), no figure, no
  named colleague. Two-part fix, both halves: (1) the empty-records block was reworded
  to carry no quotable status line and no copyable instruction; (2) new guard
  `leaks_internal_reasoning` discards any reply carrying process-narration markers
  ("no relevant records found", "you do not have information to answer", "the client
  asked/wants/said", "should I ... handle this", "never quote", "figure that isn't
  there") — every one is language that can only appear when the model is describing its
  own reasoning, so a match drops the whole reply for the holding line. Wired into both
  `response_generator._clean`'s discard path and `info_collector._write` (the collector
  answers mid-flow money questions, so it hits the same turn). Verified: all four leak
  shapes caught, the grounded `$1,568` fee answer and the honest "I'll check with our
  team" deflection both pass untouched. The separate question of whether fix E is
  actually surfacing salary *figures* for this turn is unresolved pending the RAG log
  line (`KB search returned N matches ... filters: service=...`) for that conversation.

- **2026-09-02** — Fifth live round. Five defects, each reproduced from the log or a
  screenshot before it was touched.
  (A) **The model never saw a field's own question.** `COLLECTOR_INSTRUCTION` is given
  `field.label` only, so `elderly_detail` — written as *"their age, how mobile they are,
  and any medical conditions"* — went out as *"May I know who the care is for?"*.
  "For my grandmother" filled it, the flow moved on, and the medical condition was never
  asked about at all; the client spent four messages saying so ("you are ignoring that").
  `_field_guidance` now carries the hand-written question as the ground the question must
  cover. **The label says which field; only the question says what it has to get.**
  (B) **A field could hold a value and still not be answered.** `_unfinished()` catches two
  shapes that both reached a client: an answer asserting something exists without saying
  what ("Yes grandmother has medical condition") and a mistyped address (`Vd@gmail.con`,
  which went onto the lead as written — email is the only channel the office has for
  sending profiles, so it fails silently and forever). The value is **kept**; the field
  goes back to the front of the queue for one more ask, bounded by `max_asks`.
  (C) **`clamp_reply(2)` was deleting required sentences**, and the log proves it both
  ways: *dropped "In the meantime, is there anything else I can help you with?"* after a
  handover (§8 requires that offer), and on first contact *"Good Evening! I'm Claire, Ming
  Hwee's AI assistant."* went out with no question, so the client had to repeat "I need
  helper". It was a coin flip on punctuation — a comma after "Good Evening" makes it one
  sentence and the question survives; an exclamation mark makes it two and the question is
  cut. Now 3 on first contact, on the handover close, and when answering a client's
  question.
  (D) **A question inside an answer lost both halves.** "In 2 weeks can you provide" has no
  question mark, so `_ASKS_SOMETHING` never fired and the question was ignored — while
  `_VALUE_IS_QUESTION`, far broader, *did* match and discarded the "in 2 weeks" answer too.
  The two patterns now agree on what reads as a question.
  (E) **Money retrieval widened to the turn before the question.** `ungrounded_figures`
  binned a whole reply — logged: *quoted unstated figure(s) ['700', '500', '600']* — because
  the turn that asks the budget question retrieved under `service=new_hiring` while the
  figures sit under `salary_enquiry`. `_service_filter` now also drops the filter when a
  money field is one of the next two, or when our own last line asked about money. Only the
  next two: `budget` is outstanding from turn 1, so testing the whole list would disable
  the service filter for the entire conversation.
  Also: `speaks_of_us_as_a_third_party` — Claire is Ming Hwee, so *"we sent it all over to
  the agency as instructed, they have passed them up to a live agent"* (live, after a
  client asked three times why a question had been skipped) is a different speaker, not a
  paraphrase. Nothing else caught it: fluent, not degenerate, no named colleague, no
  promised time, not in brackets.

- **2026-09-02** — Multi-topic round: four fixes for a thread that piled hiring + salary +
  transfer + passport into one conversation. (A) **Employer transfer given its own service
  `transfer_employer`**, fixing a regression from earlier the same day: remapping it onto
  `new_hiring` made its blocked-topic key identical to an open hiring ticket's, so a new
  transfer request was answered as a follow-up ("a live agent will connect with you
  shortly", forever) and never collected. Its field list is employer-answerable and opens
  by disambiguating take-on vs release. (B) **A service switch no longer wipes everything**
  — `_PORTABLE_ACROSS_SERVICES` carries client facts (name, nationality, household,
  budget, email) across, while helper/case/document fields still reset. This is why a
  salary question after a hiring flow re-asked "which nationality are you looking at?".
  (C) **A money question searches the whole KB** instead of being filtered to the in-flight
  service — measured: filtered retrieval surfaced **0** salary figures, unfiltered surfaced
  `$200/$300/$450/$950`, which is why the bot said "I don't have a specific range" twice
  before answering on the third ask. (D) **`passport_renewal` collects** helper location,
  permit expiry and urgency (Rule 4a still bars the passport number itself).

- **2026-09-02** — Second round of live-tester fixes. (1) **A client's question is
  never recorded as a field answer**: the extractor was filing "is there a salary budget
  in mind?" as the `budget` value, so the field looked answered and the salary question
  went unanswered until re-asked. `_VALUE_IS_QUESTION` in `info_collector` drops any
  interrogative extracted value, leaving the field open and letting ANSWER_THEN_ASK
  answer the question. (2) **`HISTORY_LIMIT` 20 → 40** (code default *and* both `.env`
  files — the `.env` value overrides the code default, so the live server `.env` must be
  edited too): a full `new_hiring` qualification runs 20+ turns and the earliest exchanges
  were scrolling out of the model's view mid-flow. Collected fields already persist in the
  checkpoint, so this only widens the free-text window. (3) **"workers"/"domestic worker"
  now read as `new_hiring`**, and a first-contact timeline-feasibility question ("can they
  start before October?") engages and collects instead of handing straight to an agent.
  (4) **Compound "release my helper + hire a new one" classifies as `new_hiring`** (the
  collectible need), with the release left as an agent step — it was being run as a bare
  `replacement` that collected nothing about the new hire.
- **2026-09-02** — Model reverted to `moonshotai/kimi-k3` (from `anthropic/claude-sonnet-5`).
  `.env` and `.env.example` updated; `llm.py` needed no change (model-agnostic, sends no
  `budget_tokens`). The Sonnet-specific parameter notes are kept as a switch-back hint.

- **2026-09-02** — Live multi-tester fixes. (1) **Transfer split by contact type**: an
  employer asking for a transfer helper was being run through the helper's own
  questionnaire (name, permit expiry, current employer's consent, which number to reach
  him on) — all four complaints from one tester. `resolve_service` now routes an
  employer's `transfer` into `new_hiring` with `hire_source` seeded to `transfer`;
  `transfer` removed from `_CONTACT_BY_INTENT` and made an employer *fallback*.
  (2) **Language flip fixed**: rule 12d — a short/ambiguous message ("hiring", "yes", a
  name) no longer switches the reply language; and **all non-Latin script purged from the
  system prompt** (it was the strongest foreign-language signal for a one-word English
  input). (3) **Rule 1b**: Claire never addresses the client by its own name; uses no name
  when the client's is unknown.
- **2026-09-01** — Claire persona: AI disclosure on first contact, handovers announced to
  the client ("a live agent will connect with you shortly" + offer further help).
  Inverted `_HANDOVER_TALK` from "no handover talk" to "no named colleague / no promised
  time"; rewrote 14 canned strings and 7 instruction templates. Assault replies
  deliberately omit the closing offer.
- **2026-09-01** — Reply in the client's language (rules 12/12a/12b/12c). Extraction
  values and lead summaries forced to English. Clock-block greeting made language-aware
  after it emitted "好的下午".
- **2026-09-01** — Email moved from question 2 to last in `new_hiring` and
  `candidate_new_hiring`; given `group="staying in touch"`.
- **2026-09-01** — Model switched to `anthropic/claude-sonnet-5` (from Kimi K2.6).
- **2026-09-01** — Survive a deleted lead row: ticket insert retries without
  `created_lead_id`; `update_from_collected` no longer logs success on a zero-row update;
  added `created_lead_kind` so `lead_kind` being reset per turn cannot misroute a
  candidate lead update to the `leads` table.
- **2026-09-01** — Use the WhatsApp push name for `full_name` when it is plainly a
  person's name, so the bot stops asking for a name it just used in its greeting.
