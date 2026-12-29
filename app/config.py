"""Application configuration, loaded from environment variables / .env."""

from __future__ import annotations

import os
from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    # APP_ENV_FILE points a run at a different env file - `.env.test` for the
    # restored test copy of the database. Unset, it is `.env` exactly as before.
    # It has to be a whole FILE rather than a few overriding variables: with
    # env_file fixed at `.env`, any key the test file forgot would be filled in
    # from production's, and the production file is the one holding the
    # production database URL.
    model_config = SettingsConfigDict(
        env_file=os.getenv("APP_ENV_FILE", ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # --- Supabase ---
    supabase_url: str = ""
    supabase_service_role_key: str = ""
    supabase_db_url: str = ""

    # --- Whapi ---
    whapi_api_token: str = ""
    whapi_base_url: str = "https://gate.whapi.cloud"
    whapi_webhook_secret: str = ""
    whapi_sender_phone: str = ""

    # --- OpenRouter (LLM) ---
    openrouter_api_key: str = ""
    openrouter_base_url: str = "https://openrouter.ai/api/v1"
    openrouter_model: str = "openai/gpt-5.6-luna"
    # Switched from moonshotai/kimi-k3 on 2026-09-03. Rollback: set this (or the
    # server .env) back to moonshotai/kimi-k3 and `docker compose up -d`.
    #
    # openai/gpt-5.6-luna is the non-pro Luna (NOT luna-pro): the pro variant
    # bakes reasoning.mode=pro into the slug, which is heavy thinking billed as
    # output tokens and 7-55s latency — the opposite of what a WhatsApp bot
    # wants. Both Luna variants and Kimi are reasoning models: left alone they
    # spend completion tokens thinking before writing anything, and those come
    # out of max_tokens. A WhatsApp turn makes two or three calls, so thinking
    # on is a minute of silence for the client.
    #
    #   off     - no thinking. ~3s, the same replies. The default.
    #   low     - a little thinking, similar speed.
    #   default - the model decides. Slow and expensive; only worth it if a
    #             flow is getting the reasoning visibly wrong without it.
    llm_reasoning: str = "off"

    # Reasoning tokens are charged against max_tokens, so when thinking is on
    # every call needs room for it or the reply is cut off mid-sentence.
    llm_reasoning_headroom: int = 400


    def working_day_numbers(self) -> set[int]:
        names = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
        days = {names.index(d.strip().lower()[:3]) for d in (self.working_days or "").split(",")
                if d.strip().lower()[:3] in names}
        return days or {0, 1, 2, 3, 4}

    def public_holiday_dates(self) -> set[str]:
        return {d.strip() for d in (self.public_holidays or "").split(",") if d.strip()}

    @property
    def reasoning_body(self) -> dict:
        """OpenRouter's `reasoning` request field, or {} to leave it alone."""
        mode = (self.llm_reasoning or "").strip().lower()
        if mode in {"off", "false", "none", "disabled"}:
            return {"reasoning": {"enabled": False}}
        if mode in {"low", "medium", "high"}:
            return {"reasoning": {"effort": mode}}
        return {}

    @property
    def resolved_reasoning_headroom(self) -> int:
        return 0 if self.reasoning_body.get("reasoning", {}).get("enabled") is False else (
            self.llm_reasoning_headroom
        )
    openrouter_site_url: str = "https://minghwee.com"
    openrouter_app_name: str = "Ming Hwee Chatbot"

    # --- Embeddings ---
    # Must match the RAG pipeline exactly: same model, same dimensions, same
    # provider endpoint. A mismatch produces silently useless similarity
    # scores — and cb_knowledge_base_updated.embedding is a bare `vector` with
    # no declared dimension, so the database will not catch it either.
    openai_api_key: str = ""
    embedding_model: str = "text-embedding-3-small"
    embedding_dimensions: int = 1536
    # Blank = call OpenAI directly. Set to https://openrouter.ai/api/v1 (and
    # EMBEDDING_API_KEY to the OpenRouter key) to embed through OpenRouter, as
    # the pipeline does.
    embedding_base_url: str = ""
    embedding_api_key: str = ""

    @property
    def resolved_embedding_key(self) -> str:
        return self.embedding_api_key or (
            self.openrouter_api_key if self.embedding_base_url else self.openai_api_key
        )

    # --- Voice transcription ---
    # Voice notes are transcribed before they reach the graph, so the model
    # reads them as ordinary text (system prompt rule 14). This uses
    # OpenRouter's audio endpoint, which is NOT the multipart OpenAI one: it
    # takes JSON with base64 audio in `input_audio`. Pointing the base URL at
    # api.openai.com would need the multipart form instead.
    transcription_enabled: bool = True
    transcription_base_url: str = "https://openrouter.ai/api/v1"
    transcription_api_key: str = ""
    transcription_model: str = "openai/gpt-4o-mini-transcribe"
    # Base64 inflates the payload by a third, and a WhatsApp voice note is
    # under a megabyte in practice — this is a guard against downloading
    # something unexpected, not a real constraint.
    transcription_max_bytes: int = 10 * 1024 * 1024
    transcription_timeout_seconds: float = 90.0

    @property
    def resolved_transcription_key(self) -> str:
        return self.transcription_api_key or self.openrouter_api_key

    # --- Leads ---
    # leads.branch_id / leads_candidate.branch_id are NOT NULL with no default,
    # and a WhatsApp enquiry has no branch of its own. Blank = resolve the
    # tenant's HQ branch at runtime and cache it.
    lead_branch_id: str = ""
    lead_enabled: bool = True

    # Who assault escalations and partner enquiries go to. Blank = the oldest
    # active profile with archetype_key 'admin'. Set it when more than one
    # admin exists and it matters which of them is paged.
    escalation_profile_id: str = ""

    # --- Application ---
    tenant_id: str = ""
    environment: str = "development"
    log_level: str = "INFO"
    # How long the client has to stop typing before their messages are treated
    # as one turn. The timer restarts on every message, so a burst of five is
    # still one reply. Raised from 3s: clients routinely pause two or three
    # seconds mid-thought, and each pause was costing them a separate answer.
    # Since trimmed 8 -> 2 for responsiveness, which is below the window that
    # history argues for: a pause longer than 2s splits one thought into two
    # turns again. process_batch()'s mid-turn fold-in and the near-duplicate
    # repeat guard absorb some of that, but not a genuinely slow typist.
    debounce_seconds: float = 2.0
    # Smart debounce (2026-10-12): a message that looks COMPLETE - ends with
    # "?", has 6+ words, or is a transcribed voice note - waits only this long
    # for more. Anything else (a greeting, a fragment, media with no text)
    # still waits debounce_seconds. The timer restarts on every message, and
    # the LAST message decides which wait applies. False = always the full wait.
    smart_debounce: bool = True
    debounce_short_seconds: float = 2.5
    # ...and a reply to the question our last message asked counts as complete
    # however short, unless it is a bare greeting or trails off (",", "and",
    # "or", "but", "also", "..."). False = the rule above only.
    debounce_after_our_question: bool = True

    # "typing..." shown from the moment a message passes the gates, refreshed
    # until the reply goes out (app/whapi/typing.py). False switches it off.
    typing_indicator: bool = True
    typing_refresh_seconds: float = 20.0
    typing_max_seconds: float = 120.0

    # How long Whapi holds a reply showing "typing" before delivering it. Was
    # 1-2 s scaled to the reply's length, added to every reply; the indicator
    # above now covers the wait. False = the old length-scaled 1-2 s.
    short_send_typing: bool = True
    send_typing_seconds: float = 0.5

    # Remembered query embeddings (rag.embed_query). 0 switches it off.
    embed_cache_size: int = 256

    # A per-call LLM timeout by purpose with one immediate retry
    # (llm.complete). False = the old single 45 s timeout and the OpenAI
    # client's own two backed-off retries.
    llm_call_timeouts: bool = True

    # The ticket's CB-YYYY-NNNN in the client-facing handover sentence, and in
    # the chase / "are you there" replies on a parked topic (app/graph/
    # reference.py). False = the old wording, with no reference.
    handover_reference: bool = True

    # One JSON log line per turn with how long each step took (app/timing.py,
    # read by scripts/latency_report.py). No message text, no phone number.
    # False switches it off entirely; nothing else depends on it.
    turn_timing_log: bool = True

    # --- RAG ---
    # Calibrated against cb_knowledge_base_updated (270 chunks) with
    # scripts/check_retrieval.py:
    #
    #   answerable client questions : 0.464 / 0.673 / 0.765  (min/median/max)
    #   off-topic messages          : 0.094 / 0.267 / 0.462
    #
    # The bands separate cleanly apart from one outlier — "do you sell property
    # in singapore" scored 0.462 against "Can expats hire a maid in Singapore?"
    # on the shared words alone. Excluding it, off-topic tops out at 0.313.
    rag_match_threshold: float = 0.35
    rag_match_count: int = 5
    # NOT READ BY ANYTHING. It was the upper gate of a two-gate design; the
    # design collapsed to the single soft floor below and this was left behind.
    # Changing it has no effect — rag_soft_floor is the knob. Kept only so an
    # existing RAG_CONFIDENCE_FLOOR in a deployed .env does not fail to parse.
    rag_confidence_floor: float = 0.45
    # Below this, nothing retrieved is worth answering from: the reply is
    # replaced and the conversation goes to a human. Above it the records ARE
    # used — a partial match on a real question is still our own material, and
    # replacing it with "let me check with the team" reads as a bot that knows
    # nothing.
    #
    # 0.40 sits between the two measured bands: above the off-topic mass
    # (0.313 excluding the outlier) and below the weakest real question
    # (0.464). At the old 0.30 the bot would answer "can you help me fix my
    # aircon" (0.313) out of whatever the records happened to return.
    rag_soft_floor: float = 0.40
    # 20% overlap makes chunks longer; cap what goes into the prompt.
    rag_max_chunk_chars: int = 1200
    # A table_unit row holds a whole table and is never truncated — half a fee
    # table is worse than none, because the model answers confidently from the
    # half it got. Anything longer than this is dropped from the context
    # instead of being cut, so the bot says it will check.
    rag_max_table_chars: int = 3000
    # Blank = search every namespace.
    rag_namespace: str = ""

    # --- Conversation ---
    # How many past messages each turn loads from the DB into the prompt. The
    # collected fields survive across turns in the checkpoint regardless, so this
    # is not about re-asking answered questions — it is the free-text window the
    # model reasons over. A full new_hiring qualification runs 20+ turns, and at
    # 20 the earliest exchanges (an early salary question, a nuance the client
    # gave once) scrolled out of view mid-flow. 40 keeps a long qualification
    # whole without bloating every prompt.
    history_limit: int = 40

    # Safety gate. When set, the bot only engages these numbers and stays
    # completely silent on every other conversation — the portal keeps working
    # as before. Comma-separated, any format. EMPTY MEANS EVERY CLIENT, so keep
    # your own number here until you are ready to go live.
    bot_allowed_numbers: str = ""

    # Do not take over a thread a human agent has touched in the last N hours.
    # Protects live conversations an agent is in the middle of handling.
    agent_grace_hours: int = 24

    # Backstop only used if bot_failure_timeout_minutes below is set to 0.
    # Whenever there is no stored message proving a real agent replied — a bot
    # crash, or an outbound event with nothing to store (a reaction, a delete
    # notice) that still silenced the bot — bot_failure_timeout_minutes is the
    # one that actually governs recovery; this is not a second, slower
    # attempt layered on top of it. The clock starts after the last bot
    # reply. 0 disables the return entirely.
    human_active_timeout_hours: int = 72

    # How long to wait, with no stored evidence of a real agent ever having
    # replied on the thread, before the bot tries again on its own. Covers
    # both a bot crash mid-turn (REASON_CONFUSED — "Bot could not answer" in
    # the portal) and an outbound event that silenced the bot but left nothing
    # to store (see has_message_content() in app/services/message.py) — both
    # look identical to maybe_return_to_bot(), and neither has anything to
    # lose by retrying soon rather than waiting out human_active_timeout_hours,
    # which used to be the only fallback and left a client stuck for most of a
    # day over one bot exception. 0 disables this fast path and falls back to
    # human_active_timeout_hours instead; 0 on both means permanent standdown
    # until an agent resolves the ticket or otherwise flips bot_status back.
    bot_failure_timeout_minutes: int = 30

    # A human agent typing on the thread pauses the bot conversation-wide —
    # the one thing that still does, now that every other trigger is
    # topic-scoped (see cb_tickets / open_topics_for_conversation). The clock
    # restarts on every further agent message and the bot resumes on its own
    # once this many minutes pass with no new one — it does not wait for the
    # agent to mark anything resolved. 0 disables the auto-resume (permanent
    # until explicitly resolved, the old behaviour).
    agent_pause_minutes: int = 10

    # 2026-10-23, the agreed handover rule: a chat a human is handling (an
    # agent's message from the agency number, a quoted reply to one, an agent
    # picking up its ticket) stays paused until the ticket is closed in the
    # portal OR no human message has been sent in it for this many minutes.
    # Every new human message restarts the clock. Used in place of
    # agent_pause_minutes while webhook.HUMAN_IDLE_GATE is on.
    human_idle_minutes: int = 30

    # A collector question this many hours old is not answered by the next
    # message: the collection is dropped and the message read as a fresh one
    # (graph.STALE_INTAKE_RESET).
    intake_stale_hours: float = 6

    # Owner and staff numbers the bot never replies to, comma-separated, any
    # format (webhook.INTERNAL_NUMBERS_SILENT). The cb_internal_contacts table
    # adds to this list once its SQL file is applied.
    internal_numbers: str = ""

    # Answer, once at startup, messages a crash left unanswered
    # (app/services/recovery.py). Needs scripts/sql/recovery_001_claims.sql
    # applied first. Off until that is done and it has been tried on a test number.
    startup_recovery_scan: bool = False

    # Note each thread a conversation stops using, so pruning can find it later
    # (CLAUDE.md section 9.50). Needs scripts/sql/replaced_threads_001_create.sql
    # applied first. Records only: nothing deletes a checkpoint.
    record_replaced_threads: bool = False

    # What was said on a phone call, carried into WhatsApp
    # (app/services/call_context.py). Needs scripts/sql/cb_call_context_001.sql
    # applied first. False = the bot behaves as if no call ever happened.
    call_context_enabled: bool = False
    call_context_poll_minutes: int = 5
    # A call with no transcript is tried again until this old, then given up on.
    call_context_max_wait_hours: float = 24
    # How far back a run looks, so switching on does not read every old call.
    call_context_lookback_hours: float = 48
    # Our own lines that appear as call numbers, comma-separated, any format. Added
    # to WHAPI_SENDER_PHONE, INTERNAL_NUMBERS and every agent's number seen on a call.
    call_context_agency_numbers: str = ""

    # Helper complaint severity and triage (Thomas's guidelines, 2 Nov 2026;
    # app/graph/complaint_triage.py). False = the single crisis reply as before.
    complaint_triage_enabled: bool = True
    # Ask a helper's name once in the complaint flow, only after safety (19 Nov 2026).
    # False = the flow as before: no name question, no name on the ticket.
    complaint_ask_name_enabled: bool = True
    # 18 Dec 2026 follow-up: the P1 message closes with "When you are safe, please reply
    # "safe" so we can continue helping you." (PENDING THOMAS APPROVAL), and a "not safe"
    # or "no" after it gets only the short "added to your case ... call 999" line.
    # False = 'Can you reply "safe" or "not safe"?' and the replies as before.
    not_safe_closing_v2_enabled: bool = True
    # The recruiter's number in the complaint messages. Unset = the clause naming
    # it is dropped. Only ever from here: no number is written in code.
    fcc_contact_number: str = ""
    # When "the next working day" falls, for a complaint's next_followup_date.
    # TODO: Thomas to confirm whether Saturday counts, and the holiday list.
    working_days: str = "Mon,Tue,Wed,Thu,Fri"
    public_holidays: str = ""  # comma-separated ISO dates
    # Copy each complaint's fields into cb_complaint_cases. Needs
    # scripts/sql/cb_complaint_cases_001.sql applied first; nothing reads the copy.
    complaint_case_table: bool = False

    # Thomas's review of 15 Nov 2026 (info_collector / ticket), read once at
    # import. Unset = these defaults, which are the new behaviour; the other
    # value restores the behaviour before each change exactly.
    intro_v2_enabled: bool = True
    empathy_ack_enabled: bool = True
    special_requirements_q_enabled: bool = True
    ask_contact_preference: bool = False
    jobseeker_docs_request_enabled: bool = True
    household_negation_fix_enabled: bool = True
    # Thomas's testing, 29 Nov - 15 Dec 2026: eight fixes, one switch each, read
    # once at import. Unset = the new behaviour; false = the behaviour before.
    household_q_v2_enabled: bool = True
    send_back_intent_enabled: bool = True
    correction_guard_enabled: bool = True
    speak_to_staff_enabled: bool = True
    intro_once_enabled: bool = True
    name_guard_enabled: bool = True
    intake_msg_v2_enabled: bool = True
    all_at_once_fix_enabled: bool = True
    # Live test of 16 Dec 2026: a bare "ok" while our question is pending gets
    # the question again instead of silence. False = silence, as before.
    ack_reask_enabled: bool = True
    # 16 Dec 2026: "an answer to our own question keeps the service" reads the
    # question wherever it sits in our last message, not only on its first line
    # (multi-line replies end with the question). False = first line only.
    answer_reads_whole_message_enabled: bool = True
    # 16 Dec 2026: every intake shows the client what was collected and asks
    # "Is everything correct?" before the closing message and the ticket.
    # False = the closing and the ticket on the last answer, as before.
    confirm_before_close_enabled: bool = True
    # 16 Dec 2026: a job seeker's registration closes on two fixed messages
    # (what to send us, then what happens next with her reference). False =
    # the documents request and the model-written closing, as before.
    candidate_close_v2_enabled: bool = True
    # 28 Dec 2026, Ming Hwee's wording (APPROVED), each false = the earlier
    # behaviour exactly: no "there are no wrong answers" in any intake message;
    # the client's own wording under the details list; the "anything else?"
    # offer asked once per conversation, and a no-more reply to it answered
    # once with the reference and "Thank you and have a nice day."
    intake_no_wrong_answers_removed: bool = True
    confirm_wording_v2: bool = True
    anything_else_once: bool = True
    # 28 Dec 2026, client transfer-hire testing, each false = the earlier
    # behaviour exactly. A transfer client is asked whether they have a helper
    # in mind before her name is asked; a question the records do not answer
    # gets an offer to connect them with our team instead of "I'll come back
    # to you"; a service named mid-intake is asked about (continue or switch).
    transfer_helper_in_mind: bool = True
    kb_gap_offer_handover: bool = True
    topic_switch_natural: bool = True
    # 29 Dec 2026, client live testing on e836de6, each false = that behaviour
    # exactly: a name we hold is never asked for again; a request or how-to about
    # one of our services starts that service, never the KB-gap offer; a new
    # enquiry starts clean (only the name kept) after a closed one, after
    # FRESH_ENQUIRY_IDLE_HOURS without a message, or when the client greets us
    # and asks for a different service; an answer naming a service to "continue
    # or switch?" follows that service; a replacement does not ask the current
    # helper's name; an answer already in the chat is used, not asked for; a
    # price question is answered from the records without qualifying it first;
    # "1, 1 years old" is one child aged 1.
    name_never_reask: bool = True
    kb_gap_not_for_services: bool = True
    fresh_enquiry_reset: bool = True
    fresh_enquiry_idle_hours: float = 12
    topic_switch_answer: bool = True
    replacement_no_helper_name: bool = True
    answer_already_given: bool = True
    price_direct: bool = True
    count_parse: bool = True

    # The WhatsApp Business app can send greeting and away messages by itself.
    # They arrive as outbound messages the bot did not send, which the agent
    # detector would otherwise read as "a human has taken over" — silencing the
    # bot on every new conversation. Separate multiple texts with '||'.
    whatsapp_auto_reply_texts: str = (
        "Thank you for contacting Ming Hwee Agency! "
        "Please let us know how we can help you."
    )

    @property
    def auto_reply_texts(self) -> set[str]:
        from app.utils import normalize_text

        return {
            normalize_text(part)
            for part in self.whatsapp_auto_reply_texts.split("||")
            if part.strip()
        }

    @property
    def gate_enabled(self) -> bool:
        """Whether the allowlist is in force.

        Read from the RAW setting, never from the parsed set: if every entry
        were malformed the set would be empty, and treating that as "no gate"
        would silently unleash the bot on every client. Fail closed.
        """
        return bool(self.bot_allowed_numbers.strip())

    @property
    def allowed_numbers(self) -> set[str]:
        from app.utils import digits_only, normalize_phone

        numbers: set[str] = set()
        for part in self.bot_allowed_numbers.replace(";", ",").split(","):
            part = part.strip()
            if not part:
                continue
            if len(digits_only(part)) < 8:
                # e.g. a leftover '+65XXXXXXXX' placeholder.
                continue
            numbers.add(normalize_phone(part))
        return numbers

    @property
    def internal_number_set(self) -> set[str]:
        """INTERNAL_NUMBERS parsed the way BOT_ALLOWED_NUMBERS is."""
        from app.utils import digits_only, normalize_phone

        numbers: set[str] = set()
        for part in self.internal_numbers.replace(";", ",").split(","):
            part = part.strip()
            if part and len(digits_only(part)) >= 8:
                numbers.add(normalize_phone(part))
        return numbers
    # The WhatsApp portal is subscribed to the same Whapi channel and already
    # maintains last_message_body/last_message_at/last_direction/unread_count.
    # Leave true so the bot does not double-count unread badges; set false when
    # running the bot on a channel the portal is not connected to.
    portal_manages_conversation_meta: bool = True

    # --- KB Admin UI preparation ---
    # Read the pricing/contact rules from cb_kb_rules instead of the code
    # defaults in app/services/kb_rules.py. OFF means byte-for-byte today's
    # behaviour. Switch on only after selfcheck_kb_prep.py's drift check passes
    # against the database this points at.
    rules_from_db: bool = False
    # Secret for POST /admin/preview (X-Admin-Preview-Key header). Empty means
    # the route is never registered - it answers 404 and is absent from the
    # API schema, whatever body is sent (§9.32).
    admin_preview_secret: str = ""
    # Previews run the real model inside the live bot's one process, so they
    # are capped: this many per minute, and never two at once.
    admin_preview_per_minute: int = 10
    # /docs, /redoc and /openapi.json. Opt-in rather than keyed on
    # ENVIRONMENT, because ENVIRONMENT defaults to "development" and
    # .env.example sets it so - a server that never changed it would publish
    # every route, the webhook path pattern included (§9.33).
    enable_api_docs: bool = False
    # Header X-Health-Key on /health/ready shows "warnings" from anywhere. Empty
    # means no key opens it, and only a request from inside the container sees them.
    health_details_key: str = ""

    # --- ADLC hardening (2026-12-21) ---
    # The event log cb_bot_events (app/services/monitor_events.py): a failed send,
    # a bot_error, every handover and ticket, complaints by level, a degraded
    # health check, startup. Written after the reply path, never awaited by it;
    # no phone number or message text. Needs scripts/sql/monitor_events_001
    # applied; with the table missing it logs one ERROR per 10 min and the bot is
    # unaffected. False = nothing is written.
    monitor_events_enabled: bool = True
    # The monitoring API, GET /internal/monitor/* (app/monitor/), read-only, header
    # X-Monitor-Key. Empty = the routes are never registered (404). The dashboard
    # (monitor-ui/) calls it server to server with this key.
    monitor_api_key: str = ""

    @property
    def model_is_pinned(self) -> bool:
        """Whether OPENROUTER_MODEL names one exact version, not a moving alias.

        OpenRouter's catalogue (read 2026-12-21) carries no dated snapshot ids
        for this family: `openai/gpt-5.6-luna` IS the fixed 5.6 Luna version,
        while `~openai/gpt-luna-latest` is the alias that changes underneath
        you. So pinned = a version number in the slug and no `latest`/`~`.
        """
        slug = (self.openrouter_model or "").strip().lower()
        if not slug or slug.startswith("~") or "latest" in slug:
            return False
        import re as _re

        return bool(_re.search(r"\d", slug.split("/")[-1]))

    @property
    def is_production(self) -> bool:
        return self.environment.lower() in {"production", "prod"}


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
