"""Confirmation before the closing message (16 Dec 2026, CONFIRM_BEFORE_CLOSE).

When an intake has every field it needs, the client is shown what we have and
asked "Is everything correct?" before the closing message (timing, price or
deferral, documents, next steps) and before the ticket is raised. A yes closes
exactly as before; a change is applied and the list shown again; at most two
rounds of changes, then the third closes with a note on the ticket for the team.

Used by info_collector (the list and the reply) and intent_classifier (a bare
"yes" / "ok" / thumbs-up is the confirmation, never a silent acknowledgement).
The wording is PENDING THOMAS APPROVAL. False = the closing on the last answer.
"""
from __future__ import annotations

import re
from typing import Any

from app.config import settings
from app.services import ticket as ticket_service
from app.services.lead import UNANSWERED

CONFIRM_BEFORE_CLOSE_ENABLED = settings.confirm_before_close_enabled

# The intake flows that confirm. Complaints, a request to speak to someone,
# fee and salary enquiries and anything that collects nothing close as before.
CONFIRM_SERVICES = frozenset({
    "new_hiring", "direct_hiring", "replacement", "transfer", "transfer_employer",
    "renewal", "passport_renewal", "home_leave", "candidate_new_hiring", "send_back",
})

# Two rounds of changes; on the third the change is applied and the request closes.
MAX_CHANGE_ROUNDS = 2

# 28 Dec 2026 (CONFIRM_WORDING_V2, Ming Hwee's wording, APPROVED): the question
# under the details list, first list and "Here's what I have now:" list alike.
# The yes/ok/thumbs-up reading (confirms) is unchanged. False = the 16 Dec line.
CONFIRM_WORDING_V2 = settings.confirm_wording_v2
_QUESTION_V1 = 'Is everything correct? Just reply "yes", or tell me what you\'d like to change.'
_QUESTION_V2 = (
    'Please check if the details I gathered above are correct. If everything is accurate, '
    'please type "Yes" for our confirmation. If there is something missing or a point you '
    'would like to rectify, please correct me on it.'
)
QUESTION = _QUESTION_V2 if CONFIRM_WORDING_V2 else _QUESTION_V1
UPDATED = "Updated."
WHAT_TO_CHANGE = "No problem — what would you like to change?"
NOT_PROVIDED = "Not provided"
# The ticket line when the loop limit closed the request.
NOTE_KEY = "confirmation_note"
LOOP_NOTE = ("The client asked for changes while confirming these details - "
             "please check them with the client.")

# Short labels a client reads. Never a field key, never an internal value.
LABELS = {
    "full_name": "Name",
    "requirement": "Help needed",
    "children_detail": "Children",
    "elderly_detail": "Elderly family member",
    "household": "Household",
    "home_type": "Home",
    "home_size": "Bedrooms and bathrooms",
    "helper_room": "Her room",
    "pets": "Pets",
    "pet_detail": "Pet details",
    "helper_in_mind": "Helper in mind",
    "preferred_nationality": "Nationality preferred",
    "helper_profile": "Age and experience",
    "hire_source": "First-timer or experienced",
    "special_requirements": "Special requirements",
    "budget": "Budget",
    "rest_day": "Rest days",
    "start_timeline": "Start date",
    "referral_source": "How you heard about us",
    "referrer_name": "Referred by",
    "email": "Email",
    "helper_name": "Helper's name",
    "helper_nationality": "Helper's nationality",
    "helper_transfer_case": "In Singapore under another employer",
    "notice_clearance": "Notice period",
    "helper_availability": "Start date",
    "helper_contact": "Helper's number",
    "helper_tenure": "Time with you",
    "reason": "Reason",
    "current_helper_exit": "What happens to your current helper",
    "timeline": "Start date",
    "replacement_preferences": "Looking for",
    "transfer_direction": "Type of transfer",
    "permit_expiry": "Work Permit expiry",
    "nationality": "Nationality",
    "passport_expiry": "Passport expiry",
    "leave_dates": "Travel dates",
    "leave_reason": "Reason",
    "employer_name": "Employer's name",
    "employer_contact": "Employer's number",
    "employer_consent": "Employer's consent",
    "availability": "Available from",
    "age": "Age",
    "work_scope": "Work you can do",
    "experience": "Years of experience",
    "experience_field": "Work done before",
    "current_location": "Where you are now",
    "duties_willing": "Extra duties",
    "pet_comfort": "Comfortable with pets",
    "room_sharing": "Room sharing",
    "rest_day_preference": "Rest days",
    "expected_salary": "Salary expected",
    "last_day": "Last day",
}
# The helper's own transfer and her own registration: the "helper" is the client.
_SERVICE_LABELS = {
    "transfer": {"helper_name": "Name", "reason": "Reason for the transfer"},
    # 16 Dec 2026: one word that could mean two things is never a label alone.
    "transfer_employer": {"reason": "Reason for the transfer"},
    "replacement": {"reason": "Reason for the replacement"},
    "home_leave": {"leave_reason": "Reason for the leave", "nationality": "Helper's nationality"},
    "passport_renewal": {"nationality": "Helper's nationality"},
}
# Filled from our records or the conversation, never typed by the client: not shown.
HIDDEN = frozenset({"first_time_hire", "helper_from_us", "contact_number", "requested_by"})
_RECORD_VALUES = re.compile(r"\bplaced with us before\b|\bno placement on record\b|"
                            r"\bthe whatsapp number she is writing from\b", re.I)

