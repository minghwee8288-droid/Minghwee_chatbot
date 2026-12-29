"""The client's own name: only from this conversation, and only if it is a name.

Thomas's testing, 29 Nov - 15 Dec 2026 (NAME_GUARD_ENABLED, default on).

Where the wrong names came from, read from production (read-only):
- "Lucas": lead L-2026-0001, written by the bot itself on 24 Nov from a direct-
  hire test on Thomas's number ("May I know your name?" -> "lucas"). The test
  chat was cleared, the lead was not, and `_known_fields` filled full_name from
  `matched_lead` on every later test, so a new chat opened "Hi Lucas".
- "Thanks not": "I'm not Lucas" lost its lead-in ("I'm") to `_NAME_LEAD_IN` and
  "not Lucas" passed `_looks_like_a_person`, which only rejected business and
  role words. "Thanks, elderly." was the same gap: any word was a name.
- "about my refund" (reproduced offline) became a name the same way.

So: a stored name is used only if the client gave it in this WhatsApp
conversation; never one from a lead, a case, a placement, an employer record or
the WhatsApp profile. A name must pass `valid_client_name`. A client who says
"I'm not X" has X taken back, and "do you know who I am?" is answered honestly.
False = the earlier behaviour exactly.
"""

from __future__ import annotations

import re

from app.config import settings

NAME_GUARD_ENABLED = settings.name_guard_enabled

# Words that are never somebody's name when they are what the client typed:
# negations and acknowledgements, service and care words, pronouns, function
# words and the verbs people use around a request. One of these anywhere in
# the answer and it is not a name ("about my refund", "not Lucas", "elderly").
_NOT_A_NAME = frozenset("""
not no nope nah yes yeah yep ya yup ok okay okey k sure fine alright right noted
hi hello hey hiya morning afternoon evening good thanks thank thx tq sorry please pls
the a an and or but of to for with from about in on at by as is am are was were be
been it its it's this that these those there here what who whom whose why how when
where which do does did done can could would should shall might must
i i'm im me my mine myself you your yours u ur we our us they them their he she her
him his
want wants wanted need needs needed looking look find hire hiring hired help send
sending sent back return talk speak chat call contact know understand ask asked
tell told give get got go going come renew renewing renewal transfer transferring
replace replacing replacement terminate end ending cancel stop leave leaving
helper helpers maid maids domestic worker workers agency agent agents staff team
person someone somebody anyone nobody human manager boss sales salesperson service
services refund payment fee fees cost price money salary job work
care childcare eldercare elderly elder old child children kid kids baby babies infant
mother father mum mom mummy mommy dad daddy parents parent grandmother grandfather
grandma grandpa family wife husband
housework house home cooking cook cleaning clean passport permit leave holiday
test testing nothing anything none all once one two three question questions name
names later skip idk dunno unknown same also just only still yet again more less
interested available free busy ready
""".split())

_NAME_CHARS = re.compile(r"^[^\W\d_]+(?:[.'’ -][^\W\d_]+)*\.?$", re.UNICODE)


def valid_client_name(text: str | None) -> str | None:
    """The name, tidied ("lucas" -> "Lucas"), or None when it is not one."""
    cleaned = " ".join(str(text or "").split()).strip(" .!,")
    if not 2 <= len(cleaned) <= 60 or not _NAME_CHARS.match(cleaned):
        return None
    words = cleaned.split()
    if not 1 <= len(words) <= 4:
        return None
    if any(w.strip(".'’-").lower() in _NOT_A_NAME for w in words):
        return None
    # "lucas" -> "Lucas", "SHIRLEY TAN" -> "Shirley Tan"; initials ("VD") and
    # a mixed-case name as typed ("McDonald", "de Silva") are left alone.
    def titled(text: str) -> str:
        return re.sub(r"[^\W\d_]+", lambda m: m.group(0)[:1].upper() + m.group(0)[1:].lower(), text)

    if cleaned == cleaned.lower():
        return titled(cleaned)
    if cleaned == cleaned.upper() and not all(len(w) <= 3 for w in words):
        return titled(cleaned)
    return cleaned


