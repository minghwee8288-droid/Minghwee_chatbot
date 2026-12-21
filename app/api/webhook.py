"""Whapi webhook endpoint and the message-processing pipeline.

The endpoint acknowledges immediately and does the real work in the
background — Whapi retries anything that does not return quickly.
"""

from __future__ import annotations

import asyncio
import logging
import random
import re
import time
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from hmac import compare_digest
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Request, Response, status

from app import timing
from app.config import settings
from app.graph.graph import run_turn
from app.graph.guards import INTRO_ONCE_ENABLED
from app.graph.guards import (
    answering_our_question,
    greeting_only,
    near_duplicate,
    recent_bot_lines,
)
from app.graph.nodes.complaint_triage import emergency_reply as complaint_emergency_reply
from app.graph.nodes.handover_executor import ASSAULT_FALLBACK_REPLY
from app.graph.nodes.intent_classifier import (
    confirm_harm,
    matches_assault_keywords,
    non_english_harm_check_due,
)
from app.services import assignment as assignment_service
from app.services import monitor_events
from app.services import call_context
from app.services import contact as contact_service
from app.services import conversation as conversation_service
from app.services import handover as handover_service
from app.services import internal_contacts
from app.services import lead as lead_service
from app.services import message as message_service
from app.services import ticket as ticket_service
from app.services import transcription as transcription_service
from app.utils import redact_nric
from app.whapi.client import WhapiError, whapi
from app.whapi import typing as typing_indicator
from app.whapi.debouncer import MessageDebouncer
from app.whapi.parser import INBOUND_RECEIPT_LOG, IncomingMessage, parse_webhook, verify_signature

logger = logging.getLogger(__name__)

router = APIRouter(tags=["webhook"])

# Marker for the one stand-down reason no emergency may override.
ALLOWLIST_BLOCK = "number not in BOT_ALLOWED_NUMBERS"
# ...and its twin: an owner's or a staff member's own number.
INTERNAL_BLOCK = "an internal (owner/staff) number"

# 2026-10-23, the bot answering inside a staff conversation. Each False for the
# earlier behaviour.
#
# The agreed handover rule, on the per-chat pause that already existed
# (agent_took_over -> human_active, maybe_return_to_bot): the pause ends when a
# ticket on the chat is closed in the portal, or after settings.
# human_idle_minutes (30) with no human message - each one restarts it - in
# place of agent_pause_minutes (10). A staff member wrote to a client at
# 2:49 PM, the client answered "Afternoon" / "Okay." at 3:20 PM, and the
# ten-minute pause had expired, so the bot asked an old intake question. After
# the pause the pending question is dropped (graph.stale_intake_reset).
HUMAN_IDLE_GATE = True
# Owner/staff numbers (INTERNAL_NUMBERS, cb_internal_contacts) are never
# answered, not even by the emergency override - they are colleagues.
INTERNAL_NUMBERS_SILENT = True
# A client quoting a message the bot did not send (a staff message) is talking
# to that person: no reply, and the thread is paused as for an agent message.
QUOTED_HUMAN_REPLY_PAUSES = True
# A ticket an agent has picked up (status in_progress, within the pause) keeps
# the bot quiet on the whole thread.
TICKET_PICKUP_PAUSES = True

# How recent "our last message" has to be for the repeat guard below to apply.
# The guard exists for one specific race — two messages typed seconds apart
# turning into two turns that both answer the same question — so it should
# not still be live minutes later. Two KB answers that share a template
# ("X helpers start at roughly S$A to S$B...") but differ only in the
# nationality word and the four figures score well above near_duplicate's 0.8
# ratio threshold even though they answer two different questions. Live,
# "Can you tell me salary of filipino helpers" got answered correctly, and
# "Ok and for indonesia works??" a minute later got silently swallowed as a
# repeat of it — same sentence shape, different country, different numbers —
# and the client got nothing for fifteen minutes until a later rephrasing
# happened to fall outside the ratio by chance.
_REPEAT_GUARD_WINDOW_SECONDS = 90

# How many times one locked run will fold in messages that arrived mid-turn.
# Bounded so a message storm cannot spin here; the final pass always sends.
_MAX_PASSES = 5

# One lock per conversation, so turns on the same thread never overlap.
_LOCKS: dict[str, asyncio.Lock] = {}

# A blue tick that lands the instant the message arrives reads as a machine.
# A person notices their phone, not the server; this is what the delay below
# stands in for. Randomised within the window rather than fixed so it does
# not land on the same beat every single time.
#
# Cut from 10-20s: the whole thread was reading as slow, and this window was
# the worst offender because it could put the tick AFTER the reply. Both
# timers start when the message lands, and a fast turn (debounce + graph +
# typing) finishes inside ~12s, so a tick at 15s arrived second — an ordering
# no human produces. Kept jittered rather than a flat 2.0 so it still does not
# land on the same beat every time.
_READ_RECEIPT_DELAY_RANGE = (1.0, 3.0)

# asyncio does not keep a fire-and-forget task alive on its own — nothing else
# holds a reference to it, so it can be garbage-collected mid-sleep and the
# tick never goes out. Held here until it finishes, then dropped.
_READ_RECEIPT_TASKS: set[asyncio.Task] = set()


def _schedule_read_receipt(message_id: str | None) -> None:
    """Mark a message read after a human-length pause, without delaying the turn."""
    if not message_id:
        return

    async def _mark_after_delay() -> None:
        await asyncio.sleep(random.uniform(*_READ_RECEIPT_DELAY_RANGE))
        await whapi.mark_read(message_id)

    task = asyncio.create_task(_mark_after_delay())
    _READ_RECEIPT_TASKS.add(task)
    task.add_done_callback(_READ_RECEIPT_TASKS.discard)

# Webhook-level replay guard.
#
# This deliberately does NOT test whether the message row already exists: the
# WhatsApp portal is subscribed to the same Whapi channel and writes the same
# rows to wp_chat_messages. If a stored row were treated as "already handled",
# whichever service inserted first would silence the other — the bot would stop
# replying to clients, or miss an agent taking over.
_PROCESSED: "OrderedDict[str, float]" = OrderedDict()
_PROCESSED_TTL_SECONDS = 900
_PROCESSED_MAX = 5000


def _already_processed(message_id: str) -> bool:
    now = time.monotonic()
    stamp = _PROCESSED.get(message_id)
    if stamp is not None and now - stamp <= _PROCESSED_TTL_SECONDS:
        return True
    _PROCESSED[message_id] = now
    while len(_PROCESSED) > _PROCESSED_MAX:
        _PROCESSED.popitem(last=False)
    return False


# --- Endpoint --------------------------------------------------------------

@router.post("/webhook/whapi")
async def whapi_webhook(request: Request, background: BackgroundTasks) -> Response:
    return await _accept(request, background)


async def _accept(
    request: Request, background: BackgroundTasks, *, verified: bool = False
) -> Response:
    raw_body = await request.body()

    if not verified and not verify_signature(raw_body, dict(request.headers)):
        logger.warning("Rejected webhook with an invalid signature")
        return Response(status_code=status.HTTP_401_UNAUTHORIZED)

    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001 - malformed body, nothing to retry
        logger.warning("Webhook body was not valid JSON")
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    if isinstance(payload, list):  # some channels batch events into an array
        for item in payload:
            if isinstance(item, dict):
                background.add_task(handle_payload, item)
    elif isinstance(payload, dict):
        background.add_task(handle_payload, payload)

    return Response(status_code=status.HTTP_200_OK)


@router.post("/webhook/whapi/{secret}")
async def whapi_webhook_with_path_secret(
    secret: str, request: Request, background: BackgroundTasks
) -> Response:
    """Same endpoint, with the shared secret in the URL path.

    This mirrors how the WhatsApp portal's webhook is configured on this Whapi
    channel, and works even where custom webhook headers are not available.
    """
    configured = settings.whapi_webhook_secret
    if not configured or not compare_digest(secret, configured):
        logger.warning("Rejected webhook with an invalid path secret")
        return Response(status_code=status.HTTP_401_UNAUTHORIZED)
    return await _accept(request, background, verified=True)


