"""Message persistence and outbound sending.

Every message — inbound, bot reply, or a human agent's reply typed in the
WhatsApp Business app — lands in ``wp_chat_messages`` so the portal and the
bot share one transcript.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict
from datetime import datetime
from typing import Any

import httpx

from app import timing
from app.config import settings
from app.db.supabase import db
from app.services import conversation as conversation_service
from app.utils import digits_only, normalize_text, redact_nric
from app.whapi.client import WhapiError, whapi
from app.whapi.parser import IncomingMessage

logger = logging.getLogger(__name__)

TABLE = "wp_chat_messages"

# sent_by marker for the WhatsApp Business auto-reply. Stored so duplicate
# suppression and the portal see it, but never rendered into the LLM history
# and never counted as agent activity — see store_auto_reply/format_history.
AUTO_REPLY_SENDER = "whatsapp_auto"

# Whapi echoes our own sends back as `from_me` webhooks. The echo can arrive
# before the insert below has committed, so ids are also held in memory for a
# few minutes — otherwise the bot would mistake its own message for an agent.
_SENT_BY_BOT: "OrderedDict[str, float]" = OrderedDict()
_SENT_TTL_SECONDS = 600
_SENT_MAX = 2000


def mark_sent_by_bot(message_id: str | None) -> None:
    if not message_id:
        return
    now = time.monotonic()
    _SENT_BY_BOT[message_id] = now
    while len(_SENT_BY_BOT) > _SENT_MAX:
        _SENT_BY_BOT.popitem(last=False)
    expired = [key for key, stamp in _SENT_BY_BOT.items() if now - stamp > _SENT_TTL_SECONDS]
    for key in expired:
        _SENT_BY_BOT.pop(key, None)


def recently_sent_by_bot(message_id: str | None) -> bool:
    if not message_id:
        return False
    stamp = _SENT_BY_BOT.get(message_id)
    return stamp is not None and (time.monotonic() - stamp) <= _SENT_TTL_SECONDS


# What we SAID, as well as which ids we were given for saying it.
#
# The id cache above is the primary test and it has one blind spot, which cost
# a live conversation on 2026-09-18: a send that is delivered and whose
# RESPONSE is lost gets no id we ever see. Whapi still echoes that copy back
# as a from_me webhook carrying an id we have never heard of, and
# `handle_outbound` then has no way to tell it from a human agent typing - so
# the bot stood down on conversation 3766 and never spoke again. The retry
# that produced it is gone (see whapi.client._post), and this is the second
# lock on the same door: whatever the id says, a body we ourselves put on the
# wire seconds ago is ours.
#
# Keyed on the recipient as well as the text, so an identical line legitimately
# sent to two different clients cannot mask a real agent on one of them. Marked
# BEFORE the request goes out, because the echo can arrive before our own row
# is written - live, the duplicate was stored 1.9 seconds before the bot's own
# copy, so a check against the database alone would have found nothing.
#
# In-process, like every other guard in this file, so it inherits the
# one-worker-one-replica rule in section 3 of CLAUDE.md.
_SENT_BODIES: "OrderedDict[tuple[str, str], float]" = OrderedDict()
_SENT_BODY_TTL_SECONDS = 300
_SENT_BODIES_MAX = 500


def _body_key(phone: str | None, body: str | None) -> tuple[str, str]:
    return (digits_only(phone or ""), " ".join((body or "").split()).lower())


# The last reply we sent each number, newest last, for the smart debounce: an
# answer to a question we just asked is complete even when it is one word
# (webhook.debounce_delay). In memory, like the rest of this module's caches:
# after a restart nothing is remembered and the ordinary rule applies.
_LAST_BOT_REPLY: "OrderedDict[str, str]" = OrderedDict()
_LAST_BOT_REPLY_MAX = 2000


def remember_bot_reply(phone: str | None, body: str | None) -> None:
    key = digits_only(phone or "")
    if not key or not body:
        return
    _LAST_BOT_REPLY[key] = body
    _LAST_BOT_REPLY.move_to_end(key)
    while len(_LAST_BOT_REPLY) > _LAST_BOT_REPLY_MAX:
        _LAST_BOT_REPLY.popitem(last=False)


def last_bot_reply(phone: str | None) -> str:
    return _LAST_BOT_REPLY.get(digits_only(phone or ""), "")


def mark_body_sent_by_bot(phone: str | None, body: str | None) -> None:
    """Record what we are about to say, before we say it."""
    key = _body_key(phone, body)
    if not key[1]:
        return
    now = time.monotonic()
    _SENT_BODIES[key] = now
    while len(_SENT_BODIES) > _SENT_BODIES_MAX:
        _SENT_BODIES.popitem(last=False)
    for stale in [k for k, stamp in _SENT_BODIES.items() if now - stamp > _SENT_BODY_TTL_SECONDS]:
        _SENT_BODIES.pop(stale, None)


def echoes_our_own_send(phone: str | None, body: str | None) -> bool:
    """Is this outbound message a copy of something we just sent ourselves?"""
    stamp = _SENT_BODIES.get(_body_key(phone, body))
    return stamp is not None and (time.monotonic() - stamp) <= _SENT_BODY_TTL_SECONDS


async def store_own_echo(conversation_id: int, message: IncomingMessage) -> dict[str, Any] | None:
    """Persist a second copy of our own reply as OURS, not as an agent's.

    Recorded with ``is_bot = true`` for the reason `store_auto_reply` is: it is
    machine-generated, and a row saying `sent_by='agent'` is a human agent on
    the transcript who was never there. The client did see the message, so it
    belongs in the history the next turn reads.
    """
    return await _insert_ignoring_duplicates(
        {
            "conversation_id": conversation_id,
            "direction": "outbound",
            "from_number": digits_only(settings.whapi_sender_phone) or None,
            "to_number": digits_only(message.customer_number),
            "body": _storable_body(message),
            "whapi_message_id": message.whapi_message_id,
            "status": "sent",
            "sent_by": "bot",
            "is_bot": True,
        }
    )


async def exists(whapi_message_id: str) -> bool:
    row = await db.select_one(TABLE, "id", whapi_message_id=whapi_message_id)
    return row is not None


async def was_sent_by_bot(whapi_message_id: str) -> bool:
    """Did this outbound message come from us, or from a human agent's phone?"""
    if recently_sent_by_bot(whapi_message_id):
        return True
    row = await db.select_one(TABLE, "id, is_bot", whapi_message_id=whapi_message_id)
    return bool(row and row.get("is_bot"))


