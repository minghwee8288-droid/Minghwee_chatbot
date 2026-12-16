"""Sending a helper home without a replacement (SEND_BACK_INTENT_ENABLED).

Thomas, 29 Nov 2026: "asked about service of sending helper back but it
mistakes for another case and i have to repeat 2 times, and keep saying that am
sending back and replacing with a new helper ... repeated that do not need new
helper but bot is glitching and keep repeating on replacing helper".

The cause: there was no such service. "send back my helper" was classified
`replacement` (the nearest of the model's labels), and the replacement flow
asks who the NEW helper should be, when she should start and why the old one
is being replaced. "i do not need her anymore" and "i don't need a new helper"
were answers to none of its questions, so it asked them again.

Now: a request to send her home, end her contract, or that names no new helper,
is `send_back` - acknowledged, the process from the knowledge base if it has
one (never invented steps), then only the essentials one at a time (the
client's name, the helper's name if unknown, her intended last day), one ticket
and the reference once. A message that asks for a new helper is still a
replacement; one that is genuinely unclear is asked once. False = the earlier
behaviour exactly (no send_back service at all).
"""

from __future__ import annotations

import logging
import re

from app.config import settings

logger = logging.getLogger(__name__)

SEND_BACK_INTENT_ENABLED = settings.send_back_intent_enabled
SEND_BACK = "send_back"

_HELPER = r"(?:my\s+|our\s+|the\s+|her\s+)?(?:helper|maid|domestic\s+helper|mdw|worker)"
# Ending her employment, said outright.
_SEND_BACK = re.compile(
    r"\bsend(?:ing)?\s+(?:" + _HELPER + r"|her)\s+(?:back|home)\b"
    r"|\bsend(?:ing)?\s+(?:back|home)\s+(?:" + _HELPER + r"|her)\b"
    r"|\breturn(?:ing)?\s+(?:" + _HELPER + r"|her)\b(?!\s+(?:from|after)\b)"
    r"|\b(?:no\s+longer|not)\s+need(?:ing)?\s+(?:her|" + _HELPER + r")\b"
    r"|\b(?:do\s*n[o']?t|don'?t|dont|do\s+not)\s+need\s+(?:her|" + _HELPER + r")\s+(?:any\s*more|now)\b"
    r"|\bterminat(?:e|ing)\s+(?:her|" + _HELPER + r"|the\s+contract|her\s+contract|(?:her\s+)?employment)\b"
    r"|\bend(?:ing)?\s+(?:her|" + _HELPER + r"(?:'s)?|the)\s+(?:contract|employment)\b"
    r"|\bcancel(?:ling)?\s+(?:her|" + _HELPER + r"(?:'s)?)\s+(?:work\s+permit|contract)\b",
    re.IGNORECASE,
)
# She wants to go home for good. Weaker: a home leave is said the same way.
_SHE_WANTS_HOME = re.compile(
    r"\b(?:she|" + _HELPER + r")\s+(?:wants?|would\s+like|wishes|plans?)\s+to\s+(?:go\s+(?:back\s+)?home|go\s+back|return\s+home)\b",
    re.IGNORECASE,
)
_HOME_LEAVE_WORDS = re.compile(
    r"\bhome\s+leave\b|\bholiday\b|\bvacation\b|\bvisit\b|\bfor\s+(?:a\s+few\s+)?(?:\d+\s+)?(?:days?|weeks?|months?)\b"
    r"|\band\s+come\s+back\b|\bcome\s+back\b",
    re.IGNORECASE,
)
# No new helper wanted, said outright.
_NO_NEW = re.compile(
    r"\b(?:do\s*n[o']?t|don'?t|dont|do\s+not|no|not)\s+(?:need|want|looking\s+for|require)\s+"
    r"(?:a\s+|any\s+)?(?:new|another|replacement|other)\s+(?:helper|maid|one)\b"
    r"|\bno\s+(?:need\s+(?:for\s+)?(?:a\s+)?)?replacement\b|\bwithout\s+(?:a\s+)?replacement\b"
    r"|\bnot\s+(?:a\s+)?replac(?:e|ing|ement)\b|\bjust\s+send\s+her\b",
    re.IGNORECASE,
)
# A new helper wanted, said outright (and not negated - checked separately).
_WANTS_NEW = re.compile(
    r"\breplac(?:e|ing|ement)\b|\b(?:new|another|other)\s+(?:helper|maid|one)\b"
    r"|\bchange\s+(?:my\s+)?(?:helper|maid)\b",
    re.IGNORECASE,
)


