"""What the client has already told us, read from their own words.

29 Dec 2026, the client's live testing on e836de6. Pure functions, no model
call, each used behind its own switch (app/config.py):

- NAME_NEVER_REASK: the name we hold (given in this chat, on their record or on
  their lead) is used, never asked for, in any flow.
- KB_GAP_NOT_FOR_SERVICES: a request or a "how do I go about it" for one of our
  services, so it starts that service instead of the KB-gap offer.
- FRESH_ENQUIRY_RESET: when an enquiry is a new one.
- ANSWER_ALREADY_GIVEN: an intake answer already in the chat.
- COUNT_PARSE: "1, 1 years old" is one child aged 1, not two.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any

from app.config import settings

NAME_NEVER_REASK = settings.name_never_reask
KB_GAP_NOT_FOR_SERVICES = settings.kb_gap_not_for_services
FRESH_ENQUIRY_RESET = settings.fresh_enquiry_reset
FRESH_ENQUIRY_IDLE_HOURS = settings.fresh_enquiry_idle_hours
TOPIC_SWITCH_ANSWER = settings.topic_switch_answer
ANSWER_ALREADY_GIVEN = settings.answer_already_given
PRICE_DIRECT = settings.price_direct
COUNT_PARSE = settings.count_parse

_UNANSWERED = "not provided"


# --- The client's lines ------------------------------------------------------

def _blocks(history: str) -> list[tuple[str, list[str]]]:
    """(speaker, lines) runs of the transcript, oldest first. A message's later
    lines carry no prefix and belong to the message above them."""
    out: list[tuple[str, list[str]]] = []
    for line in (history or "").splitlines():
        m = re.match(r"^(Client|You|Agent):\s?(.*)$", line)
        if m:
            if out and out[-1][0] == m.group(1):
                out[-1][1].append(m.group(2))
            else:
                out.append((m.group(1), [m.group(2)]))
        elif out:
            out[-1][1].append(line)
    return out


# --- FIX 1: the name ---------------------------------------------------------

_ASKS_CLIENT_NAME = re.compile(
    r"\b(?:may|can|could)\s+i\s+(?:please\s+)?(?:know|have|get|ask(?:\s+for)?)\s+(?:for\s+)?your\s+(?:full\s+)?name\b"
    r"|\bwhat(?:'s|’s|\s+is)\s+your\s+(?:full\s+)?name\b"
    r"|\b(?:could|can|may|would)\s+you\s+(?:please\s+|kindly\s+)?(?:share|tell\s+(?:me|us)|give\s+(?:me|us)|let\s+(?:me|us)\s+know)\s+your\s+(?:full\s+)?name\b"
    r"|\b(?:please\s+)?(?:share|tell\s+(?:me|us)|give\s+(?:me|us))\s+your\s+(?:full\s+)?name\b"
    r"|\bhow\s+(?:may|should|can)\s+i\s+address\s+you\b",
    re.IGNORECASE,
)
# "Yes, i am mina here" / "this is Mina" / "Mina here", with nothing else in the clause.
_SAYS_NAME = re.compile(
    r"^\W*(?:(?:yes|yeah|ya|hi|hello|hey|ok(?:ay)?|sure)[\s,!.]+)*"
    r"(?:(?:i\s*am|i'?m|im|this\s+is|it'?s|my\s+name\s+is|my\s+name'?s|name\s*:?)\s+)?"
    r"(?P<name>[^\W\d_][\w'’.-]*(?:\s+[^\W\d_][\w'’.-]*){0,3}?)(?:\s+here)?\s*$",
    re.IGNORECASE,
)


# One-word replies that are not names, beyond names._NOT_A_NAME: what a client
# (or a helper reporting harm) may say to our name question instead of a name.
_REPLY_NOT_NAME = frozenset(
    "safe unsafe hurt unwell sick hungry tired scared afraid alone fine hdb condo landed "
    "filipino filipina indonesian indonesia myanmar burmese philippines singapore any "
    "urgent urgently asap today tomorrow hmm huh wait hold morning night whatsapp email "
    "helper's maid's switch continue first second another other new hire".split())


def _name_in(text: str) -> str | None:
    from app.graph.names import valid_client_name

    # The first clause only: "Mina. Can I choose a different nationality?"
    clause = re.split(r"[,.!?\n]\s+(?=\S)|\n", (text or "").strip())
    for part in clause[:2]:
        m = _SAYS_NAME.match(part.strip(" .!,"))
        name = valid_client_name(m.group("name")) if m else None
        if name and not any(w.lower().strip(".'’-") in _REPLY_NOT_NAME for w in name.split()):
            return name
    return None


def name_given_in_chat(history: str) -> str | None:
    """The client's own answer to our question for THEIR name, wherever that
    question sat in our message; the latest one wins."""
    found, blocks = None, _blocks(history)
    for (who, said), (nxt, answer) in zip(blocks, blocks[1:]):
        if who == "You" and nxt == "Client" and _ASKS_CLIENT_NAME.search("\n".join(said)):
            for line in answer[:3]:
                name = _name_in(line)
                if name:
                    found = name
                    break
    return found


def held_name(state: dict[str, Any]) -> str | None:
    """The client's name if we hold one: given in this chat, else on their
    employer record, else on their lead. Never the WhatsApp profile label, and
    never one they have told us is wrong."""
    from app.graph.names import valid_client_name

    collected = str((state.get("collected_info") or {}).get("full_name") or "").strip()
    lead = state.get("matched_lead") if isinstance(state.get("matched_lead"), dict) else {}
    lead_name = str(lead.get("full_name") or "").strip()
    push = str(state.get("customer_name") or "").strip().lower()
    candidate_lead = (state.get("lead_kind") or "").strip().lower() == "candidate"
    if (lead_name.lower().startswith("whatsapp lead") or lead_name.lower() == push
            or (candidate_lead and state.get("contact_type") == "employer")):
        lead_name = ""  # a profile label or a helper's name is not the client's name
    removed = str(state.get("name_removed") or "").strip().lower()
    for value in (collected, name_given_in_chat(state.get("history_text") or ""),
                  str(state.get("record_name") or "").strip(), lead_name):
        if not value or value.lower() == _UNANSWERED:
            continue
        name = valid_client_name(value)
        if name and name.lower() != removed:
            return name
    return None


def without_name_question(reply: str, name: str | None) -> str:
    """The reply with any question for the client's own name taken out, when we
    hold it. A sentence that asks something else as well keeps the rest."""
    if not name or not reply or not _ASKS_CLIENT_NAME.search(reply):
        return reply
    lines = []
    for line in reply.split("\n"):
        if not _ASKS_CLIENT_NAME.search(line):
            lines.append(line)
            continue
        kept = [s for s in re.split(r"(?<=[.!?;])\s+", line) if not _ASKS_CLIENT_NAME.search(s)]
        text = " ".join(kept).rstrip()
        if text.endswith(";"):
            text = text[:-1] + "."
        if text:
            lines.append(text)
    out = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    if not re.sub(r"\W", "", out):
        return f"Thanks, {name.split()[0]}. How can I help you?"
    return out


# --- FIX 2: a request or a how-to about a service ----------------------------

_HOW_TO = re.compile(
    r"\bhow\s+(?:do|does|to|can|could|should|would|shall)\b[^?\n]{0,30}?\b"
    r"(?:go(?:es|ing)?\s+about|go\s+through|start|begin|proceed|apply|arrange|get\s+started|"
    r"hire|transfer|renew|replace|register|work)\b"
    r"|\bhow\s+(?:do|does|will)\s+(?:it|this|that)\s+(?:go(?:es)?|work)\b"
    r"|\b(?:able\s+to|can\s+you|could\s+you|please|pls|kindly)?\s*guide\s+me\b"
    r"|\bwalk\s+me\s+through\b"
    r"|\bwhat\s+(?:is|are|'s)\s+the\s+(?:next\s+)?(?:process|procedures?|steps?)\b"
    r"|\bwhat\s+(?:do|should|must)\s+i\s+(?:need\s+to\s+)?do\b"
    r"|\bwhere\s+(?:do|should|can)\s+i\s+(?:start|begin)\b",
    re.IGNORECASE,
)
_ASKS_FOR_IT = re.compile(
    r"\b(?:looking|look)\s+(?:for|into|to|at)\b|\b(?:want|wants|need|needs|wish|plan(?:ning)?|like|hoping|keen|interested)\b"
    r"|\b(?:enquir\w*|inquir\w*)\b|\bcan\s+(?:i|you|we)\b|\bhelp\s+(?:me|us)\b",
    re.IGNORECASE,
)
_NEW_HIRE_WORDS = re.compile(
    r"\bnew\s+(?:hire|hiring)\b|\bhir(?:e|ing)\b[^.?!\n]{0,30}\b(?:helper|maid|mdw|fdw|domestic\s+worker)s?\b"
    r"|\b(?:looking\s+for|need|want|get)\s+(?:a\s+|an\s+|one\s+|any\s+)?(?:new\s+)?"
    r"(?:(?:filipin[ao]|indonesian|myanmar|burmese)\s+)?(?:helper|maid)s?\b",
    re.IGNORECASE,
)
_OWN_HELPER_IN = re.compile(
    r"\b(?:bring(?:ing)?\s+in|direct(?:ly)?)\s+(?:my\s+|our\s+)?(?:own\s+)?(?:helper|maid)\b"
    r"|\bdirect(?:ly)?\s+hir\w*\b", re.IGNORECASE)


def service_in(message: str) -> str | None:
    """The one of our services this message names, or None. `transfer` is the
    bare word; resolve_service makes it the employer's."""
    from app.graph.nodes.intent_classifier import _named_service

    text = message or ""
    if _OWN_HELPER_IN.search(text):
        return "direct_hiring"
    named = _named_service(text)
    if named:
        return named
    if re.search(r"\breplacing\b", text, re.IGNORECASE):
        return "replacement"
    return "new_hiring" if _NEW_HIRE_WORDS.search(text) else None