async def quoted_message_origin(whapi_message_id: str) -> str:
    """Who wrote a quoted message: "bot", "client", "agent" or "unknown".

    2026-10-23: a client quoting a STAFF message is talking to that person, so
    the bot keeps out (webhook.QUOTED_HUMAN_REPLY_PAUSES). Quoting the bot or
    their own earlier message is an ordinary turn.
    """
    if recently_sent_by_bot(whapi_message_id):
        return "bot"
    try:
        row = await db.select_one(TABLE, "id, is_bot, direction", whapi_message_id=whapi_message_id)
    except Exception:  # noqa: BLE001
        logger.exception("Could not read quoted message %s", whapi_message_id)
        return "unknown"
    if not row:
        return "unknown"
    if row.get("is_bot"):
        return "bot"
    return "client" if row.get("direction") == "inbound" else "agent"


def _storable_body(message: IncomingMessage) -> str | None:
    """Body that satisfies the portal's wp_chat_messages_has_content constraint.

    A media message with auto-download off arrives with no text and no link, and
    protocol/system events carry nothing at all — inserting either as a null body
    violates the constraint.

    A transcribed voice note stores its transcript, so the portal and the bot's
    own history read it as what the client actually said. The row is still
    marked ``media_type = 'voice'`` with the audio attached, so nobody mistakes
    it for something they typed.
    """
    if message.transcript:
        return message.transcript
    if message.body:
        return message.body
    if message.media_caption:
        return message.media_caption
    if message.has_media:
        return f"[{message.message_type}]"
    return None


async def store_incoming(conversation_id: int, message: IncomingMessage) -> dict[str, Any] | None:
    """Persist an inbound client message. Idempotent on whapi_message_id."""
    body = _storable_body(message)
    if body is None and not message.media_url:
        logger.debug(
            "Message %s has no content to store (type=%s)",
            message.whapi_message_id,
            message.message_type,
        )
        return None

    payload = {
        "conversation_id": conversation_id,
        "direction": "inbound",
        # Portal format: bare digits, matching how the portal writes these rows.
        "from_number": digits_only(message.customer_number),
        "to_number": digits_only(settings.whapi_sender_phone) or None,
        "body": body,
        "whapi_message_id": message.whapi_message_id,
        "status": "received",
        "is_bot": False,
        "media_path": message.media_url,
        "media_type": message.message_type if message.has_media else None,
        "media_mime": message.media_mime,
        "media_filename": message.media_filename,
        "media_caption": message.media_caption,
    }
    return await _insert_ignoring_duplicates(payload)


