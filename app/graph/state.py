"""LangGraph conversation state.

The checkpointer persists this per ``langgraph_thread_id``, so multi-turn
information collection survives across separate WhatsApp messages.
"""

from __future__ import annotations

import logging
from typing import Annotated, Any, TypedDict

logger = logging.getLogger(__name__)

# --- Intents ---------------------------------------------------------------

# Questions about Ming Hwee itself — who we are, what we do, where we are.
# Answered from the identity block in the system prompt, not from the knowledge
# base: "what services do you provide" retrieves at 0.38, below the confidence
# floor, so the weak-retrieval guard was replacing a perfectly good answer with
# "let me check with the team".
AGENCY_INFO_INTENT = "agency_info"

INFORMATIONAL_INTENTS = {
    "general_question",
    "process_question",
    "document_question",
    "greeting",
    "smalltalk",
    AGENCY_INFO_INTENT,
}

SERVICE_INTENTS = {
    "new_hiring",
    "direct_hiring",
    "replacement",
    "transfer",
    "renewal",
    "home_leave",
    "passport_renewal",
    "insurance",
    # A helper who has run away or gone missing (2026-09-29). Not a sale and
    # not in the ticket CHECK constraint - it is filed under dispute_salary by
    # TICKET_SERVICE_FALLBACK, with the true key kept in captured_info.
    "missing_helper",
    # A complaint about us (2026-10-07). Not a sale either, and filed under
    # dispute_salary the same way, with the true key in captured_info.
    "complaint",
}
# Dec 2026 FIX 2: "send my helper home" with no replacement asked for is its own
# service (SEND_BACK_INTENT_ENABLED). Absent with the switch off.
SEND_BACK = "send_back"
try:
    from app.config import settings as _settings

    if _settings.send_back_intent_enabled:
        SERVICE_INTENTS.add(SEND_BACK)
except Exception:  # noqa: BLE001 - state must import without settings
    pass

ENQUIRY_INTENTS = {"fee_enquiry", "salary_enquiry"}

DISPUTE_INTENTS = {"dispute_salary", "dispute_assault"}

# Questions whose answer lives in the knowledge base rather than on a ticket.
#
# These are the one thing a parked topic must NOT silence. "How much is your
# agency fee", "what documents do I need" and "how long does it take" are not
# chasing the case a human is working — they are general questions we can answer
# from our own material, and answering them costs the agent nothing. Left in the
# blocked-topic branch they were logged and ignored: three questions in a row,
# three silences, which is what the client sees as the bot having died.
KB_QUESTION_INTENTS = {
    "fee_enquiry",
    "salary_enquiry",
    "document_question",
    "process_question",
    "general_question",
}

CASE_INTENT = "case_enquiry"

# An attachment with no question attached: acknowledged, then ticketed and
# handed to a human, who is the only one who can actually open it.
MEDIA_INTENT = "media_received"

# A helper offering herself for placement, or a supplier/agent offering one.
# Both are real Ming Hwee business, and neither is an employer flow — before
# this existed a job seeker was pushed through direct_hiring and asked for the
# employer's name and the helper's passport number.
CANDIDATE_INTENT = "candidate_registration"

ALL_INTENTS = (
    INFORMATIONAL_INTENTS
    | SERVICE_INTENTS
    | ENQUIRY_INTENTS
    | DISPUTE_INTENTS
    | {CASE_INTENT, MEDIA_INTENT, CANDIDATE_INTENT, "other"}
)

# Intents that map 1:1 onto a cb_tickets.service_type
TICKETABLE_INTENTS = (
    SERVICE_INTENTS
    | ENQUIRY_INTENTS
    | {"dispute_salary", "dispute_assault", MEDIA_INTENT, CANDIDATE_INTENT}
)

# Ticketed straight away rather than collected against: the bot acknowledges,
# raises the ticket and hands over without asking a list of questions.
# candidate_registration used to be here; it now collects the handful of
# entry-level details a leads_candidate row needs.
TICKET_ONLY_INTENTS = {MEDIA_INTENT}

# Contact types we can raise a lead for. Suppliers and partners have no lead
# table yet — they are ticketed and handed over as before.
LEAD_CONTACT_TYPES = {"employer", "candidate"}


