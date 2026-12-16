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

QUESTION = 'Is everything correct? Just reply "yes", or tell me what you\'d like to change.'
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
    "preferred_nationality": "Nationality preferred",
    "helper_profile": "Age and experience",
    "hire_source": "Experience",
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
    "current_helper_exit": "Current helper",
    "timeline": "Start date",
    "replacement_preferences": "Looking for",
    "transfer_direction": "Looking for",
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
    "experience": "Experience",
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


def shown_items(service: str, collected: dict[str, Any], asked: dict[str, Any]) -> list[tuple[str, str]]:
    """(label, value) for each detail the client gave or was asked for, in the
    order the flow asks them. Record-filled values and fields never reached are
    left out; a field asked and not answered reads "Not provided"."""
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
        items.append((_label(service, key), _tidy(key, value) if value else NOT_PROVIDED))
    return items


def _first_name(collected: dict[str, Any]) -> str:
    name = str(collected.get("full_name") or "").strip()
    if not name or name.lower() == UNANSWERED:
        return ""
    first = name.split()[0]
    return first[:1].upper() + first[1:] if first.islower() else first


def summary_message(service: str, collected: dict[str, Any], asked: dict[str, Any],
                    lead: str = "") -> str:
    """The confirmation list: 'Thanks, <Name>. Here's what I have:' (or
    'Updated.'), the numbered details, then the question."""
    name = _first_name(collected)
    head = lead or (f"Thanks, {name}. Here's what I have:" if name else "Thanks. Here's what I have:")
    if lead:
        head = f"{lead} Here's what I have now:"
    lines = [f"{i}. {label}: {value}"
             for i, (label, value) in enumerate(shown_items(service, collected, asked), 1)]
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