_EMOJI_YES = "\U0001F44D\U0001F44C✅\U0001F64F☺\U0001F60A\U0001F642"
_YES_WORDS = (
    r"yes|yeah|yea|yep|yup|ya|yah|yess+|ok|okay|okey|okie|okk+|k|kk|sure|fine|good|great|"
    r"perfect|correct|right|confirmed?|done|alright|all\s+right|noted|thanks|thank\s+you|"
    r"looks?\s+good|all\s+good|all\s+correct|everything\s+(?:is\s+)?(?:correct|fine|good|ok)|"
    r"(?:it'?s|that'?s|thats|its)\s+(?:correct|right|fine|good|ok)|go\s+ahead|proceed"
)
_YES = re.compile(rf"^(?:(?:{_YES_WORDS})[\s,.!]*)+$", re.I)
_NO = re.compile(
    r"^(?:no+|nope|nah|not\s+(?:correct|right)|incorrect|wrong|(?:it'?s|that'?s|thats)\s+wrong|"
    r"(?:there\s+is|there'?s)\s+(?:a\s+)?mistake|mistake|something(?:'?s|\s+is)\s+wrong)"
    r"[\s,.!]*$", re.I)


def _plain(text: str) -> str:
    return re.sub(f"[{_EMOJI_YES}️]", " ", text or "").strip()


def confirms(text: str) -> bool:
    """A reply that says yes and nothing else ("yes", "correct", "ok", 👍)."""
    raw = (text or "").strip()
    if not raw:
        return False
    plain = _plain(raw)
    if not plain:
        return any(ch in raw for ch in _EMOJI_YES)
    return bool(_YES.match(plain))


def denies(text: str) -> bool:
    """A reply that says it is wrong without saying what ("no", "wrong")."""
    return bool(_NO.match(_plain(text)))


def pending(state: dict[str, Any], service: str | None) -> dict[str, Any] | None:
    """The confirmation waiting on the client for this service, or None."""
    conf = state.get("confirmation")
    if (CONFIRM_BEFORE_CLOSE_ENABLED and isinstance(conf, dict) and service
            and conf.get("service") == service and conf.get("status") == "pending"):
        return conf
    return None


def confirmed(state: dict[str, Any], service: str | None) -> bool:
    conf = state.get("confirmation")
    return (isinstance(conf, dict) and conf.get("service") == service
            and conf.get("status") == "confirmed")


def _label(service: str, key: str) -> str:
    return (_SERVICE_LABELS.get(service, {}).get(key) or LABELS.get(key)
            or key.replace("_", " ").capitalize())


def _tidy(key: str, value: Any) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    if text.lower() == UNANSWERED:
        return NOT_PROVIDED
    # "no - she is in Myanmar, not in Singapore" is our filing of a yes/no answer.
    if key == "helper_transfer_case":
        m = re.match(r"^(yes|no)\b", text, re.I)
        if m:
            return m.group(1).capitalize()
    # "worked in Singapore before (to be hired from overseas)": the bracket is ours.
    text = re.sub(r"\s*\([^)]*\)", "", text).strip()
    return text[:1].upper() + text[1:] if text else NOT_PROVIDED