def asks_how_to(message: str) -> bool:
    return bool(_HOW_TO.search(message or ""))


def service_request(message: str) -> str | None:
    """The service this message asks for, or asks how to go about; None for a
    specific question that only mentions one ("can my niece stay with us while
    we replace the helper?")."""
    service = service_in(message)
    if not service:
        return None
    text = message or ""
    if asks_how_to(text):
        return service
    # A question that is not a how-to is a question, whatever it mentions.
    if "?" in text and not re.search(r"\b(?:can|could)\s+(?:i|you|we)\s+(?:help|arrange|request|get|have|hire)\b", text, re.I):
        return None
    return service if _ASKS_FOR_IT.search(text) else None


# --- FIX 3: a fresh enquiry --------------------------------------------------

_COMPLAINT_LEVELS_HELD = {"P1", "P2"}


def serious_case_open(payload: dict[str, Any]) -> bool:
    """A P1 or P2 complaint is open on this chat."""
    from app.services import ticket as ticket_service

    for key, row in (payload.get("blocked_topics") or {}).items():
        if not isinstance(row, dict):
            continue
        if key == "dispute_assault" or (
                key == ticket_service.HELPER_COMPLAINT
                and str(row.get("complaint_level") or "") in _COMPLAINT_LEVELS_HELD):
            return True
    return False