@router.get("/webhook/whapi")
async def whapi_webhook_verify() -> dict[str, str]:
    """Whapi pings the URL when the webhook is configured."""
    return {"status": "ok"}


# --- Pipeline --------------------------------------------------------------

async def _resolve_lid(message: IncomingMessage) -> bool:
    """Put the client's real phone number on a message that arrived as a LID.

    WhatsApp identifies some senders by an opaque LID once the business number
    moves onto Meta's hosted service, and the payload can carry NO phone number
    at all - measured live on 2026-09-10, both `from` and `chat_id` were
    "116909177569373@lid". `normalize_phone` had been turning that into the
    "phone number" +116909177569373, so an allowlisted client was stood down on
    every message.

    Everything downstream is keyed on the phone - the allowlist, get_by_phone,
    identify, the lead, the ticket - so this has to happen before any of them,
    which is why it is here and not in the parser (parsing is sync; this is an
    HTTP call). Whapi's /chats endpoint carries the number.

    Returns False when the message must not be handled AT ALL, which is the
    2026-09-14 correction to this function. It used to say "standing down" and
    then simply `return`, so the message carried on into handle_inbound /
    handle_outbound still holding the pseudo-number normalize_phone had minted
    out of the LID. Inbound that was invisible - the allowlist blocked the
    fabricated number, which is why the log reads "standing down ... not in
    BOT_ALLOWED_NUMBERS" one line under the warning that says we already had.
    OUTBOUND there is no allowlist at all: handle_outbound calls get_or_create
    on whatever number it is handed, so an agent replying in an unresolvable
    chat MINTED A CONVERSATION ROW keyed on a LID. Measured on the live
    database, 2026-09-14: **145 such rows**, 14 messages and 3 handovers
    against them, and `11875735592960` holding row 4417 while the same client's
    real number holds row 4032 - the split conversation section 9.16 says not to
    create, created by a path nobody had looked at.
    """
    if not message.lid:
        return True
    phone = await whapi.resolve_lid(message.lid)
    if not phone:
        logger.warning(
            "Message %s is from LID %s and Whapi could not give a phone number - "
            "dropping it, because every lookup here is keyed on the number and "
            "%s is not one",
            message.whapi_message_id,
            message.lid,
            message.customer_number,
        )
        return False
    logger.info("Message %s: LID %s is %s", message.whapi_message_id, message.lid, phone)
    message.customer_number = phone
    return True


async def handle_payload(payload: dict[str, Any]) -> None:
    for message in parse_webhook(payload):
        try:
            if not await _resolve_lid(message):
                # Not "stand down" - handled at all. The bot already stayed
                # quiet; what this stops is the WRITE on the way past.
                continue
            if message.from_me:
                await handle_outbound(message)
            else:
                await handle_inbound(message)
        except Exception:  # noqa: BLE001 - one bad message must not stop the rest
            logger.exception("Failed to handle message %s", message.whapi_message_id)


async def emergency_override(conversation: dict[str, Any], text: str) -> bool:
    """Answer a report of harm even when the bot is meant to stay silent.

    Without this, someone reporting an assault at 2am on a thread an agent
    touched yesterday gets nothing at all — no reply, no ticket, nobody paged —
    until an agent opens the portal in the morning. Safety outranks the silent-
    handover rule.

    The conversation still belongs to the human: this sends one safety message
    and raises an urgent escalation, then stops. It does not take the thread
    over, so an agent arriving later is not fighting the bot for it.
    """
    # The keywords are English; a message that is not mainly English is
    # checked whatever its words (Step 3, NON_ENGLISH_HARM_CHECK).
    if not (matches_assault_keywords(text) or non_english_harm_check_due(text)):
        return False
    if not await confirm_harm(text):
        logger.info("Assault keywords on a stood-down thread, but verification disagreed")
        return False

    # A helper's report goes down the complaint flow, in the same words as any
    # other hour. An employer's chat, or the switch off, carries on as below.
    fixed_reply = await complaint_emergency_reply(conversation, text)
    if fixed_reply:
        logger.warning("EMERGENCY OVERRIDE on conversation %s - complaint reply", conversation["id"])
        try:
            await message_service.send_bot_reply(conversation, fixed_reply)
        except WhapiError:
            logger.exception("Could not deliver the emergency reply on conversation %s", conversation["id"])
        return True

    conversation_id = conversation["id"]
    logger.warning(
        "EMERGENCY OVERRIDE on conversation %s — replying and escalating despite standing down",
        conversation_id,
    )

    agent_id, rule = await assignment_service.resolve_agent(
        intent="dispute_assault",
        matched_employer_id=conversation.get("matched_employer_id"),
    )
    ticket = await ticket_service.create(
        conversation=conversation,
        service_type="dispute_assault",
        captured_info=ticket_service.structure_captured(
            {
                "contact_type": conversation.get("contact_type"),
                "whatsapp_number": conversation.get("customer_number"),
                "whatsapp_name": conversation.get("customer_name"),
                "client_message": text[:2000],
                "bot_note": "Raised by the out-of-hours safety override; the thread was with a human.",
            },
            detail_keys=set(),
        ),
        assigned_agent_id=agent_id,
        assignment_rule=rule,
        description=ticket_service.initial_description(
            "dispute_assault",
            conversation.get("contact_type"),
            {"client_message": text},
        ),
    )
    await handover_service._log(
        conversation_id,
        handover_service.BOT_TO_HUMAN,
        handover_service.REASON_DISPUTE,
        agent_profile_id=agent_id,
        ticket_id=(ticket or {}).get("id"),
    )

    try:
        await message_service.send_bot_reply(conversation, ASSAULT_FALLBACK_REPLY)
    except WhapiError:
        logger.exception("Could not deliver the emergency reply on conversation %s", conversation_id)
    return True


# Someone checking whether anyone is on the other end. blocked_topic_responder
# has its own copy of this for the case where the bot is still running the
# thread; this one covers the case where it has stood itself down, which is the
# one that produced silence live.
#
# Chasing a reply counts. "when can i expect your reply?" is the same person
# asking the same thing as "are you there" — it arrived in the same unanswered
# run live — and the alternative for both is nothing at all until the 72-hour
# net expires.
_DIRECT_ADDRESS = re.compile(
    r"^\W*(hello+|hi+|hey+|you\s+there|are\s+you\s+(there|alive|ok)|anyone|any\s?one\s+there|"
    r"bot|is\s+(anyone|someone)\s+there)\W*$|\bare\s+you\s+there\b|\bhello+\s*\?+|^\W*\?+\W*$"
    r"|\bany\s+(update|news|reply|response)\b|\bwhen\s+(can|will|do)\s+(i|you)\b"
    r"|\bhow\s+long\s+(will|does|do)\b|\bstill\s+waiting\b|\bwaiting\s+for\s+(your|a)\s+(reply|response)\b",
    re.IGNORECASE,
)

STILL_HERE_REPLY = (
    "I'm here! This is with a live agent and they'll connect with you shortly. "
    "In the meantime, is there anything else I can help you with?"
)