def own_words(key: str, value: str, said: dict[str, Any] | None) -> str | None:
    """The client's own words for this value, if we hold them for exactly this
    value (a quote for a value since changed is never shown)."""
    entry = (said or {}).get(key) if CONFIRM_BEFORE_CLOSE_ENABLED else None
    if (isinstance(entry, dict) and str(entry.get("said") or "").strip()
            and re.sub(r"\s+", " ", str(entry.get("value") or "")).strip()
            == re.sub(r"\s+", " ", value).strip()):
        return str(entry["said"]).strip()
    return None


def shown_items(service: str, collected: dict[str, Any], asked: dict[str, Any],
                said: dict[str, Any] | None = None) -> list[tuple[str, str]]:
    """(label, value) for each detail the client gave or was asked for, in the
    order the flow asks them. Record-filled values and fields never reached are
    left out; a field asked and not answered reads "Not provided". A value is
    shown in the client's own words where we hold them ("HDB 4 room", not the
    office's bucket "HDB 4-5 room"); the ticket keeps the filed value."""
    items: list[tuple[str, str]] = []
    for field in ticket_service.applicable_fields(service, collected):
        key = field.key
        if key in HIDDEN:
            continue
        value = str(collected.get(key) or "").strip()
        if not value and field.optional and not int((asked or {}).get(key, 0) or 0):
            continue
        if value and _RECORD_VALUES.search(value):
            continue
        words = own_words(key, value, said) if value else None
        items.append((_label(service, key),
                      _tidy(key, words or value) if value else NOT_PROVIDED))
    return items


def _first_name(collected: dict[str, Any]) -> str:
    name = str(collected.get("full_name") or "").strip()
    if not name or name.lower() == UNANSWERED:
        return ""
    first = name.split()[0]
    return first[:1].upper() + first[1:] if first.islower() else first


def summary_message(service: str, collected: dict[str, Any], asked: dict[str, Any],
                    lead: str = "", said: dict[str, Any] | None = None) -> str:
    """The confirmation list: 'Thanks, <Name>. Here's what I have:' (or
    'Updated.'), the numbered details, then the question."""
    name = _first_name(collected)
    head = lead or (f"Thanks, {name}. Here's what I have:" if name else "Thanks. Here's what I have:")
    if lead:
        head = f"{lead} Here's what I have now:"
    lines = [f"{i}. {label}: {value}"
             for i, (label, value) in enumerate(shown_items(service, collected, asked, said), 1)]
    return "\n".join([head, *lines, QUESTION])


def changed_keys(service: str, before: dict[str, Any], after: dict[str, Any]) -> list[str]:
    """The shown details whose value this turn changed (a "Not provided" filled in counts)."""
    out = []
    for field in ticket_service.fields_for(service):
        key = field.key
        if key in HIDDEN:
            continue
        old = re.sub(r"\s+", " ", str(before.get(key) or "")).strip().lower()
        new = re.sub(r"\s+", " ", str(after.get(key) or "")).strip().lower()
        if new and new != old:
            out.append(key)
    return out


# A correction that changes a count ("actually 3 kids") keeps what the client
# did not change (the ages) and carries the new count into any other detail
# that states the old one ("4 adults and 2 kids" -> "4 adults and 3 kids").
# Where another detail gives only a total ("6 people"), the client is asked
# once. Live, 3766, 16 Dec 2026: Children went to "3 kids" (ages dropped) and
# Household stayed "4 adults and 2 kids".
_COUNT = r"(\d+|one|two|three|four|five|six|seven|eight|nine|ten)"
_NUMBER_WORDS = {w: str(i) for i, w in enumerate(
    "zero one two three four five six seven eight nine ten".split())}
_FAMILIES = {
    "kids": r"kids?|child(?:ren)?|boys?|girls?|sons?|daughters?|bab(?:y|ies)|toddlers?|infants?",
    "adults": r"adults?|grown[- ]?ups?",
    "elderly": r"elderly(?:\s+(?:parents?|persons?|people))?|seniors?|grandparents?|grandmas?|grandpas?",
}
_TOTAL = re.compile(rf"\b{_COUNT}\s*(people|persons?|members?|pax|of\s+us)\b|^\s*{_COUNT}\s*$", re.I)
ASK_HOUSEHOLD = "Is your household now {value}?"
ALSO_UPDATED = "Updated. I've also changed {label} to match."
LEFT_AS_IT_WAS = "No problem."


def _num(text: str) -> int | None:
    text = (text or "").lower()
    if text.isdigit():
        return int(text)
    return int(_NUMBER_WORDS[text]) if text in _NUMBER_WORDS else None