def enquiry_closed(values: dict[str, Any], topics: dict | None, completed: dict | None,
                   topic_key: str | None) -> bool:
    """The collection in memory has already become a ticket."""
    if not topic_key:
        return False
    if topic_key in (topics or {}):
        return True
    done = (completed or {}).get(topic_key) if isinstance(completed, dict) else None
    if not isinstance(done, dict):
        return False
    return (values.get("restarted_topics") or {}).get(topic_key) != done.get("ticket_number")


def opens_fresh(history: str, message: str, live_service: str | None, contact: str | None) -> bool:
    """The client greets us and asks for a DIFFERENT service from the one in
    memory: a new enquiry, however recent the old one. Live, 29 Dec 2026: the
    chat had been cleared on the client's phone (which we cannot see), "Hi" and
    a new request followed two hours after an unconfirmed enquiry, and its
    answers were listed back under the new service."""
    from app.graph.guards import greeting_only, without_greeting
    from app.services import ticket as ticket_service

    if not live_service:
        return False
    blocks = _blocks(history)
    lines = [ln for ln in (message or "").splitlines() if ln.strip()]
    trailing = blocks[-1][1] if blocks and blocks[-1][0] == "Client" else []
    # ...or the greeting they sent just before our last message ("Hi" -> "Hi,
    # good to hear from you" -> the request).
    before = blocks[-2][1] if len(blocks) > 1 and blocks[-2][0] == "Client" and blocks[-1][0] != "Client" else []
    greeted = (any(greeting_only(ln) for ln in [*trailing, *lines])
               or (bool(lines) and without_greeting(lines[0]) != lines[0].strip())
               or (bool(before) and all(greeting_only(ln) for ln in before if ln.strip())))
    if not greeted:
        return False
    said = "\n".join([*trailing, message or ""])
    service = service_in(message or "") or service_in(said)
    if not service or not (_ASKS_FOR_IT.search(said) or asks_how_to(said) or len(said.split()) <= 12):
        return False
    return ticket_service.resolve_service(service, contact) != ticket_service.resolve_service(live_service, contact)