async def acknowledge_direct_address(conversation: dict[str, Any], text: str, phone: str) -> bool:
    """Answer "are you there?" on a thread the bot has stood itself down on.

    A bot-initiated handover sets bot_status=human_active with no agent message
    behind it, so maybe_return_to_bot() falls through to the 72-hour safety net
    and every message until then is dropped without a word. Live, that was
    "so please find the suitable candidates for me", "when can i expect your
    reply?" and "??" in a row, then "Are you there", "Hello", "Hello", "Hi" on
    the other number — eight unanswered messages across two conversations in one
    test. Being ignored while asking whether anyone is there is the worst thing
    the bot can do, and it is worse precisely because the client was in the
    middle of a conversation that had been going well.

    Deliberately narrow. It fires only when a REAL agent has never messaged the
    thread — an agent mid-conversation owns it and must not be talked over — and
    only once, because a bot repeating "I am here" at someone who is waiting is
    its own kind of insult. Everything else stays silent exactly as before, and
    nothing here takes the conversation back: bot_status is left alone.

    Locked per-conversation like process_batch(): live, "??" and "Are you
    there" arrived close enough together that both calls read history before
    either reply was stored, and both passed the "haven't said this yet"
    check — the client got the same "I am here" line twice in a row.
    """
    if not _DIRECT_ADDRESS.search((text or "").strip()):
        return False

    conversation_id = conversation["id"]
    if await message_service.last_agent_message_at(conversation_id) is not None:
        return False  # a human is on this thread — theirs to answer

    async with _conversation_lock(phone):
        history = await message_service.get_history(conversation_id)
        if any(
            near_duplicate(STILL_HERE_REPLY, line, threshold=0.7)
            for line in recent_bot_lines(message_service.format_history(history), count=3)
        ):
            logger.info(
                "Conversation %s: already told them we are here — staying quiet", conversation_id
            )
            return False

        logger.info(
            "Conversation %s: client asking if anyone is there during a bot standdown — answering once",
            conversation_id,
        )
        try:
            await message_service.send_bot_reply(conversation, STILL_HERE_REPLY)
        except WhapiError:
            logger.exception("Could not deliver the standdown acknowledgement on %s", conversation_id)
            return False
        return True


async def may_engage(phone: str, conversation: dict[str, Any] | None) -> tuple[bool, str]:
    """Decide whether this conversation is the bot's to answer.

    The portal has been running on this number for months, so most existing
    threads are live human conversations. Engaging them would put the bot in the
    middle of an agent's client relationship.
    """
    if settings.gate_enabled and phone not in settings.allowed_numbers:
        # Absolute: never message a number that is not being tested, not even
        # for an emergency.
        return False, ALLOWLIST_BLOCK

    if INTERNAL_NUMBERS_SILENT and await internal_contacts.is_internal(phone):
        return False, INTERNAL_BLOCK

    if conversation is None:
        return True, "new conversation"

    if (conversation.get("bot_status") or "") == conversation_service.BOT_ACTIVE:
        return True, "already a bot conversation"

    if (conversation.get("bot_status") or "") == conversation_service.HUMAN_ACTIVE:
        # The bot stood ITSELF down on this thread, so the resume clock is ours:
        # maybe_return_to_bot() below applies agent_pause_minutes (10) and hands
        # the conversation back once the agent has been quiet that long.
        #
        # This used to fall through to the agent_grace_hours check underneath,
        # which sees the agent's message and stands the bot down for 24 hours —
        # so the 10-minute resume was unreachable and every human reply silenced
        # the bot for the rest of the day. The grace window is for threads the
        # bot was never on (below), where the portal owns the conversation and
        # there is no pause of ours to expire.
        return True, "bot-managed standdown — the agent-pause rules decide"

    if settings.agent_grace_hours > 0:
        last_agent = await message_service.last_agent_message_at(conversation["id"])
        if last_agent is not None:
            # Clamp: the database clock can run marginally ahead of ours, which
            # would otherwise report a negative age for a message just written.
            age = max(datetime.now(tz=timezone.utc) - last_agent, timedelta(0))
            if age < timedelta(hours=settings.agent_grace_hours):
                minutes = age.total_seconds() / 60
                return False, f"an agent replied {minutes:.0f} min ago"

    return True, "no recent agent activity"


