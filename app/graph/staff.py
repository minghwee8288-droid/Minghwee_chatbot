"""'I need to talk to Shirley' (SPEAK_TO_STAFF_ENABLED).

Thomas, 29 Nov 2026: "For example, I requested to speak to Shirley. And the bot
keeps talking about direct hire? Totally different request." Read from
production: his number held a resolved direct-hire ticket from an earlier test
(the "lucas" one), so `completed_topics` carried direct_hiring; "I need to talk
to Shirley" was classified as a case enquiry about direct hire, and the
completed-request instruction answered "Our team has completed your direct hire
processing, Thomas" ("Thomas" from our staff's own lines in the history). With
no completed ticket the same message went into the direct-hire intake, and the
next message ("about my refund") was even taken as the client's name.

Now: asking for a person by name, or for "an agent" / "someone", starts no
intake and never treats the name as a helper's. One reply asks briefly what it
is about, one handover ticket is raised with the requested person in
captured_info.requested_staff, the reason is saved when they give it, and the
reference is confirmed once. Assignment is unchanged. False = the earlier
behaviour exactly.
"""

from __future__ import annotations

import re

from app.config import settings

SPEAK_TO_STAFF_ENABLED = settings.speak_to_staff_enabled

# Who is being asked for: a name, or a role that means "a person".
_ROLE = (
    r"(?:an?\s+|the\s+|your\s+|one\s+of\s+your\s+)?(?:live\s+|real\s+|human\s+)?"
    r"(?:agent|agents|person|human|someone|somebody|staff|team|consultant|salesperson|sales\s+person|"
    r"sales\s+team|manager|boss|representative|customer\s+service|real\s+person)"
)
_NAME = r"(?P<name>[A-Za-z][A-Za-z'\-]{1,20}(?:\s+[A-Z][A-Za-z'\-]{1,20})?)"
_ASK = re.compile(
    r"\b(?:talk|speak|chat)\s+(?:to|with)\s+(?:(?P<role>" + _ROLE + r")\b|" + _NAME + r")"
    r"|\b(?:connect|transfer|put)\s+me\s+(?:to|with|through\s+to)\s+(?:(?P<role2>" + _ROLE + r")\b|"
    + _NAME.replace("name", "name2") + r")"
    r"|\b(?:i\s+(?:want|need|would\s+like|wanna)\s+to\s+)?(?:contact|reach)\s+(?P<name3>[A-Z][a-z]{2,20})\b",
    re.IGNORECASE,
)
# Not a person at Ming Hwee: the helper, the employer, MOM, the embassy, "you".
_NOT_STAFF = frozenset("""
you u her him them my your our the a an me myself helper maid employer ma'am maam sir
mom mum mother father family husband wife mom's embassy mom police ministry claire
bot ai it this that about regarding over on phone call whatsapp email back again
""".split())


def staff_requested(message: str) -> tuple[bool, str | None]:
    """(True, 'Shirley') / (True, None) for "an agent" / (False, None)."""
    if not SPEAK_TO_STAFF_ENABLED:
        return False, None
    match = _ASK.search(message or "")
    if not match:
        return False, None
    if match.group("role") or match.group("role2"):
        return True, None
    name = match.group("name") or match.group("name2") or match.group("name3") or ""
    first = name.split()[0].lower() if name else ""
    if not first or first in _NOT_STAFF:
        return False, None
    parts = name.split()
    # A second word is part of the name only when they wrote it capitalised:
    # "Shirley Lim" is a name, "shirley today" is not.
    if len(parts) == 2 and (parts[1].lower() in _NOT_STAFF or not parts[1][:1].isupper()):
        name = parts[0]
    from app.graph.guards import tidy_name_case  # lazy: guards is large

    return True, tidy_name_case(name[:1].upper() + name[1:])


# PENDING THOMAS APPROVAL on the pronouns only: his wording says "her"/"she" for
# Shirley. For a name we do not hold a pronoun for, "them"/"they"; for no name,
# "our team".
_PRONOUNS = {"shirley": ("her", "she")}


def ask_reply(name: str | None) -> str:
    if not name:
        return ("Sure, I'll let our team know you'd like to speak with them. Could you tell me "
                "briefly what it's about, so they can help you faster?")
    obj, subj = _PRONOUNS.get(name.split()[0].lower(), ("them", "they"))
    return (f"Sure, I'll let {name} know you'd like to speak with {obj}. Could you tell me "
            f"briefly what it's about, so {subj} can help you faster?")


def noted_reply(name: str | None) -> str:
    # PENDING THOMAS APPROVAL. "passed this to our team" is the sentence the
    # reference is placed after (app/graph/reference.py).
    if name:
        return f"Thank you, I've passed this to our team, and {name} will get back to you shortly."
    return "Thank you, I've passed this to our team, and they will get back to you shortly."


def summary(name: str | None, message: str) -> str:
    return f"Client asked to speak to {name or 'a member of our team'}. They wrote: {(message or '').strip()[:300]}"