def _parse_time(value: Any) -> datetime | None:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def idle_too_long(payload: dict[str, Any], last_turn_at: Any, now: datetime | None = None) -> bool:
    """No message for FRESH_ENQUIRY_IDLE_HOURS."""
    if FRESH_ENQUIRY_IDLE_HOURS <= 0:
        return False
    hours = payload.get("hours_since_last_message")
    if hours is None:
        at = _parse_time(last_turn_at)
        if at is None:
            return False
        hours = ((now or datetime.now(timezone.utc)) - at).total_seconds() / 3600
    return float(hours) >= FRESH_ENQUIRY_IDLE_HOURS


def fresh_patch(values: dict[str, Any], message: str) -> dict[str, Any]:
    """The state a fresh enquiry starts from: the client's name and nothing else
    from the old one. Complaint keys are never touched."""
    from app.graph.state import RESET_KEY

    name = str((values.get("collected_info") or {}).get("full_name") or "").strip()
    kept = {"full_name": name} if name and name.lower() != _UNANSWERED else {}
    first = next((ln.strip() for ln in (message or "").splitlines() if ln.strip()), "")
    return {
        "collected_info": {RESET_KEY: True, **kept},
        "asked_field_counts": {RESET_KEY: True},
        "service_type": None,
        "intent": "",
        "collected_service": None,
        # The extractor reads the chat from this message on, so nothing said for
        # the old enquiry can be read back into the new one.
        "collected_since": first or None,
        "fresh_enquiry": True,
        "last_question": None,
        "missing_field_keys": [],
        "confirmation": None,
        "question_style": None,
        "kb_gap_offer": None,
        "topic_switch_offer": None,
        "pending_action": None,
        "helpers_named": [],
        "dropped_services": [],
    }


def fresh_enquiry_reset(values: dict[str, Any], payload: dict[str, Any], last_turn_at: Any) -> dict[str, Any]:
    """What to apply before the turn when it starts a new enquiry, else {}."""
    if not FRESH_ENQUIRY_RESET or not values:
        return {}
    live = values.get("collected_service") or values.get("service_type")
    held = {k: v for k, v in (values.get("collected_info") or {}).items() if k != "full_name" and v}
    if not (live or held or values.get("last_question") or values.get("topic_switch_offer")):
        return {}
    if serious_case_open(payload):
        return {}
    message = payload.get("incoming_text") or ""
    contact = payload.get("contact_type")
    if idle_too_long(payload, last_turn_at) or opens_fresh(
            payload.get("history_text") or "", message, live, contact):
        return fresh_patch(values, message)
    return {}


# --- FIX 8: how many children, and how old -----------------------------------

_WORD_NUM = {w: i for i, w in enumerate(
    "zero one two three four five six seven eight nine ten".split())}
_NUM = r"(?:\d{1,2}(?:\.5)?|one|two|three|four|five|six|seven|eight|nine|ten)"
_UNIT = r"(?:\s*-?\s*(?P<unit>years?|yrs?|yr|yo|y/o|months?|mths?|mos?|weeks?|wks?)(?:\s*-?\s*olds?)?)?"
_CHILD = r"(?:kids?|child(?:ren|rens|s)?|boys?|girls?|sons?|daughters?|bab(?:y|ies)|toddlers?|infants?)"
_CHILD_COUNT = re.compile(rf"\b(?P<n>{_NUM})\s+(?:\w+\s+)?{_CHILD}\b", re.IGNORECASE)
_AGE = re.compile(rf"(?<![\w$.])(?P<num>{_NUM})(?![\w.]){_UNIT}|(?<![\w$.])(?P<num2>\d{{1,2}})(?P<unit2>yo|y|m|mths?|yrs?)\b", re.IGNORECASE)
CHILD_KEYS = ("children_detail",)