def _parse_timestamp(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def _is_paused_for_agent(conversation: dict[str, Any]) -> bool:
    """Is a human mid-conversation on this thread right now?

    A named predicate rather than an expression because the thing it replaced
    was subtly wrong and unreadable at the call site: `not bot_should_reply()`,
    which is ALSO true for bot_status "none". See the call site for what that
    cost. The two are deliberately different questions now:

        bot_should_reply()      may the bot send on this row AS IT STANDS
        _is_paused_for_agent()  is a human on it, so leave it alone

    "none" answers False to both - the bot may not send yet, and nobody is on
    the thread, so it is a row to claim (get_or_create promotes it).
    """
    return (
        conversation.get("bot_status") or conversation_service.BOT_NONE
    ) == conversation_service.HUMAN_ACTIVE


async def last_human_activity_at(conversation_id: int) -> datetime | None:
    """The later of the last human message on the chat and the last takeover.

    A takeover with no agent message to measure from (a quoted staff message)
    starts the pause too, from when it happened. None when neither exists.
    """
    last_agent = await message_service.last_agent_message_at(conversation_id)
    if not HUMAN_IDLE_GATE:
        return last_agent
    takeover_at = await handover_service.latest_takeover_at(conversation_id)
    if takeover_at is not None and (last_agent is None or takeover_at > last_agent):
        return takeover_at
    return last_agent


async def maybe_return_to_bot(conversation: dict[str, Any]) -> dict[str, Any]:
    """Hand a conversation back to the bot once the pause that silenced it is over.

    bot_status = human_active now has exactly two causes, and each gets its
    own recovery:

    1. A real agent message (agent_took_over). last_agent_message_at() finds
       a timestamp, and the bot resumes on its own after
       AGENT_PAUSE_MINUTES of no further agent message — it does not wait for
       anyone to mark anything resolved. An explicit resolve (status ->
       closed/resolved in the portal) still short-circuits this immediately.
    2. The bot failing outright, with no agent ever involved
       (_fail_over_to_human). last_agent_message_at() finds nothing, so this
       falls back to the long HUMAN_ACTIVE_TIMEOUT_HOURS safety net, measured
       from the bot's own last reply.

    Either way this only flips bot_status; it does not itself decide whether
    to answer whatever triggered this call, and it never marks a message
    "already handled" — the next thing that happens is that same inbound
    message being processed normally, once (see handle_inbound). Nothing here
    proactively sends anything on a timer.
    """
    if (conversation.get("bot_status") or "") != conversation_service.HUMAN_ACTIVE:
        return conversation

    conversation_id = conversation["id"]

    if (conversation.get("status") or "").lower() in conversation_service.CLOSED_STATUSES:
        logger.info("Conversation %s was resolved by an agent — returning it to the bot", conversation_id)
        await handover_service.back_to_bot(conversation, reason=handover_service.REASON_AGENT_RESOLVED)
        return await conversation_service.get_by_id(conversation_id) or conversation

    last_agent = await last_human_activity_at(conversation_id)
    if last_agent is not None:
        if HUMAN_IDLE_GATE:
            # The agent closing a ticket on this chat after the last human
            # message ends the pause at once, even with other tickets open.
            closed_at = await ticket_service.latest_closed_at(conversation_id)
            if closed_at is not None and closed_at >= last_agent:
                logger.info(
                    "Conversation %s: a ticket was closed after the last human message — resuming the bot",
                    conversation_id,
                )
                await handover_service.resume_from_pause(
                    conversation, reason=handover_service.REASON_AGENT_RESOLVED
                )
                return await conversation_service.get_by_id(conversation_id) or conversation
        minutes = settings.human_idle_minutes if HUMAN_IDLE_GATE else settings.agent_pause_minutes
        if minutes <= 0:
            return conversation  # auto-resume disabled — permanent until explicitly resolved
        idle = max(datetime.now(tz=timezone.utc) - last_agent, timedelta(0))
        pause = timedelta(minutes=minutes)
        if idle >= pause:
            logger.info(
                "Conversation %s: agent quiet for %.0f min — resuming the bot",
                conversation_id,
                idle.total_seconds() / 60,
            )
            await handover_service.resume_from_pause(conversation)
            return await conversation_service.get_by_id(conversation_id) or conversation
        return conversation

    # No stored evidence of a real agent ever replying on this thread. That
    # covers two cases that look identical from here: a bot crash
    # (REASON_CONFUSED) and an outbound event agent_took_over() silenced the
    # bot for but that had nothing storable — a reaction, a delete notice —
    # see has_message_content(). Conversation 3766 was exactly the second case:
    # the handover log said "agent replied directly", but there was no
    # message row to ever measure an idle time against, so this fell through
    # to the old 72h "unknown cause" branch and stayed stuck for most of a
    # day. Neither case has anything to lose by retrying soon, so both get
    # the short bot_failure_timeout_minutes timer. human_active_timeout_hours
    # only still applies if that fast timer is disabled (set to 0) — it is
    # not a second, slower attempt on top of it.
    reference = _parse_timestamp(conversation.get("last_bot_reply_at")) or _parse_timestamp(
        conversation.get("updated_at")
    )
    if reference is None:
        return conversation
    idle = max(datetime.now(tz=timezone.utc) - reference, timedelta(0))

    if settings.bot_failure_timeout_minutes > 0:
        if idle < timedelta(minutes=settings.bot_failure_timeout_minutes):
            return conversation
        logger.info(
            "Conversation %s: no evidence of a real agent reply, idle %.0f min — retrying",
            conversation_id,
            idle.total_seconds() / 60,
        )
    elif settings.human_active_timeout_hours > 0 and idle >= timedelta(hours=settings.human_active_timeout_hours):
        logger.info(
            "Conversation %s idle with no agent ever involved, for %.0fh — returning it to the bot",
            conversation_id,
            idle.total_seconds() / 3600,
        )
    else:
        return conversation  # both timers disabled or not yet elapsed — stay put

    latest_reason = await handover_service.latest_bot_to_human_reason(conversation_id)
    reason = (
        handover_service.REASON_BOT_FAILURE_TIMEOUT
        if latest_reason in (handover_service.REASON_CONFUSED, handover_service.REASON_BOT_ERROR)
        else handover_service.REASON_AGENT_IDLE
    )
    # Fresh thread, not resume_from_pause(): a crash may have left the
    # langgraph checkpoint mid-turn in whatever state produced the exception,
    # and replaying that is worse than starting clean.
    await handover_service.back_to_bot(conversation, reason=reason)
    return await conversation_service.get_by_id(conversation_id) or conversation


async def _human_conversation(conversation: dict[str, Any], message: IncomingMessage) -> bool:
    """True when this inbound message belongs to a conversation with a person.

    2026-10-23 (the bot answering inside a staff conversation): a client
    quoting a staff member's message is replying to that person, and a ticket
    an agent has picked up means an agent is on the thread. Either way the bot
    keeps out - the portal stores the message from its own webhook - and a
    report of harm still gets the safety reply.
    """
    conversation_id = conversation["id"]
    why = ""
    quoted = message.quoted_id if QUOTED_HUMAN_REPLY_PAUSES else None
    if quoted:
        origin = await message_service.quoted_message_origin(quoted)
        if origin in ("agent", "unknown"):
            why = f"the client quoted a message the bot did not send ({origin})"
            await handover_service.agent_took_over(conversation)
    if not why and TICKET_PICKUP_PAUSES and await ticket_service.picked_up_recently(
        conversation_id,
        (settings.human_idle_minutes if HUMAN_IDLE_GATE else settings.agent_pause_minutes) / 60,
    ):
        why = "a live agent has picked up a ticket on this thread"
    if not why:
        return False
    logger.info("Conversation %s: %s - bot staying quiet", conversation_id, why)
    if not await emergency_override(conversation, message.text_for_llm):
        await acknowledge_direct_address(conversation, message.text_for_llm, message.customer_number)
    return True


async def handle_inbound(message: IncomingMessage) -> None:
    """Store an incoming client message and queue it for the bot."""
    if _already_processed(message.whapi_message_id):
        # Batch E item 8: a drop is never silent at INFO (parser.INBOUND_RECEIPT_LOG).
        (logger.info if INBOUND_RECEIPT_LOG else logger.debug)(
            "Replayed webhook for %s — ignoring", message.whapi_message_id
        )
        return

    # A reaction, a delete notice or another protocol event is not a message
    # the client sent, and it must not cost them a turn. `text_for_llm` falls
    # back to "[<type> message]" when there is no body, so one of these reaches
    # the graph looking like something they typed - and the collector, finding
    # nothing answered, asks its next question again in different words. Live
    # 2026-09-22: the client deleted a message and was asked about pets twice,
    # a minute apart. Checked FIRST, so a protocol event is not stored, not
    # read-receipted, not debounced and never engages the bot at all.
    if not message_service.has_message_content(message):
        if INBOUND_RECEIPT_LOG:
            logger.info(
                "Ignoring contentless inbound event %s (type=%s) — not a client message",
                message.whapi_message_id,
                message.message_type,
            )
        else:
            logger.debug(
                "Ignoring contentless inbound event on %s (type=%s) — not a client message",
                message.customer_number,
                message.message_type,
            )
        return

    phone = message.customer_number
    existing = await conversation_service.get_by_phone(phone)
    engage, reason = await may_engage(phone, existing)

    # Transcribe before anything reads the text — including the safety override
    # below, which is exactly the path a distressed client is most likely to
    # send a voice note down. Skipped for allowlist-blocked numbers, where the
    # bot touches nothing at all.
    if reason not in (ALLOWLIST_BLOCK, INTERNAL_BLOCK) and transcription_service.is_speech(message):
        message.transcript = await transcription_service.transcribe(message)

    if not engage:
        # Touch nothing at all. The portal owns these conversations and is
        # already storing the message from its own webhook.
        logger.info("Bot standing down on %s: %s", phone, reason)
        # ...unless someone is reporting harm. Silence is not an option there.
        if reason not in (ALLOWLIST_BLOCK, INTERNAL_BLOCK) and existing is not None:
            if await emergency_override(existing, message.text_for_llm):
                return
            await acknowledge_direct_address(existing, message.text_for_llm, phone)
        return

    if existing is not None and await _human_conversation(existing, message):
        return

    if existing is not None:
        existing = await maybe_return_to_bot(existing)
        # Only a PAUSE silences the bot here, and the distinction cost a live
        # tester a morning (2026-09-14). The test used to be
        # `not bot_should_reply(existing)`, which is true for bot_status
        # "none" as well - and "none" is what the PORTAL writes when it
        # creates the row, which it does for a brand-new client because its
        # webhook usually wins the race with ours. So the row sat at "none",
        # this branch returned before get_or_create() could promote it to
        # bot_active, and the bot stood down on that number FOREVER: every
        # later message found the same "none" and took the same branch.
        # +917999600865 messaged three times in two minutes and got nothing.
        #
        # The two gates disagreed, which is the bug. may_engage() has already
        # decided this conversation is the bot's - allowlist passed, and no
        # agent has replied inside the grace window - so a row nobody has
        # claimed is one to take. A row an agent IS on is human_active, and
        # that is what this stands down for. It is also why the earlier
        # testers looked fine: reset_conversation.py leaves a thread at
        # bot_active, so every number that had ever been reset skipped this.
        if _is_paused_for_agent(existing):
            # Still inside the pause — the agent is mid-conversation. Touch
            # nothing (the portal owns the thread and is storing the message
            # from its own webhook), but never stay silent on a report of harm.
            logger.info(
                "Conversation %s still with a human — bot quiet until the pause "
                "(%s) is over",
                existing["id"],
                f"{settings.human_idle_minutes} min idle or a closed ticket" if HUMAN_IDLE_GATE
                else f"{settings.agent_pause_minutes} min",
            )
            if not await emergency_override(existing, message.text_for_llm):
                await acknowledge_direct_address(existing, message.text_for_llm, phone)
            return

    conversation, is_new = await conversation_service.get_or_create(
        phone, message.customer_name, engage=True
    )
    conversation_id = conversation["id"]

    await message_service.store_incoming(conversation_id, message)
    await conversation_service.touch_inbound(conversation_id, message.text_for_llm)

    # The blue tick — scheduled a human-length pause out, not fired instantly
    # (see _schedule_read_receipt) and not tied to when the reply itself goes
    # out. A parked topic, the debounce window and a busy conversation lock
    # can all legitimately delay the reply by real seconds; without a read
    # receipt in that gap the client's only signal is silence, which reads as
    # being ignored.
    _schedule_read_receipt(message.whapi_message_id)

    if _should_identify(conversation, is_new):
        conversation = await identify_contact(conversation)

    if not conversation_service.bot_should_reply(conversation):
        logger.info(
            "Conversation %s is with a human (bot_status=%s) — bot staying quiet",
            conversation_id,
            conversation.get("bot_status"),
        )
        await acknowledge_direct_address(conversation, message.text_for_llm, phone)
        return

    timing.mark_received(message.whapi_message_id)
    # "typing..." from now until the reply (app/whapi/typing.py). Off the
    # message path: it reads two things to decide, and the message must not
    # wait on a cosmetic.
    if typing_indicator.enabled():
        _spawn(typing_indicator.start(
            phone, conversation_id, message.text_for_llm, message.whapi_message_id
        ))
    await debouncer.add(message)


# Conversations stood down by a given outbound body, so a stand-down can be
# reversed if that body turns out to be a broadcast.
#
# is_auto_reply is retrospective - it counts the conversations that ALREADY
# hold this message - so the first copies of a brand-new broadcast are, by
# construction, indistinguishable from an agent typing. Live, 2026-09-08: the
# agency sent a number-migration notice to about fifty clients, and the bot
# went silent on a conversation it reached early; the client's next message
# ("hi i want to renew my helper passport") got nothing back, and without this
# it would have stayed that way until the 72-hour safety net.
#
# Keyed on the raw body and bounded: only the last few distinct bodies are
# kept, which is all a broadcast needs.
_SILENCED_BY_BODY: "OrderedDict[str, set[Any]]" = OrderedDict()
_SILENCED_BODIES_KEPT = 8


def _remember_standdown(body: str | None, conversation_id: Any) -> None:
    key = (body or "").strip()
    if not key:
        return
    _SILENCED_BY_BODY.setdefault(key, set()).add(conversation_id)
    _SILENCED_BY_BODY.move_to_end(key)
    while len(_SILENCED_BY_BODY) > _SILENCED_BODIES_KEPT:
        _SILENCED_BY_BODY.popitem(last=False)


async def _undo_broadcast_standdowns(body: str | None) -> None:
    """Re-enable the bot on conversations this same broadcast already silenced."""
    stranded = _SILENCED_BY_BODY.pop((body or "").strip(), set())
    for conversation_id in stranded:
        try:
            await handover_service.undo_agent_takeover(
                conversation_id, "broadcast mistaken for an agent"
            )
        except Exception:  # noqa: BLE001 - one failure must not strand the rest
            logger.exception(
                "Could not re-enable the bot on conversation %s after a broadcast",
                conversation_id,
            )


async def handle_outbound(message: IncomingMessage) -> None:
    """An outbound message appeared on the number — ours, or a human agent's."""
    if _already_processed(message.whapi_message_id):
        return

    if await message_service.was_sent_by_bot(message.whapi_message_id):
        return  # our own send, echoed back by Whapi

    conversation = await conversation_service.get_by_phone(message.customer_number)
    if conversation is None:
        # An agent opened the conversation from the WhatsApp Business app.
        # engage=False: an outbound message is never a reason for the bot to
        # start answering a number it would otherwise leave alone.
        conversation, _ = await conversation_service.get_or_create(
            message.customer_number, engage=False
        )
        conversation = await identify_contact(conversation)

    # ...and neither are our OWN words, whatever id they come back under.
    #
    # Live 2026-09-18, conversation 3766: a send that Whapi delivered without
    # returning a usable response was retried, so the same reply went out
    # twice under two different ids. Only the second id reached
    # `mark_sent_by_bot`, so when the FIRST copy was echoed back here it was
    # stored as `sent_by='agent'` and the bot stood down - on a thread where
    # no human had said anything. The client's next message got no reply at
    # all, and the conversation was still `human_active` days later.
    #
    # The retry that produced it is gone (whapi.client._post), so this is the
    # second lock rather than the only one - and it is the one that holds if
    # any other route ever produces a copy of our own reply, because the
    # failure it prevents is not a duplicate message, it is permanent silence.
    if message_service.echoes_our_own_send(message.customer_number, message.body):
        # A send that timed out is waiting on this to know it was delivered.
        message_service.note_echo(message.customer_number, message.body)
        message_service.mark_sent_by_bot(message.whapi_message_id)
        await message_service.store_own_echo(conversation["id"], message)
        logger.warning(
            "Conversation %s: outbound message %s repeats a reply we just sent - "
            "recording it as ours rather than standing down for an agent",
            conversation["id"],
            message.whapi_message_id,
        )
        return

    # The WhatsApp Business app's own greeting/away messages are not an agent.
    # Treating them as one would silence the bot on every new conversation.
    if await message_service.is_auto_reply(message.body, conversation["id"]):
        await message_service.store_auto_reply(conversation["id"], message)
        logger.info(
            "Ignoring WhatsApp Business auto-reply on conversation %s", conversation["id"]
        )
        # Earlier copies of this same broadcast arrived BEFORE we had enough
        # evidence to recognise it, and each of those stood the bot down on a
        # real client. Now that we know what it is, put them back.
        await _undo_broadcast_standdowns(message.body)
        return

    # A reaction, a delete notice or some other protocol event is not a human
    # replying — see has_message_content(). Silencing the bot on one of these
    # leaves last_agent_message_at() with nothing to ever find, which is
    # exactly what happened to conversation 3766: stuck in human_active with
    # no stored message to measure an idle time against, so recovery fell
    # through to the 72h unknown-cause safety net instead of the 10-minute
    # agent pause it should have gotten if a real reply had been sent.
    if not message_service.has_message_content(message):
        logger.debug(
            "Ignoring contentless outbound event on conversation %s (type=%s) — not an agent reply",
            conversation["id"],
            message.message_type,
        )
        return

    try:
        await message_service.store_agent_reply(conversation["id"], message)
        await conversation_service.touch_outbound(
            conversation["id"], message.text_for_llm, is_bot=False
        )
    except Exception:  # noqa: BLE001 - standing down matters more than the row
        logger.exception(
            "Could not store agent message on conversation %s — silencing the bot anyway",
            conversation["id"],
        )

    # Agent detector: a human is on the thread, so the bot stands down and any
    # half-buffered client messages are dropped.
    await debouncer.flush_now(message.customer_number)
    await typing_indicator.stop(message.customer_number, clear=True)
    await handover_service.agent_took_over(conversation)
    _remember_standdown(message.body, conversation["id"])


# Unknown contacts are looked up again periodically rather than once, so a
# number that is added to employers/candidates/profiles later is recognised on
# the client's next message. Without this a conversation stamped 'unknown' on
# its first message stayed unknown permanently — 'unknown' is truthy, so the
# "have we identified this yet" test never fired again.
_IDENTIFY_RETRY_SECONDS = 900
_IDENTIFIED_AT: "OrderedDict[str, float]" = OrderedDict()
_IDENTIFIED_MAX = 5000


def _retry_due(phone: str) -> bool:
    """Throttle, so a burst of messages does not repeat the lookup each time."""
    now = time.monotonic()
    last = _IDENTIFIED_AT.get(phone)
    if last is not None and now - last < _IDENTIFY_RETRY_SECONDS:
        return False
    _IDENTIFIED_AT[phone] = now
    while len(_IDENTIFIED_AT) > _IDENTIFIED_MAX:
        _IDENTIFIED_AT.popitem(last=False)
    return True


def _should_identify(conversation: dict[str, Any], is_new: bool) -> bool:
    contact_type = (conversation.get("contact_type") or "").strip()
    if is_new or not contact_type:
        return True

    # Two ways the stored identity goes stale: the number was never matched to
    # anything, or it matched an employer who had no case open at the time and
    # has one now.
    stale = contact_type == contact_service.UNKNOWN or (
        contact_type == contact_service.EMPLOYER and not conversation.get("matched_case_id")
    )
    if not stale:
        return False
    return _retry_due(conversation.get("customer_number") or "")


async def identify_contact(conversation: dict[str, Any]) -> dict[str, Any]:
    """Resolve the phone number against the platform tables and persist it."""
    identity = await contact_service.identify(conversation["customer_number"])
    patch = {
        key: identity[key]
        for key in (
            "contact_type",
            "matched_employer_id",
            "matched_candidate_id",
            "matched_supplier_id",
            "matched_case_id",
        )
        if identity.get(key) is not None
    }
    if identity.get("display_name") and not conversation.get("customer_name"):
        patch["customer_name"] = identity["display_name"]

    # salesperson_profile_id is not a conversation column — the assignment
    # service reads it straight off the employer row when a handover happens.
    return await conversation_service.update(conversation["id"], **patch) or conversation


def _conversation_lock(phone: str) -> asyncio.Lock:
    return _LOCKS.setdefault(phone, asyncio.Lock())


async def process_batch(phone: str, messages: list[IncomingMessage]) -> None:
    """Run one debounced batch of client messages through the graph.

    Serialised per conversation. A turn takes several seconds end to end, and
    without the lock a message arriving mid-turn starts a second graph run on
    the same thread: the client gets two replies and, when both runs complete
    collection, two tickets are raised for one lead.
    """
    lock = _conversation_lock(phone)

    if lock.locked():
        # A turn is already running for this client. Give these messages to it
        # rather than queueing a second turn behind it — three messages typed as
        # one thought should produce one reply, not three.
        await debouncer.requeue(phone, messages)
        logger.info("Conversation busy — folded %d message(s) into the running turn", len(messages))
        return

    async with lock:
        try:
            pending = _dedupe(messages + await debouncer.drain(phone))
            # A message that genuinely arrives after the reply is a new turn, so
            # keep going until nothing is left. Bounded in case of a message storm.
            #
            # allow_hold lets a pass drop its reply when the client is still typing,
            # so the next one answers everything together. The LAST pass is never
            # allowed to: otherwise a client who keeps typing through all five gets
            # silence, which is worse than a reply that is one message behind.
            for attempt in range(_MAX_PASSES):
                if not pending:
                    break
                # One timing line per pass that reaches the graph (app/timing.py).
                with timing.turn(None):
                    await _process_locked(
                        phone, pending, allow_hold=attempt < _MAX_PASSES - 1
                    )
                pending = _dedupe(await debouncer.drain(phone))
        finally:
            # However the batch ended - a reply sent, nothing to say, taken over,
            # an error - "typing..." must not outlive it. A no-op after a reply,
            # which already stopped it.
            await typing_indicator.stop(phone, clear=True)


def _dedupe(messages: list[IncomingMessage]) -> list[IncomingMessage]:
    """Unique messages in the order the client actually sent them.

    Sorted by timestamp rather than trusting list order: batches are stitched
    together from the flush, the buffer and anything requeued mid-turn, so
    insertion order does not reflect what the client typed first.
    """
    seen: set[str] = set()
    unique = []
    for message in messages:
        if message.whapi_message_id in seen:
            continue
        seen.add(message.whapi_message_id)
        unique.append(message)
    return sorted(unique, key=lambda m: m.timestamp)


def merge_known_helpers(helpers: list[dict[str, str]], limit: int = 3) -> list[dict[str, str]]:
    """One entry per helper name, in the order given, with details merged from
    every entry for that name - an earlier entry's nationality fills a later
    one's gap. Live (3766, 2026-10-08) Choral's newest ticket was a work permit
    renewal, which never asks her nationality, and keeping that entry alone hid
    the "Filipino" her direct-hire ticket carried."""
    merged: list[dict[str, str]] = []
    by_name: dict[str, dict[str, str]] = {}
    for helper in helpers:
        key = str(helper.get("helper_name") or "").strip().lower()
        if not key:
            continue
        if key not in by_name:
            by_name[key] = dict(helper)
            merged.append(by_name[key])
        else:
            for field, value in helper.items():
                by_name[key].setdefault(field, value)
    return merged[:limit]


def _predates_our_last_reply(
    conversation: dict[str, Any], messages: list[IncomingMessage]
) -> bool:
    """Whether the client sent all of this before they could have read our reply.

    A burst typed with pauses longer than the debounce window becomes two turns.
    The client typed all of it as one thought, so the second turn's messages are
    not an answer to the question the first turn just asked — they were written
    before it arrived. Generating the same question again is the visible result:
    live, the client got "When would you like the helper to start?" and, in the
    very next message, "What about start date — when do you need her to begin?"

    The repeat guard below lets questions through on purpose, because a repeated
    question usually means the client has not answered it yet and going quiet
    would strand the flow. That reasoning holds only when they have SEEN it.
    This is the test for whether they have.
    """
    sent_at = _parse_timestamp(conversation.get("last_bot_reply_at"))
    if sent_at is None or not messages:
        return False
    if sent_at.tzinfo is None:
        sent_at = sent_at.replace(tzinfo=timezone.utc)
    return all(m.timestamp <= sent_at for m in messages)


async def _process_locked(
    phone: str, messages: list[IncomingMessage], *, allow_hold: bool = True
) -> None:
    # Re-read after acquiring the lock: the previous batch may have handed over.
    conversation = await conversation_service.get_by_phone(phone)
    if conversation is None:
        logger.warning("No conversation for %s at processing time", phone)
        return

    if not conversation_service.bot_should_reply(conversation):
        logger.info("Conversation %s taken over — dropping batch", conversation["id"])
        return

    # Timing (app/timing.py): how long the client had been waiting when this
    # pass started - since their LAST message is the debounce, since their
    # FIRST is everything before the graph had even begun.
    timing.note("conversation_id", conversation["id"])
    received = timing.received_at([m.whapi_message_id for m in messages])
    if received:
        started_at = time.time()
        timing.note("debounce_ms", (started_at - max(received)) * 1000)
        timing.note("waited_before_start_ms", (started_at - min(received)) * 1000)
    timing.note("messages", len(messages))

    combined ="\n".join(m.text_for_llm for m in messages if m.text_for_llm).strip()
    if not combined:
        return
    combined = redact_nric(combined, context=f"conversation:{conversation['id']}")

    # A call just made to this client is read first, for at most 10 seconds.
    call_calls: list[dict[str, Any]] = []
    if settings.call_context_enabled:
        await call_context.catch_up(phone)
        call_calls = await call_context.recent_for_conversation(conversation["id"])

    # A transcribed voice note is text now, not an attachment — only files
    # nobody can read need a human to open them.
    media_items = [
        {
            "type": m.message_type,
            "filename": m.media_filename,
            "mime": m.media_mime,
            "caption": m.media_caption,
            "url": m.media_url,
        }
        for m in messages
        if m.has_media and not m.is_transcribed
    ]

    batch_ids = {m.whapi_message_id for m in messages}
    history = await message_service.get_history(conversation["id"], exclude_ids=batch_ids)

    thread_id = conversation.get("langgraph_thread_id") or conversation_service.new_thread_id(
        conversation["id"]
    )
    if not conversation.get("langgraph_thread_id"):
        await conversation_service.update(conversation["id"], langgraph_thread_id=thread_id)

    contact_type = conversation.get("contact_type") or ""
    employer_id = conversation.get("matched_employer_id")
    conversation_id = conversation["id"]

    async def _nothing(value: Any) -> Any:
        return value

    # Every read below is independent of the others, so they run at once. One
    # after another they were about a dozen round trips to Supabase on every
    # turn, before the graph could start (the agency asked for faster replies,
    # 2026-10-08; this was 3-6 s of each ~22 s reply).
    (
        recent_tickets,
        open_lead,
        prior_hires,
        placed_helper,
        placement_helpers,
        ticket_helpers,
        record_name,
        matched_cases,
        blocked_topics,
        completed_topics,
        candidate_record,
    ) = await asyncio.gather(
        # Only employers get the "previous enquiry" line, so only look it up for them.
        ticket_service.recent_for_conversation(conversation_id, limit=3)
        if contact_type == "employer" else _nothing([]),
        # An open lead means we have qualified this number before: the collector
        # should not start the same questions again. Master records make it moot.
        lead_service.find_by_phone(phone)
        if not (employer_id or conversation.get("matched_candidate_id")) else _nothing(None),
        # Has this number hired through us before? Read per turn rather than
        # stored, for the same reason blocked_topics is: a placement created in
        # the portal this morning must count this afternoon. Only for a number
        # that matched an employer master record — nobody else can have a
        # placement — so the extra read costs an unknown caller nothing.
        contact_service.count_prior_hires(employer_id),
        # And WHICH helper, when our records leave no doubt (one live placement,
        # naming a candidate). Fills her name and nationality so an existing
        # client is not asked for details already on their own file — the
        # passport-renewal flow was opening with "May I know your helper's
        # name?" to someone we placed her with.
        contact_service.get_placed_helper(employer_id),
        # Every helper we know this client has - a live placement, or one they
        # named on an earlier ticket - so a helper service CONFIRMS her ("Is
        # this home leave for Yoyo, or another helper?") instead of asking for a
        # name we already hold. Agency, 2026-10-08.
        contact_service.get_placement_helpers(employer_id)
        if contact_type == "employer" else _nothing([]),
        ticket_service.helpers_on_conversation(conversation_id)
        if contact_type == "employer" else _nothing([]),
        # The name on their FILE, which is not the same as the name WhatsApp
        # reports - see contact.get_record_name. Per turn: a name added in the
        # portal this morning must count this afternoon.
        contact_service.get_record_name(employer_id),
        # The cases the portal holds for this contact, READ ONLY - see
        # contact.get_cases, which never writes to any case_* table. The phone
        # is passed as well because a lead converted before the employers row
        # carried a matchable number still names its case.
        contact_service.get_cases(employer_id, phone),
        # Topics a human is already working on this thread — read fresh every
        # turn (never persisted on the checkpoint) so a ticket closing anywhere
        # unblocks its topic on the very next message, with no extra sync step.
        ticket_service.open_topics_for_conversation(conversation_id),
        ticket_service.completed_topics_for_conversation(conversation_id),
        # Batch G G5/G6: a helper's own name and country on our file.
        contact_service.get_candidate_record(conversation.get("matched_candidate_id")),
    )

    # Placements first (a harder fact), then tickets newest first; three at
    # most, one entry per name with its details merged (merge_known_helpers).
    known_helpers = merge_known_helpers([*placement_helpers, *ticket_helpers])

    # How long since anything was said on this thread, so "welcome back" is
    # said after a real break and not ten minutes into a conversation. The
    # history excludes this batch, so its last row is the one before it.
    hours_since_last_message = None
    if history:
        try:
            last_at = datetime.fromisoformat(str(history[-1]["created_at"]).replace("Z", "+00:00"))
            hours_since_last_message = round((datetime.now(timezone.utc) - last_at).total_seconds() / 3600, 2)
        except (KeyError, TypeError, ValueError):
            hours_since_last_message = None

    # Dec 2026 FIX 5: how long ago Claire last introduced herself here, so a
    # later reply does not say "I'm Claire" again within 24 hours.
    claire_intro_hours = None
    if INTRO_ONCE_ENABLED and history:
        from app.graph.guards import introduces_claire

        for row in reversed(history):
            if row.get("direction") == "inbound" or not row.get("is_bot"):
                continue
            if introduces_claire(row.get("body") or ""):
                try:
                    said_at = datetime.fromisoformat(str(row["created_at"]).replace("Z", "+00:00"))
                    claire_intro_hours = round(
                        (datetime.now(timezone.utc) - said_at).total_seconds() / 3600, 2)
                except (KeyError, TypeError, ValueError):
                    claire_intro_hours = None
                break

    # When a human was last on this chat, so a question pending from before the
    # pause is not answered by the first message after it (run_turn).
    last_human_at = None
    if HUMAN_IDLE_GATE:
        try:
            when = await last_human_activity_at(conversation["id"])
            last_human_at = when.isoformat() if when else None
        except Exception:  # noqa: BLE001 - a failed read must not cost the turn
            logger.exception("Could not read the last human message on %s", conversation["id"])

    payload = {
        "conversation_id": conversation["id"],
        "last_human_at": last_human_at,
        "phone": phone,
        "customer_name": conversation.get("customer_name") or "",
        "thread_id": thread_id,
        "contact_type": conversation.get("contact_type") or "unknown",
        "matched_employer_id": conversation.get("matched_employer_id"),
        "matched_candidate_id": conversation.get("matched_candidate_id"),
        "matched_supplier_id": conversation.get("matched_supplier_id"),
        "matched_case_id": conversation.get("matched_case_id"),
        # Every case, not just the one id on the row: an employer accumulates
        # one per engagement over time, and the row holds a single column.
        "matched_cases": matched_cases,
        "prior_hires": prior_hires,
        "placed_helper": placed_helper,
        "known_helpers": known_helpers,
        "completed_topics": completed_topics,
        "hours_since_last_message": hours_since_last_message,
        "record_name": record_name or "",
        "candidate_record": candidate_record,
        "recent_tickets": recent_tickets,
        # Lead columns do not exist on wp_chat_conversations, so an open lead is
        # read per turn rather than stored on the row.
        "matched_lead_id": (open_lead or {}).get("id"),
        "matched_lead_number": (open_lead or {}).get("lead_number"),
        "lead_kind": (open_lead or {}).get("lead_kind"),
        # The row itself, so the collector can reuse what this number already
        # told us. Without it the prompt says "do not start their details
        # again" while the collector asks for all of them from scratch.
        "matched_lead": open_lead,
        "salesperson_profile_id": None,
        "blocked_topics": blocked_topics,
        "incoming_text": combined,
        "history_text": message_service.format_history(history),
        "media_items": media_items,
    }
    if call_calls:
        payload["call_context"] = call_calls
    if INTRO_ONCE_ENABLED:
        payload["claire_intro_hours"] = claire_intro_hours

    timing.phase("graph")
    try:
        result = await run_turn(thread_id, payload)
    except Exception as exc:  # noqa: BLE001 - a broken turn must not leave the client hanging
        logger.exception("Graph execution failed for conversation %s", conversation["id"])
        await _fail_over_to_human(conversation, f"unhandled exception in turn: {type(exc).__name__}")
        return
    timing.phase("send")

    reply = (result.get("reply") or "").strip()
    if not reply:
        # No exception, no dedup log, no WhapiError — every other silent path
        # above logs something before returning. This was the one gap: a node
        # could compute a reply and this branch would still fire with nothing
        # to show for it, and there was no way to tell which of those was
        # actually happening. Conversation 3766, salary_enquiry, 2026-08-14
        # ~07:51 UTC: blocked_topic_responder logged deciding on CHASE_REPLY,
        # but nothing was ever sent and nothing else logged — this line is
        # here so the next occurrence says exactly what the graph handed back.
        logger.info(
            "Conversation %s: graph returned no reply for this turn (intent=%s "
            "service=%s suppress_reply=%s needs_handover=%s) — nothing sent",
            conversation["id"],
            result.get("intent"),
            result.get("service_type"),
            result.get("suppress_reply"),
            result.get("needs_handover"),
        )
        return

    # Last line of defence against sending the same thing twice. Each node has
    # its own repetition check, but none of them can see the case that actually
    # produced it live: two messages typed seconds apart arrive as two turns
    # (the second is folded in mid-turn and processed on the next pass), both
    # retrieve the same records, and both generate the same answer. The client
    # got an identical salary quote at 3:53 and 3:54 and replied "Why you tell
    # me twice".
    #
    # Statements only. A repeated QUESTION is sent: the collector has its own
    # rewrite for that, and if it still comes out the same the client has not
    # answered it yet — going silent there strands the flow, which is worse than
    # asking twice.
    #
    # Gated on recency: this exists for messages typed seconds apart, not for
    # two different questions minutes apart that happen to share a KB
    # template. Without the gate, a same-shaped-different-figures answer
    # (a different nationality's salary range, a different service's fee
    # range) reads as "the same thing again" and gets dropped no matter how
    # long ago the similar-looking answer actually went out.
    last_reply_at = _parse_timestamp(conversation.get("last_bot_reply_at"))
    if last_reply_at and last_reply_at.tzinfo is None:
        last_reply_at = last_reply_at.replace(tzinfo=timezone.utc)
    replied_recently = (
        last_reply_at is not None
        and (datetime.now(timezone.utc) - last_reply_at).total_seconds()
        <= _REPEAT_GUARD_WINDOW_SECONDS
    )
    repeats_us = replied_recently and any(
        near_duplicate(reply, line) for line in recent_bot_lines(payload["history_text"], 2)
    )
    if (repeats_us and not result.get("reply_must_send")
            and ("?" not in reply or _predates_our_last_reply(conversation, messages))):
        logger.info(
            "Conversation %s: reply repeats our last message — not sending it again",
            conversation["id"],
        )
        return

    # The client kept typing while we were generating. This reply answers only
    # the first half of what they said, and the loop in process_batch is about
    # to run again with the rest — so sending it produces two replies to one
    # train of thought, the second repeating the first's question. Drop it and
    # let the next pass answer everything at once; nothing is lost, because the
    # messages this turn consumed are already in the transcript the next turn
    # reads. The graph has already run either way, so this suppresses a message,
    # not a ticket.
    #
    # Live, 2026-09-03: "Both" then "But I can only cook chinese" seconds apart
    # got "Are you currently in Singapore or still overseas?" immediately
    # followed by "That's okay, Chinese cooking is fine. Are you currently in
    # Singapore or still overseas?" — the same question twice in one minute.
    if allow_hold and not result.get("reply_must_send") and await debouncer.has_pending(phone):
        logger.info(
            "Conversation %s: client is still typing — holding this reply so the next "
            "pass answers all of it at once",
            conversation["id"],
        )
        return

    try:
        # 15 Nov change 5: empty unless a job seeker's closing turn set it.
        for line in result.get("lead_replies") or []:
            await message_service.send_bot_reply(conversation, line)
        await message_service.send_bot_reply(conversation, reply)
        for line in result.get("extra_replies") or []:
            await message_service.send_bot_reply(conversation, line)
    except WhapiError as exc:
        # ADLC: the event log sees a reply that did not reach the client (timeouts
        # included; a timeout whose echo arrived was delivered and never raises).
        monitor_events.record(monitor_events.SEND_FAILED, conversation_id=conversation["id"],
                              reason=f"reply not delivered: {type(exc).__name__}",
                              details={"error": type(exc).__name__, "chars": len(reply)})
        await _fail_over_to_human(conversation, f"reply not delivered: {type(exc).__name__}")
        return
    # The reply clears the indicator on the client's phone; stop refreshing it.
    await typing_indicator.stop(phone, clear=False)
    timing.note("sent", True)
    if call_calls:
        await call_context.mark_mentioned(call_calls, reply)
    if received:
        # The whole wait, from the client's first message to our reply leaving.
        timing.note("client_to_reply_ms", (time.time() - min(received)) * 1000)

    intent_patch = {
        "intent": result.get("intent"),
        "service_type": result.get("service_type"),
    }
    await conversation_service.update(
        conversation["id"], **{k: v for k, v in intent_patch.items() if v}
    )


async def _fail_over_to_human(conversation: dict[str, Any], reason_text: str = "") -> None:
    """If the bot cannot function, a human must pick the conversation up."""
    # ADLC: a bot_error is logged to cb_bot_events. record() returns at once; it
    # never delays the handover below.
    monitor_events.record(monitor_events.BOT_ERROR, conversation_id=conversation.get("id"),
                          reason=reason_text or "bot_error handover")
    try:
        await handover_service.to_human(
            conversation,
            reason=handover_service.REASON_CRASH,
            intent=conversation.get("intent"),
        )
    except Exception:  # noqa: BLE001
        logger.exception("Failover handover failed for conversation %s", conversation.get("id"))


# The smart debounce (2026-10-12). A client who has plainly finished - asked a
# question, written a full sentence, sent a voice note - waits
# DEBOUNCE_SHORT_SECONDS; a greeting, a fragment or bare media still waits
# DEBOUNCE_SECONDS for the rest of the thought. Measured before it: the full
# wait was 8 s of a ~22 s reply (2026-10-08), most of it on messages that were
# already complete.
_COMPLETE_MIN_WORDS = 6


def looks_complete(message: IncomingMessage) -> bool:
    if message.is_transcribed:
        return True
    text = (message.body or "").strip()
    if not text:
        return False  # media with no text: wait for the caption or the rest
    return text.rstrip().endswith("?") or len(text.split()) >= _COMPLETE_MIN_WORDS


# A reply that trails off is still being typed, even as an answer: "Filipino,"
# / "my mum and" / "yes but..." are the start of a longer thought.
_TRAILS_OFF = re.compile(r"(?:,|\b(?:and|or|but|also)|\u2026|\.\.\.)\s*$", re.IGNORECASE)


def answers_our_question(message: IncomingMessage) -> bool:
    """A reply to the question our last message asked (2026-10-12, Step 1c).

    The base rule gave the short wait to only 30% of the e2e client's messages,
    because an answer to our own question is usually short - "Filipino",
    "condo", "5 people" - and short reads as unfinished. When we have just
    asked something, a short reply IS the whole answer. Two exceptions keep the
    full wait: a bare greeting, and a reply that trails off (_TRAILS_OFF).
    Uses guards.answering_our_question, the graph's own test, on our last reply
    flattened to one line (the question usually closes a multi-line message).
    """
    if not settings.debounce_after_our_question:
        return False
    body = (message.body or "").strip()
    previous = message_service.last_bot_reply(message.customer_number)
    if not body or not previous or greeting_only(body) or _TRAILS_OFF.search(body):
        return False
    return answering_our_question("You: " + " ".join(previous.split()), body)


def debounce_delay(message: IncomingMessage) -> float:
    if settings.smart_debounce and (
        looks_complete(message) or answers_our_question(message)
    ):
        return settings.debounce_short_seconds
    return settings.debounce_seconds


# Tasks started and not awaited, kept so they are not garbage-collected mid-run.
_BACKGROUND: set = set()


def _spawn(coro) -> None:
    task = asyncio.create_task(coro)
    _BACKGROUND.add(task)
    task.add_done_callback(_BACKGROUND.discard)


debouncer = MessageDebouncer(settings.debounce_seconds, process_batch, debounce_delay)
