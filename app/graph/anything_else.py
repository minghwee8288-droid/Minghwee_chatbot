"""The standing "is there anything else I can help you with?" offer, asked once.

28 Dec 2026 (ANYTHING_ELSE_ONCE), from Ming Hwee's live test: the closing
message ended on the offer, the client replied "nil", and the bot asked the
same question again. Now a no-more reply to the offer ("nil", "no", "nothing",
"no thanks", "that's all", "ok thanks", "thank you") gets, once, the ticket's
reference and "Thank you and have a nice day." - no question - and a further
bare thanks or ok after that is left unanswered. The offer itself is never
asked a second time in one conversation: a later reply that carries it loses
that sentence (run_turn). A real request after the closing is handled as
before, because only a whole message of thanks and no-more words is read here.
Complaint templates are fixed replies and never reach this module. False =
today: "nil" goes to the model and the offer may repeat.
"""

from __future__ import annotations

import re

from app.config import settings
from app.graph.guards import TICKET_REFERENCE, recent_bot_messages
from app.graph.reference import shown

ANYTHING_ELSE_ONCE = settings.anything_else_once

THANKS = "Thank you and have a nice day."
REFERENCE_THANKS = "Your reference number is {reference}. " + THANKS

# Only OUR offer ("anything else I can help you with?"), never the complaint
# templates' "anything else about this that is worrying you?".
_OFFER = re.compile(r"\banything else (?:I|we) can help\b", re.IGNORECASE)
_OFFER_SENTENCE = re.compile(
    r"[ \t]*[^.?!\n]*\banything else (?:I|we) can help[^?\n]*\?[ \t]*", re.IGNORECASE
)

# A whole message of "no more" and thanks, in any combination. "yes", a bare
# "ok" and anything that asks or adds something are not it.
_NO_MORE_TOKEN = (
    r"no|nope|nah|nil|none|nothing(?:\s+else)?|not\s+(?:for\s+now|now|at\s+the\s+moment)|"
    r"no\s+more(?:\s+questions?)?|that'?s\s+(?:all|it)|that\s+is\s+all|all\s+good|"
    r"i'?m\s+(?:good|ok(?:ay)?|fine)|im\s+(?:good|ok(?:ay)?|fine)|we'?re\s+good|"
    r"thanks?(?:\s+(?:so|very)\s+much)?|thank\s+you(?:\s+(?:so|very)\s+much)?|thx|tq|ty|"
    r"you\s+too|bye+|good\s*bye|good\s*night"
)
_FILLER_TOKEN = r"ok(?:ay)?|k|alright|sure|noted|got\s+it|fine|good|great|cheers|for\s+now|only"
_NO_MORE = re.compile(
    rf"^\W*(?:(?:{_FILLER_TOKEN})\b\W*)*(?:{_NO_MORE_TOKEN})\b"
    rf"(?:\W*(?:{_NO_MORE_TOKEN}|{_FILLER_TOKEN})\b)*\W*$",
    re.IGNORECASE,
)
_ASKS = re.compile(r"\?|\b(?:what|when|where|which|who|why|how|can|could|would|please|pls|"
                   r"want|need|update|status)\b", re.IGNORECASE)


def is_no_more(message: str) -> bool:
    """Whether the message only says there is nothing more (or thanks)."""
    body = (message or "").strip()
    return bool(body) and not _ASKS.search(body) and bool(_NO_MORE.match(body))


def offer_pending(history_text: str) -> bool:
    """Whether our last message carries the offer and is not already the thanks."""
    last = (recent_bot_messages(history_text or "", count=1) or [""])[0]
    return bool(_OFFER.search(last)) and THANKS not in last


def thanks_sent(history_text: str) -> bool:
    """Whether our last message was the thank-you line (the offer answered)."""
    last = (recent_bot_messages(history_text or "", count=1) or [""])[0]
    return THANKS in last


def offered_before(history_text: str) -> bool:
    """Whether any earlier message of ours carried the offer."""
    return any(_OFFER.search(m) for m in recent_bot_messages(history_text or "", count=200))


def reference_in(history_text: str, blocked_topics: dict | None) -> str | None:
    """The ticket number to thank them with: the last one we sent, else the
    newest parked topic's."""
    found: str | None = None
    for message in reversed(recent_bot_messages(history_text or "", count=200)):
        refs = TICKET_REFERENCE.findall(message)
        if refs:
            found = refs[-1]
    if found:
        return found
    newest = None
    for ticket in (blocked_topics or {}).values():
        if not isinstance(ticket, dict) or not ticket.get("ticket_number"):
            continue
        if newest is None or str(ticket.get("updated_at") or "") > str(newest.get("updated_at") or ""):
            newest = ticket
    return str(newest["ticket_number"]) if newest else None


def thanks_reply(history_text: str, blocked_topics: dict | None) -> str:
    reference = reference_in(history_text, blocked_topics)
    return REFERENCE_THANKS.format(reference=shown(reference)) if reference else THANKS


def without_second_offer(reply: str, history_text: str) -> str:
    """The offer sentence taken out of a reply when we have asked it before."""
    if not reply or not _OFFER.search(reply) or not offered_before(history_text):
        return reply
    out = _OFFER_SENTENCE.sub(" ", reply)
    out = re.sub(r"[ \t]+\n", "\n", re.sub(r"[ \t]{2,}", " ", out))
    out = re.sub(r"\n{3,}", "\n\n", out).strip()
    return out or reply