def _value(num: str) -> float:
    return float(_WORD_NUM.get(num.lower(), num) if num.lower() in _WORD_NUM else num)


def _show(num: float) -> str:
    return str(int(num)) if num == int(num) else str(num)


def parse_children(text: str) -> dict[str, Any] | None:
    """{"count", "ages", "sure"} from an answer to "how many children, and how
    old are they?". `sure` is False when the numbers can be read two ways; None
    when the answer holds no number at all."""
    body = re.sub(r"\s+", " ", (text or "").strip())
    count_m = _CHILD_COUNT.search(body)
    # "2 year old son" is an age, not two sons.
    if count_m and re.match(rf"\s*{_NUM}\s*-?\s*(?:year|yr|month|mth|week)", count_m.group(0), re.I):
        count_m = None
    rest = body if count_m is None else body[:count_m.start()] + " " + body[count_m.end():]
    found = []
    for m in _AGE.finditer(rest):
        num, unit = m.group("num") or m.group("num2"), (m.group("unit") or m.group("unit2") or "")
        found.append((_value(num), unit.lower()))
    if count_m is not None:
        n = int(_value(count_m.group("n")))
        ages = found
        sure = not ages or len(ages) == n
        return {"count": n, "ages": ages, "sure": sure}
    if not found:
        return None
    head, tail = found[0], found[1:]
    # The question asks the count first, so "1, 1 years old" and "2, 3 and 5".
    if not head[1] and head[0] == int(head[0]) and head[0] >= 1:
        if not tail:
            return {"count": int(head[0]), "ages": [], "sure": True}
        if len(tail) == int(head[0]):
            return {"count": int(head[0]), "ages": tail, "sure": True}
    if head[1] and not tail:
        return {"count": 1, "ages": found, "sure": True}   # "3 years old"
    return {"count": None, "ages": found, "sure": False}


def _age_text(ages: list[tuple[float, str]]) -> str:
    # A unit written once at the end covers the ages before it.
    unit = next((u for _, u in reversed(ages) if u), "")
    parts = []
    for num, own in ages:
        u = own or unit
        months = u.startswith("m")
        weeks = u.startswith("w")
        parts.append(_show(num) + (" months" if months else " weeks" if weeks else ""))
    return parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1]


def children_value(parsed: dict[str, Any]) -> str:
    n = parsed["count"]
    text = f"{n} child" if n == 1 else f"{n} children"
    return f"{text}, aged {_age_text(parsed['ages'])}" if parsed["ages"] else text


def ambiguous_children_line(answer: str) -> str:
    """Said before the next question when the numbers can be read two ways."""
    return (f"I've noted \"{re.sub(chr(10), ' ', answer).strip()[:80]}\" for your children - "
            "if I have the number or the ages wrong, just tell me.")


_YOUR_CHILDREN = re.compile(rf"\b(?P<lead>your\s+)(?P<n>{_NUM})\s+(?P<noun>kids|kid|children|child)\b", re.IGNORECASE)


def with_right_child_count(reply: str, value: Any) -> str:
    """'your 2 children' in a reply, when the client has one."""
    m = re.match(r"^(\d+)\s+child", str(value or ""))
    if not m or not reply:
        return reply
    n = int(m.group(1))

    def fix(hit: re.Match) -> str:
        if int(_value(hit.group("n"))) == n:
            return hit.group(0)
        noun = "child" if n == 1 else "children"
        return f"{hit.group('lead')}{noun}" if n == 1 else f"{hit.group('lead')}{n} {noun}"

    return _YOUR_CHILDREN.sub(fix, reply)


# --- FIX 6: an answer already in the chat ------------------------------------