def has_message_content(message: IncomingMessage) -> bool:
    """Whether this event is an actual message, not a reaction/protocol event.

    Whapi's ``messages`` array is not limited to text and media: reactions,
    delete notices and other protocol events arrive the same way, with nothing
    ``_storable_body`` can persist.

    OUTBOUND, that mattered because one of them silenced conversation 3766 —
    the handover row said "agent replied directly", but wp_chat_messages had no
    matching outbound row at all, so last_agent_message_at() could never find
    it and the standdown had no idle time to measure against, ever.

    INBOUND, it was wired nowhere until 2026-09-22, and the cost is a whole
    extra TURN. `text_for_llm` falls back to "[<type> message]" when there is
    no body, so a delete notice reached the graph as though the client had
    typed those words: the collector read a message that answered nothing and
    asked its next question a second time. Live, one minute apart, and the
    agency saw both — "do you have any pets at home?" and then "Is there
    anything else living in the home, such as pets?" (`pets` has max_asks=2,
    so the machinery allowed the re-ask and only the wording changed). Their
    words: "'Anything else living in the home' is not an appropriate question".
    The same "wired into one path and never the other" shape as
    `quotes_hiring_package_cost` on 2026-09-10.

    Content, not a list of type names: a protocol event we have never seen is
    still one that carries nothing a person wrote. A voice note passes here on
    its media and is transcribed afterwards.

    The caller must check this BEFORE deciding anything about the thread —
    storage succeeding or failing is a separate question from whether there was
    anything to store.
    """
    return _storable_body(message) is not None or bool(message.media_url)


async def store_agent_reply(conversation_id: int, message: IncomingMessage) -> dict[str, Any] | None:
    """Persist an outbound message the bot did not send (a human agent typed it).

    Never raises: the caller uses this on the agent-detection path, and failing
    to store a row must not stop the bot from standing down.
    """
    if not has_message_content(message):
        return None
    payload = {
        "conversation_id": conversation_id,
        "direction": "outbound",
        "from_number": digits_only(settings.whapi_sender_phone) or None,
        "to_number": digits_only(message.customer_number),
        "body": _storable_body(message),
        "whapi_message_id": message.whapi_message_id,
        "status": "sent",
        "sent_by": "agent",
        "is_bot": False,
        "media_path": message.media_url,
        "media_type": message.message_type if message.has_media else None,
        "media_mime": message.media_mime,
        "media_filename": message.media_filename,
        "media_caption": message.media_caption,
    }
    return await _insert_ignoring_duplicates(payload)


async def store_auto_reply(conversation_id: int, message: IncomingMessage) -> dict[str, Any] | None:
    """Persist a WhatsApp Business greeting/away message.

    Recorded with ``is_bot = true`` because it is machine-generated, not a human
    agent: that keeps it out of ``last_agent_message_at`` so it cannot trip the
    agent grace window either.
    """
    return await _insert_ignoring_duplicates(
        {
            "conversation_id": conversation_id,
            "direction": "outbound",
            "from_number": settings.whapi_sender_phone or None,
            "to_number": message.customer_number,
            "body": message.body or None,
            "whapi_message_id": message.whapi_message_id,
            "status": "sent",
            "sent_by": AUTO_REPLY_SENDER,
            "is_bot": True,
        }
    )


# Verdicts for bodies already checked against the database.
# Only POSITIVE verdicts are remembered. A negative one is provisional and
# caching it is a live landmine: is_auto_reply counts how many conversations
# ALREADY hold this body, so the first copy of a brand-new broadcast sees zero
# and is a "no" - and pinning that means every one of the other forty-nine
# copies short-circuits to "no" as well, silencing the bot on every client the
# broadcast reaches until the 72-hour safety net. The cost of not caching a
# negative is one extra indexed lookup on a message that is usually a genuine
# agent reply, which happens once per conversation, not once per turn.
_AUTO_REPLY_VERDICTS: dict[str, bool] = {}

# Conversations this PROCESS has seen a given outbound body on. The database
# check is retrospective - it only counts what has already been stored - so on
# a fresh broadcast it lags by however many copies are in flight. Counting them
# here as they arrive closes that gap without waiting for the writes.
_OUTBOUND_BODY_SEEN: dict[str, set[Any]] = {}
# Templates are long; a genuine agent's "ok" or "noted" is not.
_AUTO_REPLY_MIN_CHARS = 60
# How many different clients must have received the identical text.
_AUTO_REPLY_MIN_CONVERSATIONS = 3