def _count_in(text: str, family: str) -> re.Match | None:
    return re.search(rf"\b{_COUNT}\s+(?:{_FAMILIES[family]})\b", text or "", re.I)


def _bare_count(text: str) -> tuple[str, int] | None:
    """("kids", 3) for a value that is only a count ("3 kids", "three children")."""
    t = re.sub(r"^(?:actually|now|it'?s|its|we\s+have|i\s+have|there\s+are)\s+", "",
               (text or "").strip(" .!"), flags=re.I)
    for family, nouns in _FAMILIES.items():
        m = re.fullmatch(rf"{_COUNT}\s+(?:{nouns})", t, re.I)
        if m and _num(m.group(1)) is not None:
            return family, _num(m.group(1))
    return None


def _replace_count(text: str, m: re.Match, new: int) -> str:
    return text[:m.start(1)] + str(new) + text[m.end(1):]


def reconcile(service: str, previous: dict[str, Any], collected: dict[str, Any],
              changed: list[str], said: dict[str, Any] | None,
              before_said: dict[str, Any] | None = None) -> dict[str, Any]:
    """What a count correction means for the rest of the list.
    Returns {"values": {key: value}, "said": {key: {"value", "said"}},
    "also": [label], "ask": {"key", "value"} | None}. `before_said` holds the
    client's words as they stood before this turn; `said` includes this turn's."""
    before_said = said if before_said is None else before_said
    out: dict[str, Any] = {"values": {}, "said": {}, "also": [], "ask": None}
    shown = [f.key for f in ticket_service.applicable_fields(service, collected) if f.key not in HIDDEN]
    for key in changed:
        old, new = str(previous.get(key) or ""), str(collected.get(key) or "")
        old_quote = own_words(key, old, before_said) or old
        new_quote = own_words(key, new, said) or new
        bare = _bare_count(new) or _bare_count(new_quote)
        family = old_n = new_n = None
        if bare:
            family, new_n = bare
            m = _count_in(old_quote, family) or _count_in(old, family)
            if m is None:
                continue
            old_n = _num(m.group(1))
            if old_n is None or old_n == new_n:
                continue
            # Keep what the client did not change: "2 kids aged 3 and 6" -> "3 kids aged 3 and 6".
            mv = _count_in(old, family)
            mq = _count_in(old_quote, family)
            words = _replace_count(old_quote, mq, new_n) if mq else new
            if _count_in(new, family) and not _bare_count(new):
                value = new                              # the extractor kept the rest itself
            else:
                value = _replace_count(old, mv, new_n) if mv else words
            out["values"][key] = value
            out["said"][key] = {"value": value, "said": words}
        else:
            for fam in _FAMILIES:
                mo = _count_in(old_quote, fam) or _count_in(old, fam)
                mn = _count_in(new_quote, fam) or _count_in(new, fam)
                if mo and mn and _num(mo.group(1)) != _num(mn.group(1)):
                    family, old_n, new_n = fam, _num(mo.group(1)), _num(mn.group(1))
                    break
            if family is None or old_n is None or new_n is None:
                continue
        # The same count stated in another detail moves with it.
        for other in shown:
            if other == key or other in changed or other in out["values"]:
                continue
            value = str(collected.get(other) or "")
            quote = own_words(other, value, said) or ""
            mq, mv = _count_in(quote, family), _count_in(value, family)
            if (mq and _num(mq.group(1)) == old_n) or (mv and _num(mv.group(1)) == old_n):
                words = _replace_count(quote, mq, new_n) if mq and _num(mq.group(1)) == old_n else ""
                if mv and _num(mv.group(1)) == old_n:
                    updated = _replace_count(value, mv, new_n)
                else:
                    # The filed value is only a total ("6"): the client's own
                    # breakdown, with the new count, says it better.
                    updated = words or value
                out["values"][other] = updated
                out["said"][other] = {"value": updated, "said": words or updated}
                out["also"].append(_label(service, other))
            elif other == "household" and family in ("kids", "elderly") and not mq and not mv \
                    and out["ask"] is None:
                total = _TOTAL.search(quote) or _TOTAL.search(value)
                n = _num(total.group(1) or total.group(3) or "") if total else None
                if n is not None:
                    word = total.group(2) or "people"
                    out["ask"] = {"key": other, "value": f"{n + new_n - old_n} {word}"}
    return out