# A helper's "name" that only describes her. "replacing with another helper"
# was filed as helper_name "Another Helper" and then offered back as a known
# helper: "Is this replacement for Another Helper, or for another helper?".
_HELPER_DESCRIPTOR = re.compile(
    r"^\s*(?:(?:an?|the|my|our|her|his|this|that|current|new|old|another|other|next|"
    r"replacement|different|existing|previous)\s+)*(?:helper|maid|one|worker|domestic\s+helper|"
    r"mdw|lady|girl|person|someone|somebody)s?\s*$"
    r"|^\s*(?:another|other|someone|somebody|her|she|nobody|none|n/?a|not\s+sure)\s*$",
    re.IGNORECASE,
)


def is_helper_descriptor(name: str | None) -> bool:
    """'another helper', 'my maid', 'new one' - words about a helper, not her name."""
    return bool(_HELPER_DESCRIPTOR.match(str(name or "")))


# "I'm not Lucas" / "Sorry I'm not Lucas" / "my name is not Lucas" / "that's not
# my name". The word after "not" must be a name we used, or it is "I'm not sure".
_DENIES_NAME = re.compile(
    r"\b(?:i'?m|i’m|i\s+am|im|i\s+m|this\s+is)\s+not\s+(?P<name>[^\W\d_][\w'’-]{0,30})"
    r"|\bmy\s+name\s+(?:is\s+not|isn'?t|isn’t)\s+(?P<name2>[^\W\d_][\w'’-]{0,30})",
    re.IGNORECASE,
)
_NOT_MY_NAME = re.compile(
    r"\b(?:that'?s|that’s|that\s+is|it'?s|it’s|its)\s+not\s+my\s+name\b"
    r"|\bnot\s+my\s+name\b|\bwrong\s+name\b|\byou\s+(?:have|got)\s+(?:the\s+)?wrong\s+name\b",
    re.IGNORECASE,
)
_ASKS_WHO_I_AM = re.compile(
    r"\bdo\s+you\s+know\s+(?:who\s+(?:i\s+am|am\s+i|i'?m)|me|my\s+name)\b"
    r"|\bwho\s+am\s+i\b|\bwho\s+do\s+you\s+think\s+i\s+am\b"
    r"|\b(?:where|how)\s+did\s+you\s+(?:get|find)\s+(?:my|that|this|the)\s+name\b"
    r"|\bhow\s+do\s+you\s+know\s+my\s+name\b|\bwhy\s+(?:did\s+)?you\s+call(?:ed)?\s+me\b",
    re.IGNORECASE,
)


def denied_name(message: str, used_names: list[str], *, name_pending: bool = False) -> str | None:
    """The name the client says is not theirs: one of `used_names` (names we
    used or hold for them). '' when they said "that's not my name" without
    naming it. None when this is not a denial.

    `name_pending`: our question for their name is the one on the table. Then
    "I'm not Lucas" is a denial even when we hold no name at all - live, 16 Dec
    2026, on a cleared chat: the lead that said "Lucas" was gone, so nothing
    matched, the message went to the model, and the reply skipped the name
    and asked the help-type question. The word must still be a name ("I'm not
    sure" is not a denial)."""
    text = message or ""
    used = [n for n in used_names if n]
    match = _DENIES_NAME.search(text)
    if match:
        said = (match.group("name") or match.group("name2") or "").strip()
        for name in used:
            if said.lower() == name.split()[0].lower() or said.lower() == name.lower():
                return name
        if name_pending:
            return valid_client_name(said)
        return None
    if _NOT_MY_NAME.search(text):
        return used[0] if used else ""
    return None


def asks_who_i_am(message: str) -> bool:
    return bool(_ASKS_WHO_I_AM.search(message or ""))


# PENDING THOMAS APPROVAL: the three lines below. The honest-answer wording is
# his example, word for word, with the name filled in.
DENIAL_REPLY = "Sorry about that. May I know your name?"
WHO_REMOVED_REPLY = (
    "I had the name {name} saved from an earlier chat on this number, which seems "
    "wrong. I've removed it. May I know your name?"
)
WHO_KNOWN_REPLY = "You told me your name is {name} earlier in this chat."
# 29 Dec 2026 (NAME_NEVER_REASK): a name on their record or their lead.
WHO_HELD_REPLY = "I have your name as {name}. If that isn't right, just tell me."
WHO_NONE_REPLY = "I don't have your name yet. May I know your name?"