# Phrasing that only ever appears in a message written for everybody. The
# agency's number-migration notice on 2026-09-08 - "Dear Valued Customer ...
# Please save our new number ... Thank you for your continued trust and
# support" - went to about fifty clients and silenced the bot on the first
# conversation it reached, because the counting rules below need a second copy
# before they can tell a broadcast from an agent.
#
# These need no second copy. Every one is a register a person does not use when
# replying to one client they are already talking to: nobody writes "Dear
# Valued Customer" to Vaidik about his helper's passport. Kept to that test -
# "operating hours" is deliberately NOT here, because an agent answering "what
# time do you open" would say it.
#
# For a one-off announcement with none of these, put its exact text in
# WHATSAPP_AUTO_REPLY_TEXTS in .env ('||' separated) and it is matched outright.
_BROADCAST_MARKERS = (
    "dear valued customer",
    "dear valued clients",
    "dear customers",
    "please save our new number",
    "thank you for your continued trust",
    "we look forward to serving you through",
)

# ...and two is enough when we watched both arrive ourselves.
_AUTO_REPLY_MIN_IN_PROCESS = 2


async def is_auto_reply(body: str | None, conversation_id: Any = None) -> bool:
    """Whether an outbound message came from WhatsApp Business, not a person.

    The configured list catches known templates. Beyond that the test is
    structural: WhatsApp's greeting and away messages go out verbatim to every
    client, while a human writes something different each time. Anything long
    enough to be a template and seen word-for-word across several conversations
    is treated as automated.

    This matters because a missed auto-reply silences the bot on that thread —
    an away message outside office hours would otherwise take the bot down every
    evening, exactly when nobody is there to pick up.
    """
    normalised = normalize_text(body)
    if not normalised:
        return False
    if normalised in settings.auto_reply_texts:
        return True
    if len(normalised) < _AUTO_REPLY_MIN_CHARS:
        return False

    # An announcement says who it is for, and it is not one person.
    if any(marker in normalised for marker in _BROADCAST_MARKERS):
        _AUTO_REPLY_VERDICTS[normalised] = True
        logger.info(
            "Outbound message is addressed to everybody, not to this client - "
            "treating it as a broadcast, not an agent: %r",
            (body or "")[:80],
        )
        return True

    if _AUTO_REPLY_VERDICTS.get(normalised):
        return True

    # Same body, different conversations, seen by this process. Two is already
    # a broadcast: a human agent writing 60+ identical characters to two
    # different clients within one run does not happen.
    if conversation_id is not None:
        seen = _OUTBOUND_BODY_SEEN.setdefault(normalised, set())
        seen.add(conversation_id)
        if len(seen) >= _AUTO_REPLY_MIN_IN_PROCESS:
            _AUTO_REPLY_VERDICTS[normalised] = True
            logger.info(
                "Same message seen on %d conversations in this run - treating it as "
                "a broadcast, not an agent: %r",
                len(seen),
                (body or "")[:80],
            )
            return True

    try:
        result = await db.execute(
            db.table(TABLE)
            .select("conversation_id")
            .eq("direction", "outbound")
            .eq("body", body)
            .limit(50)
        )
        conversations = {row["conversation_id"] for row in (result.data or [])}
        verdict = len(conversations) >= _AUTO_REPLY_MIN_CONVERSATIONS
    except Exception:  # noqa: BLE001 - if in doubt, treat it as a human
        logger.exception("Auto-reply lookup failed")
        return False

    if verdict:
        _AUTO_REPLY_VERDICTS[normalised] = verdict
    if verdict:
        logger.info(
            "Treating a message sent to %d clients verbatim as a WhatsApp auto-reply: %r",
            len(conversations),
            (body or "")[:80],
        )
    return verdict


async def _insert_ignoring_duplicates(payload: dict[str, Any]) -> dict[str, Any] | None:
    try:
        return await db.insert(TABLE, payload)
    except Exception as exc:  # noqa: BLE001 - unique violation on replayed webhooks
        if "duplicate key" in str(exc).lower() or "23505" in str(exc):
            logger.debug("Message %s already stored", payload.get("whapi_message_id"))
            return None
        raise


# Step 1d: no Whapi typing_time while the typing indicator is on. False = the
# SHORT_SEND_TYPING / SEND_TYPING_SECONDS pause, as before.
SEND_WITHOUT_TYPING_TIME = True