_HOME_TYPE = (
    (re.compile(r"\bhdb\b(?:\s*(?:\d\s*-?\s*(?:room|rm)s?|flat|maisonette))?", re.I), None),
    (re.compile(r"\bcondo(?:minium)?\b", re.I), "condo"),
    (re.compile(r"\b(?:landed|terrace|semi-?d|bungalow)\b", re.I), "landed property"),
    (re.compile(r"\bprivate\s+apartment\b", re.I), "private apartment"),
)
_BEDS = re.compile(rf"\b({_NUM})\s*(?:bed\s*rooms?|bed\s*rms?|br)\b", re.I)
_BATHS = re.compile(rf"\b({_NUM})\s*(?:bath\s*rooms?|toilets?|baths?)\b", re.I)
_HOUSEHOLD = re.compile(
    rf"\b(?:family\s+of\s+{_NUM}|{_NUM}\s+(?:of\s+us|people|persons|pax|family\s+members|adults?)\b[^.?!\n]{{0,60}})",
    re.I)
_NO_PETS = re.compile(r"\b(?:no|don'?t\s+have(?:\s+any)?|do\s+not\s+have(?:\s+any)?|without)\s+pets?\b", re.I)
_HAS_PET = re.compile(rf"\b(?:(?:have|has|with|got|and)\s+)?(?:a|an|{_NUM}|my|our)\s+(?:\w+\s+)?(dogs?|cats?|rabbits?|hamsters?|birds?|parrots?)\b", re.I)
_NATIONALITY = {"PH": "Filipino", "ID": "Indonesian", "MM": "Myanmar"}


def given_answers(words: str, keys: set[str]) -> dict[str, str]:
    """Answers the client's own words for THIS enquiry state outright. Only what
    is unambiguous; anything else is left to be asked."""
    from app.services.lead import nationality_named_in

    out: dict[str, str] = {}
    text = words or ""
    if "home_type" in keys:
        hits = []
        for pattern, label in _HOME_TYPE:
            m = pattern.search(text)
            if m:
                hits.append(label or re.sub(r"\s+", " ", m.group(0)))
        if len(hits) == 1:
            out["home_type"] = hits[0]
    if "home_size" in keys:
        beds, baths = _BEDS.search(text), _BATHS.search(text)
        if beds and baths:
            out["home_size"] = f"{beds.group(1)} bedrooms, {baths.group(1)} bathrooms"
    if "household" in keys:
        m = _HOUSEHOLD.search(text)
        if m:
            out["household"] = m.group(0).strip(" ,")
    if "pets" in keys:
        if _NO_PETS.search(text):
            out["pets"] = "no"
        else:
            m = _HAS_PET.search(text)
            if m:
                out["pets"] = f"yes - {m.group(0).strip()}"
    if "preferred_nationality" in keys:
        code = nationality_named_in(text)
        if code in _NATIONALITY:
            out["preferred_nationality"] = _NATIONALITY[code]
    return out


_WANTS_REPLACEMENT = re.compile(
    r"\breplac(?:e|ing|ement)\b|\b(?:looking\s+for|need|want|get(?:ting)?)\s+(?:a\s+|another\s+)?(?:new|another)\s+(?:helper|maid|one)\b",
    re.IGNORECASE)


def chose_replacement(words: str) -> bool:
    """The client has already said they want a replacement or a new helper."""
    from app.graph.send_back import _NO_NEW

    return bool(_WANTS_REPLACEMENT.search(words or "")) and not _NO_NEW.search(words or "")


# --- The client's words for this enquiry -------------------------------------

def fresh_lines(history: str) -> str:
    """The unanswered client lines a new enquiry opened with ("Hi" / "Myanmar" /
    "Transfer"), from their greeting on; '' when they sent only this message."""
    from app.graph.guards import greeting_only

    blocks = _blocks(history)
    if not blocks or blocks[-1][0] != "Client":
        return ""
    lines = blocks[-1][1]
    start = next((i for i, ln in enumerate(lines) if greeting_only(ln)), None)
    return "" if start is None else "\n".join(f"Client: {ln}" for ln in lines[start:])


def this_enquiry(state: dict[str, Any], switched: bool = False) -> str:
    """The client's own lines for the enquiry in hand, this message included."""
    from app.graph.nodes.info_collector import _history_since

    history = state.get("history_text") or ""
    if switched:
        history = ""
    elif state.get("fresh_enquiry"):
        history = fresh_lines(history)
    else:
        history = _history_since(history, state.get("collected_since"))
    lines = [ln[len("Client:"):].strip() for ln in history.splitlines() if ln.startswith("Client:")]
    return "\n".join([*lines, str(state.get("incoming_text") or "")])