def request_kind(message: str) -> str | None:
    """'send_back', 'replacement', 'unclear', 'no_new' (no new helper wanted,
    nothing more), or None when neither is said.

    A send-back request that also asks for a new helper is a replacement. A
    message saying only that she wants to go home is unclear between the two
    (and a home leave is excluded first).
    """
    if not SEND_BACK_INTENT_ENABLED:
        return None
    text = message or ""
    no_new = bool(_NO_NEW.search(text))
    wants_new = bool(_WANTS_NEW.search(text)) and not no_new
    if _SEND_BACK.search(text):
        return "replacement" if wants_new else "send_back"
    if no_new:
        # Only send-back where a replacement or a send-back is already in hand;
        # in a new-hire enquiry it is a correction (app/graph/corrections.py).
        return "no_new"
    if _SHE_WANTS_HOME.search(text) and not _HOME_LEAVE_WORDS.search(text):
        return "replacement" if wants_new else "unclear"
    return None


def picks_replacement(message: str) -> bool:
    """An answer to the clarifying question that chooses a new helper."""
    return bool(_WANTS_NEW.search(message or "")) and not _NO_NEW.search(message or "")


# Live on eb10b39 (16 Dec 2026): mid send-back, the client's bare name "greta"
# came back from the model as home_leave (0.94) and the send-back was cleared.
# While a send-back is being collected the model's word alone never moves it to
# a home leave; the client has to say she is coming back.
_COMING_BACK = re.compile(
    r"\bhome\s+leave\b|\bholiday\b|\bvacation\b"
    r"|\b(?:come|coming|be)\s+back\b"
    r"|\breturn(?:ing)?\s+(?:to\s+(?:work|us|singapore)|after)\b"
    r"|\bnot\s+(?:for\s+good|permanent(?:ly)?)\b|\bonly\s+temporar",
    re.IGNORECASE,
)
_NOT_COMING_BACK = re.compile(
    r"(?:\b(?:won'?t|wont|will\s+not|not|never)|n't)\s+(?:be\s+)?(?:com(?:e|ing)\s+back|back|return)",
    re.IGNORECASE,
)


def changes_to_home_leave(message: str) -> bool:
    """The client says the helper is coming back: a home leave, not a send-back."""
    text = message or ""
    return bool(_COMING_BACK.search(text)) and not _NOT_COMING_BACK.search(text)


# --- What the client is told. PENDING THOMAS APPROVAL, all but CLARIFY_QUESTION
# (his wording, word for word). ---------------------------------------------
CLARIFY_QUESTION = "Would you like a replacement helper, or just to send her home?"
OPENING = "Understood, you'd like to send {who} home, without a replacement."
RESTATED = "Understood, no replacement. We'll just arrange for {who} to go home."
PROCESS_LEAD = "Here is how it works:"
# The second ask of a question the client did not answer: the same question in
# other words (live, 16 Dec 2026 - the unanswered name question used to be
# skipped). PENDING THOMAS APPROVAL.
REASK = {
    "full_name": "Could I have your name, please?",
    "helper_name": "Could I have your helper's name, please?",
    "last_day": "When would you like her to finish working with you?",
}
INTRO = "Hi, I'm Claire, Ming Hwee's AI assistant."
CLOSING = (
    "Thank you. I've passed this to our team, and a live agent will connect with "
    "you shortly. In the meantime, is there anything else I can help you with?"
)

