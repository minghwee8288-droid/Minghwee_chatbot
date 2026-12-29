"""A different service named mid-intake: ask, do not jump (TOPIC_SWITCH_NATURAL,
28 Dec 2026).

The client's test: the bot "gets stuck on its previous question when the
customer changes topic". While an intake question is pending and the client
clearly asks for another service ("actually I want X instead", "I also need
Y"), the bot asks once - "Would you like to continue with <current> first, or
switch to <new>?" - and follows the answer; what was collected is kept either
way (the collector's switch carries the portable and shared answers). A side
question is answered and the pending question re-asked in the same reply, as
before (ANSWER_THEN_ASK). A name reply, or an answer that merely mentions
"home" or "leave", names no service with a wanting word and is never read as
a switch; a send-back in progress keeps its own hold. False = the named
service wins at once, as before.
"""

from __future__ import annotations

import re

from app.config import settings

TOPIC_SWITCH_NATURAL = settings.topic_switch_natural

# PENDING THOMAS APPROVAL.
QUESTION = "Would you like to continue with {current} first, or switch to {new}?"
CONTINUE = "Sure, let's continue. {question}"

_SWITCH = re.compile(r"\b(?:switch|instead|the\s+(?:new|second|other)\s+one|change\s+to|move\s+to|"
                     r"go\s+with\s+the\s+new|new\s+one)\b", re.IGNORECASE)
_CONTINUE = re.compile(r"\b(?:continue|carry\s+on|finish|first|current|this\s+one|go\s+on|"
                       r"keep\s+going|same|proceed|stay)\b", re.IGNORECASE)


_CONTINUE_WORD = re.compile(r"\b(?:continue|carry\s+on|finish|proceed|keep\s+going)\b", re.IGNORECASE)


def question(current_label: str, new_label: str) -> str:
    return QUESTION.format(current=current_label, new=new_label)


def asked(history_text: str) -> bool:
    from app.graph.guards import recent_bot_messages

    last = (recent_bot_messages(history_text or "", count=1) or [""])[0]
    return "or switch to" in last and "continue with" in last


def _picked_by_name(message: str, current: str | None, new: str | None) -> str | None:
    """The choice when the answer NAMES one of the two, or says which one.

    Live, 29 Dec 2026: "Direct hiring" to "continue with hiring a new helper
    first, or switch to direct hire processing?" matched the "hiring" of the
    CURRENT label, so the client who had picked the direct hire was asked the
    next new-hire question. The words are read as a service, not as letters."""
    from app.graph.client_facts import service_in
    from app.services import ticket as ticket_service

    text = message or ""
    named = service_in(text)
    if not named and re.match(r"^\W*(?:new\s+)?hir(?:e|ing)\b", text, re.IGNORECASE):
        named = "new_hiring"
    if named:
        both = [ticket_service.resolve_service(s, "employer") for s in (named, current, new)]
        if both[0] == both[2]:
            return "switch"
        if both[0] == both[1]:
            return "continue"
    if _SWITCH.search(text) or _CONTINUE_WORD.search(text):
        return None  # said in so many words: the rules below read it
    if re.search(r"\b(?:second|2nd|latter|last)\b(?!\s+(?:week|month))|^\W*2\W*$", text, re.IGNORECASE):
        return "switch"
    if re.search(r"\b(?:first|1st|former)\s*(?:one|option)?\b|^\W*1\W*$", text, re.IGNORECASE):
        return "continue"
    return None


def choice(message: str, current_label: str, new_label: str, *,
           current: str | None = None, new: str | None = None) -> str | None:
    """'switch', 'continue' or None."""
    text = (message or "").strip().lower()
    if not text:
        return None
    if settings.topic_switch_answer and (current or new):
        named = _picked_by_name(message, current, new)
        if named:
            return named
    names_new = _mentions_label(text, new_label)
    names_current = _mentions_label(text, current_label)
    if _SWITCH.search(text) or (names_new and not names_current):
        return "switch"
    if _CONTINUE.search(text) or names_current or re.match(r"^\W*(?:yes|ok(?:ay)?|sure)\b", text):
        return "continue"
    return None


def _mentions_label(text: str, label: str) -> bool:
    words = [w for w in re.findall(r"[a-z]+", (label or "").lower())
             if w not in {"a", "an", "the", "their", "for", "of", "to", "our", "helper", "new", "in", "out", "or"}]
    return any(re.search(rf"\b{re.escape(w)}", text) for w in words)
