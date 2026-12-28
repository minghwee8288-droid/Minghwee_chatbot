"""A question the records do not answer: offer our team, never "I'll come back
to you" (KB_GAP_OFFER_HANDOVER, 28 Dec 2026).

The client's transfer-hire test: asked what happens if the helper changes her
mind after the transfer application, and about a work permit expiring soon,
the bot said it would confirm and come back - which nobody does. Now the reply
is one offer: "I don't have the full details on this yet. Would you like me to
connect you with our team now?" A yes raises ONE speak-to-staff ticket carrying
the question (or adds it to the staff ticket already open); a no is
acknowledged and the open intake question is put again. Either way the
question is kept as a KB gap (state.kb_gaps, masked). The bot_confused ticket
that used to be raised on a weak retrieval is not raised when the offer is
made, so there is never a second ticket for the same question. Nothing about
MOM or policy is ever invented: the offer replaces the model's answer wherever
the records were weak or the model itself said it would check. False = today.
"""

from __future__ import annotations

import re

from app.config import settings
from app.utils import mask_text

KB_GAP_OFFER_HANDOVER = settings.kb_gap_offer_handover

# PENDING THOMAS APPROVAL (the brief's wording).
OFFER = ("I don't have the full details on this yet. Would you like me to connect you "
         "with our team now?")
CONNECTED = ("Sure, I've passed your question to our team, and they will get back to you "
             "shortly.")
DECLINED = "No problem."

# The model admitting it has no answer: a promise to check and come back.
PROMISES_TO_COME_BACK = re.compile(
    r"\b(?:i'?ll|i\s+will|let\s+me|we'?ll|we\s+will)\s+(?:check|confirm|find\s+out|look\s+into|"
    r"verify|clarify)\b|\b(?:come|get)\s+back\s+to\s+you\b|\bconfirm\s+(?:that|this)\s+(?:with|and)\b",
    re.IGNORECASE,
)
_YES = re.compile(r"^\W*(?:yes|yeah|yep|yup|ya|sure|ok(?:ay)?|please|pls|alright|connect|go\s+ahead|"
                  r"of\s+course|yes\s+please|kindly)\b", re.IGNORECASE)
_NO = re.compile(r"^\W*(?:no|nope|nah|not\s+now|no\s+thanks?|no\s+need|it'?s\s+ok(?:ay)?|"
                 r"maybe\s+later|later|never\s+mind|nvm|don'?t)\b", re.IGNORECASE)


def offered(history_text: str) -> bool:
    """Whether our last message was the offer."""
    from app.graph.guards import recent_bot_messages

    last = (recent_bot_messages(history_text or "", count=1) or [""])[0]
    return OFFER in last


def accepts(message: str) -> bool:
    body = (message or "").strip()
    return bool(body) and bool(_YES.match(body)) and not _NO.match(body)


def declines(message: str) -> bool:
    return bool(_NO.match((message or "").strip()))


def summary(question: str) -> str:
    return f"Client asked a question our records do not answer: {(question or '').strip()[:300]}"


def gap_note(question: str) -> str:
    return mask_text((question or "").strip())[:300]


def connected_reply(pending_question: str | None) -> str:
    if pending_question:
        return f"{CONNECTED} In the meantime, {_lower_first(pending_question)}"
    return CONNECTED


def declined_reply(pending_question: str | None) -> str:
    if pending_question:
        return f"{DECLINED} {pending_question}"
    return f"{DECLINED} Let me know if there's anything else I can help with."


def _lower_first(text: str) -> str:
    text = (text or "").strip()
    return text[:1].lower() + text[1:] if text[:2] not in ("I ", "I'") else text