# The knowledge base row that says how employment is ended. Searched by its own
# question, like the rest-day rule; quoted, never paraphrased.
PROCESS_QUERY = "Can I terminate my helper's employment early? Cancel her work permit and send her home"
_PROCESS_ROW = re.compile(r"\bterminat|\bend\w*\s+(?:her\s+)?employment|\bsend\s+(?:her|your\s+helper)\s+home|\brepatriat", re.I)
_PROCESS_STEPS = re.compile(r"\bwork\s+permit\b", re.I)


async def process_record() -> str:
    """The knowledge base's own answer on ending employment, or ''."""
    from app.services import rag  # local: rag pulls in the embeddings client

    try:
        rows = await rag.search(PROCESS_QUERY, match_count=5, contact_type="employer")
    except Exception:  # noqa: BLE001 - no process sentence is the safe outcome
        logger.exception("Send-back process search failed - saying nothing about it")
        return ""
    for row in rows or []:
        question = str(row.get("question") or "")
        text = re.sub(r"\s+([.,;])", r"\1", str(row.get("answer") or row.get("content") or "")).strip()
        if (float(row.get("similarity") or 0.0) >= settings.rag_soft_floor
                and _PROCESS_ROW.search(question) and _PROCESS_STEPS.search(text)
                and len(text) <= 700):
            # "Yes. You may terminate..." answers the row's own question, not ours.
            return re.sub(r"^(?:yes|no)[,.!]\s+", "", text, flags=re.IGNORECASE)
    return ""


# The process row as a numbered list (16 Dec 2026): one item per sentence, the
# words as the knowledge base has them, built from the row at runtime so an edit
# to it flows through. A closing sentence that is not a step ("Contact Ming Hwee
# before taking action - ...") follows the list as its own paragraph. A row that
# does not split cleanly goes out as one paragraph.
PROCESS_HEAD = "Here's how it works:"
_SENTENCE_BREAK = re.compile(r"(?<=[.!?])\s+(?=[A-Z])")
# Full stops that do not end a sentence: splitting there would cut a step in two.
_NOT_A_BREAK = re.compile(r"\b(?:e\.g|i\.e|etc|vs|approx|Mr|Mrs|Ms|Dr|St|No|Pte|Ltd)\.|\d\.\d", re.I)
_NOT_A_STEP = re.compile(
    r"^(?:please\s+)?(?:contact|speak\s+(?:to|with)|talk\s+to|reach\s+out|call|"
    r"let\s+us\s+know|get\s+in\s+touch)\b", re.I)


def process_steps(text: str) -> tuple[list[str], str] | None:
    """(steps, closing paragraph) from the process row, or None when it does not
    split cleanly into at least two steps."""
    body = re.sub(r"\s+", " ", text or "").strip()
    if not body or _NOT_A_BREAK.search(body) or not re.search(r"[.!?]$", body):
        return None
    sentences = [part.strip() for part in _SENTENCE_BREAK.split(body) if part.strip()]
    closing: list[str] = []
    while sentences and _NOT_A_STEP.match(sentences[-1]):
        closing.insert(0, sentences.pop())
    if len(sentences) < 2 or any(_NOT_A_STEP.match(step) for step in sentences):
        return None
    return sentences, " ".join(closing)


def process_block(text: str) -> str:
    """'Here's how it works:', then the numbered steps one per line and any
    closing sentence as its own paragraph; or one paragraph when it will not split."""
    split = process_steps(text)
    if split is None:
        return f"{PROCESS_HEAD} {re.sub(r'\s+', ' ', text or '').strip()}"
    steps, closing = split
    block = PROCESS_HEAD + "\n" + "\n".join(f"{i}. {step}" for i, step in enumerate(steps, 1))
    return f"{block}\n\n{closing}" if closing else block


def who(helper_name: str | None) -> str:
    name = str(helper_name or "").strip()
    return name if name and name.lower() not in {"not provided"} else "your helper"