def _last_write(_current: Any, new: Any) -> Any:
    return new


RESET_KEY = "__reset__"
CLEAR_KEY = "__clear__"


def _merge_counts(current: dict | None, new: dict | None) -> dict:
    """Per-field ask counters, added rather than replaced.

    Drives two things the collector cannot do without memory across turns:
    knowing whether a field was ever actually put to the client, and noticing
    that it has now been put to them three times running with no usable answer.
    """
    incoming = dict(new or {})
    reset = bool(incoming.pop(RESET_KEY, False))
    merged = {} if reset else dict(current or {})
    for key, value in incoming.items():
        merged[key] = merged.get(key, 0) + int(value or 0)
    return merged


def _merge_unique(current: list | None, new: list | None) -> list:
    """A set that keeps its order, accumulated across turns.

    Used for the services we have already explained end to end. It must survive
    the per-turn reset in graph._TURN_RESET the same way created_lead_id does:
    a briefing given on turn three is still given on turn nine, and repeating it
    would be worse than never having given it.
    """
    merged = list(current or [])
    for item in new or []:
        if item and item not in merged:
            merged.append(item)
    return merged


def _merge_dict(current: dict | None, new: dict | None) -> dict:
    """Collected info accumulates across turns instead of being replaced.

    A node can force a clean slate by including ``__reset__``. The info
    collector uses that when the client changes service: answers given for a
    hiring enquiry are not answers to a work-permit renewal, and carrying them
    over puts a previous service's fields into the new service's ticket.
    """
    incoming = dict(new or {})
    reset = bool(incoming.pop(RESET_KEY, False))
    # Keys a node takes back (CLEAR_KEY): a name the client says is not theirs,
    # or a required field re-opened for one last ask. Only the Dec 2026 fixes
    # send it, so with their switches off nothing is ever removed this way.
    cleared = incoming.pop(CLEAR_KEY, None) or []
    merged = {} if reset else dict(current or {})
    for key in cleared:
        merged.pop(key, None)
    for key, value in incoming.items():
        if value in (None, "", []):
            continue
        merged[key] = value
    return merged


def effective_contact_type(state: "ConversationState") -> str:
    """Who we are talking to, weighing the record against what this message says.

    A contact_type backed by an employers/candidates/profiles row is a master
    record and always wins — one message that sounds otherwise does not turn an
    employer into a job seeker.

    A contact_type with no master record behind it came from a previous lead,
    which is a far softer thing: it says only what that number enquired about
    last time. Trusting it as absolutely as a master record meant a number that
    once registered a helper stayed a candidate forever, so an employer writing
    "I am looking for a maid" had a leads_candidate row opened for them and was
    asked which country they were from.
    """
    stored = (state.get("contact_type") or "").strip().lower()
    detected = (state.get("detected_contact_type") or "").strip().lower()

    has_master_record = any(
        state.get(key)
        for key in ("matched_employer_id", "matched_candidate_id", "matched_supplier_id")
    )
    if stored and stored != "unknown" and has_master_record:
        return stored

    # An OPEN lead on this number sits between the two. It is not a master
    # record, but it is not one message's reading either: it was written when
    # this enquiry started and it is what the current flow is being collected
    # against. Letting a fresh per-message detection override it is how a live
    # conversation flipped employer -> candidate -> employer on consecutive
    # turns, and the collector — correctly, for a real service change — threw
    # away the name and email it had already gathered and asked for them again.
    #
    # Only while the lead is open, and only against a detection that disagrees:
    # a client who genuinely comes back as the other party gets a new lead, and
    # that new kind then wins here in its turn.
    lead_kind = (state.get("lead_kind") or "").strip().lower()
    if lead_kind and detected and detected != lead_kind:
        logger.info(
            "Conversation %s reads as a %s this message, but the open lead on this "
            "number is a %s one — keeping %s so the flow is not reset mid-enquiry",
            state.get("conversation_id"),
            detected,
            lead_kind,
            lead_kind,
        )
        return lead_kind

    return detected or stored or "unknown"