# 18 Dec 2026, each False for the behaviour before it.
# Whapi holds the request open for typing_time before it answers, so a long hold eats
# into our 30 s read timeout. Every setting today gives at most 2 s (15 s in the client),
# and this cap keeps any future value well clear of the timeout.
TYPING_TIME_CAP = True
MAX_TYPING_SECONDS = 5
# The not-safe reply of 18 Dec failed with a ReadTimeout after 30 s and was not retried
# (correct: Whapi had the request, and a second POST is a second WhatsApp message), so
# the helper may never have had it and the chat went to a human. Now: wait up to
# ECHO_WAIT_SECONDS for Whapi's from_me echo of that text (handle_outbound ->
# note_echo). Echo seen = delivered, do nothing more; no echo = resend once.
RESEND_AFTER_NO_ECHO = True
ECHO_WAIT_SECONDS = 10.0
_ECHO_POLL_SECONDS = 0.25
_ECHOES: "OrderedDict[tuple[str, str], float]" = OrderedDict()
_ECHOES_MAX = 500


def note_echo(phone: str | None, body: str | None) -> None:
    """Whapi echoed a text we sent (handle_outbound)."""
    key = _body_key(phone, body)
    if not key[1]:
        return
    _ECHOES[key] = time.monotonic()
    _ECHOES.move_to_end(key)
    while len(_ECHOES) > _ECHOES_MAX:
        _ECHOES.popitem(last=False)


async def _echo_seen(phone: str, body: str, since: float, timeout: float) -> bool:
    key = _body_key(phone, body)
    deadline = time.monotonic() + timeout
    while True:
        stamp = _ECHOES.get(key)
        if stamp is not None and stamp >= since:
            return True
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(_ECHO_POLL_SECONDS)


def _timed_out_after_sending(exc: BaseException) -> bool:
    cause = exc.__cause__
    return isinstance(cause, httpx.ReadTimeout)