def conversation_ref(state: "ConversationState") -> dict[str, Any]:
    """The subset of the conversation row the ticket/handover services need."""
    return {
        "id": state.get("conversation_id"),
        "customer_number": state.get("phone"),
        "customer_name": state.get("customer_name"),
        "matched_employer_id": state.get("matched_employer_id"),
        "matched_candidate_id": state.get("matched_candidate_id"),
        "matched_supplier_id": state.get("matched_supplier_id"),
        "matched_case_id": state.get("matched_case_id"),
        "matched_cases": state.get("matched_cases"),
    }


class ConversationState(TypedDict, total=False):
    # --- Conversation identity ---
    conversation_id: int
    phone: str
    customer_name: str
    thread_id: str

    # --- Who we are talking to ---
    contact_type: str
    matched_employer_id: str | None
    matched_candidate_id: str | None
    matched_supplier_id: str | None
    matched_case_id: str | None
    # Every case the portal holds for this contact, live ones first, read fresh
    # each turn like prior_hires and placed_helper. Additive context only - no
    # node branches on it and no flow changes shape because it is non-empty.
    # See contact.get_cases for the three columns a case is resolved through.
    matched_cases: list[dict[str, Any]] | None
    salesperson_profile_id: str | None
    # Non-archived `placements` rows for this employer: how many helpers we have
    # actually placed with them. 0 means "we have no record", NOT "first time" —
    # an unknown number is also 0. Only a positive count is evidence.
    prior_hires: int

    # The employer's name as our own records hold it. Distinct from
    # customer_name, which is the WhatsApp push name - see
    # contact.get_record_name and ticket.NAME_FROM_RECORD_ONLY.
    record_name: str
    # The one helper our records place with this employer, when there is exactly
    # one and the row names her: {"helper_name": ..., "nationality": ...}. None
    # whenever there is any doubt. There is NO passport data in the database to
    # go with it — see contact.get_placed_helper.
    placed_helper: dict[str, Any] | None
    # Every helper we know this client has (live placements, then helpers named
    # on their earlier tickets), offered for CONFIRMATION by the helper
    # services - never filled in silently. Set by the webhook each turn.
    known_helpers: list[dict[str, Any]]
    # Helpers the client has named in THIS conversation's collections
    # (Step 2b, 2026-10-13), offered for confirmation alongside
    # known_helpers after a service switch. Accumulates; not in _TURN_RESET.
    helpers_named: Annotated[list[str], _merge_unique]
    # Hours since the last message on the thread before this turn; None for a
    # first message. "Welcome back" is said only after a real break.
    hours_since_last_message: float | None
    # Topics whose latest ticket on this conversation is resolved or closed
    # ({topic_key: {ticket_number, status, updated_at}}). Set by the webhook
    # each turn, so a status question about finished work is answered as
    # finished instead of restarting the intake.
    completed_topics: dict[str, dict[str, Any]]
    # {topic_key: ticket_number} - the finished ticket whose collection the
    # collector has already restarted for a new request, so the new
    # collection is not mistaken for the finished one (finished_collection).
    # Persisted: deliberately absent from _TURN_RESET.
    restarted_topics: dict[str, Any]
    # Their last few cb_tickets rows (newest first), shown to a returning
    # employer's prompt so it can flag a topic that looks different from what
    # they raised before instead of silently starting a fresh collection.
    recent_tickets: list[dict[str, Any]] | None
    # An open leads/leads_candidate row this number already matched.
    matched_lead_id: str | None
    matched_lead_number: str | None
    lead_kind: str | None
    # The whole lead row, so the collector can fill in what we were told last
    # time instead of asking for it again. Read per turn, never persisted on
    # wp_chat_conversations — it has no column for it.
    matched_lead: dict[str, Any] | None
    # A lead THIS conversation opened, on the turn the client gave their name.
    # Kept apart from matched_lead_id because only this one may be written to:
    # §1B leaves a lead from an earlier enquiry to whoever has worked it since.
    created_lead_id: str | None
    created_lead_number: str | None
    # Which table created_lead_id lives on. Deliberately NOT lead_kind: that one
    # describes the MATCHED lead and the webhook rewrites it every turn from a
    # fresh find_by_phone(), so it is None whenever no earlier lead exists — which
    # is exactly the case where we opened one ourselves. _finish_lead() read
    # lead_kind, got None, and fell back to 'employer'; on a candidate enquiry
    # that sent the update to `leads` with a leads_candidate id, where it matched
    # nothing and said so in no log.
    created_lead_kind: str | None
    # What the classifier thinks this contact is, used only while the database
    # says 'unknown'.
    detected_contact_type: str | None

    # --- This turn's input ---
    incoming_text: str
    history_text: str
    # Attachments in this batch, so the media ticket can name what to open.
    media_items: list[dict[str, Any]]

    # --- Classification ---
    intent: str
    service_type: str | None
    intent_confidence: float
    intent_reasoning: str

    # --- Retrieval ---
    rag_matches: list[dict[str, Any]]
    rag_context: str
    rag_best_score: float
    case_summary: dict[str, Any] | None

    # --- Topic-scoped blocking ---
    # Open tickets on this conversation, keyed by topic — read fresh from
    # cb_tickets every turn (see open_topics_for_conversation), never
    # persisted on the checkpoint. A topic with an entry here is off-limits:
    # the bot acknowledges a message about it instead of answering or
    # re-collecting, until the ticket closes. Every other topic on the same
    # conversation is unaffected.
    blocked_topics: dict[str, dict[str, Any]]

    # --- Information collection ---
    collected_info: Annotated[dict[str, Any], _merge_dict]
    # The client's own words per field ({key: {"value", "said"}}), shown in the
    # details list they confirm (CONFIRM_BEFORE_CLOSE). A quote is used only
    # while the field still holds the value it was given with, so a stale one
    # never shows. Accumulates; deliberately absent from _TURN_RESET.
    said_info: Annotated[dict[str, Any], _merge_dict]
    # Which service collected_info belongs to, so a switch can clear it.
    collected_service: str | None
    # The client's first line on the turn that switched collected_service, so
    # the extractor reads only the history since then. Persists like
    # collected_service; deliberately absent from _TURN_RESET.
    collected_since: str | None
    # The question the collector asked last turn ({"key", "text"}), so the next
    # turn can tell whether it was ever SENT - a reply held while the client
    # was still typing never is, and must not count as asked.
    last_question: dict[str, Any] | None
    missing_field_keys: list[str]
    # How many times each field has actually been asked, cleared on a service
    # switch alongside collected_info.
    asked_field_counts: Annotated[dict[str, int], _merge_counts]

    # Services whose process, documents, cost and timing we have already laid
    # out in full. Accumulates, and is deliberately absent from _TURN_RESET.
    briefed_services: Annotated[list[str], _merge_unique]
    # Notes that are said ONCE per conversation and then never again, by
    # key. Same shape and the same reason as briefed_services above:
    # accumulates, and is deliberately absent from _TURN_RESET. The first
    # entry is 'workload' (2026-09-17) - telling a client twice that their
    # job is too big for one helper reads as an argument, not as advice.
    flagged_once: Annotated[list[str], _merge_unique]
    # Step 6c: "offered", then "one" or "all" - how the client wants the
    # questions. Kept for the whole conversation, absent from _TURN_RESET.
    question_style: str
    # 2026-10-28 (app/graph/clarify.py): the vague action request we asked a
    # question about ({"kind", "request", "question", "asked_at"}), kept until
    # the answer arrives; absent from _TURN_RESET. The three below are per turn.
    pending_action: dict[str, Any] | None
    clarify_action: str | None
    action_answer: bool
    action_summary: str | None
    # A question that only needs answering - the next turn may collect.
    answer_only: bool
    # Batch G G5/G6: the candidates row behind this number (name, country),
    # read per turn by the webhook. Confirmed with her before it is used.
    candidate_record: dict[str, Any] | None
    info_complete: bool

    # --- Phone calls (app/services/call_context.py), only with the switch on ---
    # The recent calls on this conversation, read by the webhook each turn.
    call_context: list[dict[str, Any]]
    # Calls whose facts have been weighed against the chat, once each, and what
    # a call replaced or lost to ({key, value, older, applied, source, call_date}).
    # Both accumulate, and are absent from _TURN_RESET.
    call_merged: Annotated[list[str], _merge_unique]
    call_fact_history: Annotated[list[dict[str, Any]], _merge_unique]

    # --- Helper complaints (app/graph/complaint_triage.py) ---
    # What the flow decided this turn: per turn, in _TURN_RESET.
    complaint_step: dict[str, Any] | None
    # The case as last written. The ticket is the record; this copy is used only
    # while a ticket could not be raised. Absent from _TURN_RESET.
    complaint_case: dict[str, Any] | None
    # We answered a helper's question and asked whether anything else worries her
    # ({"question", "answer"}), kept until she replies. Absent from _TURN_RESET.
    complaint_p4: dict[str, Any] | None

    # --- Thomas's testing, 29 Nov - 15 Dec 2026 ---
    # Services the client said they do not want ("I don't need a new helper"):
    # never asked about again in this conversation (CORRECTION_GUARD). Absent
    # from _TURN_RESET.
    dropped_services: list[str]
    # "I need to talk to Shirley": {"name", "ticket_number", "ticket_id",
    # "asked"} until the client says what it is about (SPEAK_TO_STAFF). Absent
    # from _TURN_RESET.
    staff_request: dict[str, Any] | None
    # A name the client said is not theirs ("I'm not Lucas"), so "do you know
    # who I am?" is answered honestly (NAME_GUARD). Absent from _TURN_RESET.
    name_removed: str | None
    # A reply decided before retrieval (a correction, a name denial): the turn
    # ends after the classifier. Per turn, in _TURN_RESET.
    end_turn: bool
    # The client corrected us: the reply opens with one apology. Per turn.
    apology_prefix: bool
    # Hours since Claire last introduced herself on this thread, set by the
    # webhook each turn (INTRO_ONCE); None when she has not.
    claire_intro_hours: float | None

    # --- 28 Dec 2026 (app/graph/kb_gap.py, app/graph/topic_switch.py) ---
    # The offer to connect the client with our team over a question the
    # records do not answer ({"question", "pending"}), until they reply.
    # Absent from _TURN_RESET.
    kb_gap_offer: dict[str, Any] | None
    # Questions the records could not answer, kept for the KB team (masked).
    kb_gaps: Annotated[list[str], _merge_unique]
    # "Continue with X first, or switch to Y?" ({"current", "new"}), until the
    # client answers. Absent from _TURN_RESET.
    topic_switch_offer: dict[str, Any] | None
    # 29 Dec 2026 (FRESH_ENQUIRY_RESET): this turn starts a new enquiry, so the
    # extractor is given none of the earlier chat. Per turn, in _TURN_RESET.
    fresh_enquiry: bool
    # 16 Dec 2026 (CONFIRM_BEFORE_CLOSE): the summary shown before the closing,
    # {"service", "status": pending|confirmed, "changes"}. Absent from
    # _TURN_RESET; cleared on a switch. Never written with the switch off.
    confirmation: dict[str, Any] | None

    # --- Output ---
    reply: str
    reply_sent: bool
    # This turn needs no reply at all — an acknowledgement or a sign-off, which
    # a person reads and does not answer. Set by the classifier, honoured by the
    # router, and delivered as an empty reply (the webhook sends nothing).
    suppress_reply: bool
    # The reply is approved wording: run_turn's reply guards leave it alone.
    reply_is_fixed: bool
    # Never dropped as a repeat, never held while she is still typing (a P1).
    reply_must_send: bool
    # Further messages sent straight after the reply.
    extra_replies: list[str]
    # Messages sent just BEFORE the reply (15 Nov change 5: a job seeker's
    # document request ahead of her closing message). Fixed, vetted text.
    lead_replies: list[str]
    # When a job seeker's first file after her registration was answered (ISO,
    # UTC). Further files within 30 minutes get no reply. Kept across turns.
    jobseeker_media_at: str

    # --- Handover ---
    needs_handover: bool
    handover_reason: str | None
    handover_done: bool
    ticket_id: str | None
    ticket_number: str | None
    assigned_agent_id: str | None
    assignment_rule: str | None