def typing_time_for(body: str) -> float:
    """How long Whapi shows "typing..." before it delivers (0 = the field is not sent)."""
    # Typing indicator scaled to the reply length keeps the thread human.
    # Capped at 2s rather than 6: on a long KB answer the bubble was adding six
    # seconds on top of the debounce window and the graph run, and the client
    # reads that as the bot being slow, not as someone typing.
    typing_time: float = max(1, min(len(body) // 25, 2))
    # ...and since 2026-10-12 a fixed half second at most: the indicator now
    # runs from the moment the message is accepted (app/whapi/typing.py), so
    # holding the finished reply back as well only adds to the wait.
    # SHORT_SEND_TYPING=false restores the length-scaled pause above.
    if settings.short_send_typing:
        typing_time = settings.send_typing_seconds
    # Step 1d: while our own indicator is running there is nothing for Whapi's
    # typing_time to add - it only holds the finished reply back (whapi.send was
    # still 1.4 s with 0.5 s asked for). 0 means the field is not sent at all.
    if SEND_WITHOUT_TYPING_TIME and settings.typing_indicator:
        typing_time = 0
    if TYPING_TIME_CAP:
        typing_time = min(typing_time, MAX_TYPING_SECONDS)
    return typing_time


async def send_bot_reply(conversation: dict[str, Any], body: str) -> dict[str, Any] | None:
    """Send a bot reply through Whapi and record it as ``is_bot = true``."""
    body = (body or "").strip()
    if not body:
        return None

    phone = conversation["customer_number"]
    conversation_id = conversation["id"]

    typing_time = typing_time_for(body)
    # Before the send, not after: a copy Whapi delivers but does not confirm
    # comes back as a from_me webhook with an id we never learn, and it can
    # arrive before this call returns. See _SENT_BODIES.
    mark_body_sent_by_bot(phone, body)
    started = time.monotonic()
    try:
        # Includes the typing indicator Whapi holds the message for.
        with timing.step("whapi.send"):
            response = await whapi.send_text(phone, body, typing_time=typing_time)
    except WhapiError as exc:
        if not (RESEND_AFTER_NO_ECHO and _timed_out_after_sending(exc)):
            logger.exception("Failed to deliver bot reply on conversation %s", conversation_id)
            raise
        if await _echo_seen(phone, body, started, ECHO_WAIT_SECONDS):
            # Delivered: handle_outbound stored the echo as ours.
            logger.warning(
                "Conversation %s: send timed out but Whapi echoed the message - delivered, "
                "not resending", conversation_id,
            )
            remember_bot_reply(phone, body)
            await conversation_service.touch_outbound(conversation_id, body, is_bot=True)
            return None
        logger.warning(
            "Conversation %s: send timed out and no echo in %.0fs - resending once",
            conversation_id, ECHO_WAIT_SECONDS,
        )
        mark_body_sent_by_bot(phone, body)
        try:
            response = await whapi.send_text(phone, body, typing_time=typing_time)
        except WhapiError:
            logger.exception("Failed to deliver bot reply on conversation %s (resend)", conversation_id)
            raise

    message_id = whapi.extract_message_id(response)
    mark_sent_by_bot(message_id)
    remember_bot_reply(phone, body)
    row = await _insert_ignoring_duplicates(
        {
            "conversation_id": conversation_id,
            "direction": "outbound",
            "from_number": digits_only(settings.whapi_sender_phone) or None,
            "to_number": digits_only(phone),
            "body": body,
            "whapi_message_id": message_id,
            "status": "sent",
            "sent_by": "bot",
            "is_bot": True,
        }
    )
    await conversation_service.touch_outbound(conversation_id, body, is_bot=True)
    return row


async def last_agent_message_at(conversation_id: int) -> datetime | None:
    """When a human agent last replied on this thread, if ever.

    WhatsApp Business greeting messages are excluded. The portal records them
    with ``is_bot = false`` because it cannot tell them apart from a real agent,
    and counting one would put every brand-new client inside the agent grace
    window — blocking the bot on exactly the conversations it exists to answer.
    """
    result = await db.execute(
        db.table(TABLE)
        .select("created_at, body, sent_by")
        .eq("conversation_id", conversation_id)
        .eq("direction", "outbound")
        .eq("is_bot", False)
        .order("created_at", desc=True)
        .limit(10)
    )
    for row in result.data or []:
        if row.get("sent_by") == AUTO_REPLY_SENDER or await is_auto_reply(row.get("body")):
            continue
        raw = str(row.get("created_at") or "")
        try:
            return datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            logger.debug("Could not parse created_at %r", raw)
            return None
    return None


async def get_history(
    conversation_id: int,
    limit: int | None = None,
    exclude_ids: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Recent transcript, oldest first, with NRICs redacted.

    ``exclude_ids`` drops the messages that are being processed this turn — they
    are passed to the graph separately and must not appear twice.
    """
    limit = limit or settings.history_limit
    result = await db.execute(
        db.table(TABLE)
        .select("direction, body, is_bot, sent_by, whapi_message_id, created_at")
        .eq("conversation_id", conversation_id)
        .order("created_at", desc=True)
        .limit(limit + len(exclude_ids or ()))
    )
    rows = list(reversed(result.data or []))
    if exclude_ids:
        rows = [row for row in rows if row.get("whapi_message_id") not in exclude_ids]
    for row in rows[-limit:]:
        row["body"] = redact_nric(row.get("body"), context="history")
    return rows[-limit:]


def format_history(rows: list[dict[str, Any]]) -> str:
    """Render the transcript for the LLM prompt.

    The WhatsApp Business auto-reply is left out. It is stored (so duplicate
    suppression and the portal both see it) but it is not Claire speaking, and
    rendering it as "You:" had two live consequences on 2026-09-03: the prompt's
    first_message check reads a non-empty history, so Claire was told the
    conversation was already going and never introduced herself — "i need job"
    was answered "Which country are you from?" with no "I'm Claire, Ming Hwee's
    AI assistant" anywhere. It also opens "Thank you for contacting Ming Hwee
    Agency", so the repeated-gratitude guard thought she had already thanked
    them. Boilerplate the office sends automatically is not part of her turn.

    A human agent's message is not her turn either, and is rendered "Agent:".
    It was "You:" until 2026-10-07, which told the model that every line our
    team had sent this client - "require to purchase insurance of total amount
    $557.75", "Kindly authorise" - was Claire speaking. Two consequences, both
    live on conversation 26: she never introduced herself (the history was not
    empty, so it read as a conversation already under way - see
    guards.claire_has_spoken), and every guard that compares her reply with
    "her" last line (near_duplicate, strip_repeated_opener, answering our own
    question) was comparing it with an agent's.
    """
    lines: list[str] = []
    for row in rows:
        body = (row.get("body") or "").strip()
        if not body or row.get("sent_by") == AUTO_REPLY_SENDER:
            continue
        if row.get("direction") == "inbound":
            speaker = "Client"
        else:
            speaker = "You" if row.get("is_bot") else "Agent"
        lines.append(f"{speaker}: {body}")
    return "\n".join(lines)
