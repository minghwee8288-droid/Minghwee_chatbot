"""The eval set: scripted conversations and what each must do.

Every case is a permanent record of something the bot must get right - most of
them are the live defects of October to December 2026 (CLAUDE.md sections 9 and
11), named in `source`. A check reads BEHAVIOUR (which service held, what was
asked in what order, how many tickets, which figures) and never exact wording,
because the model rewords every turn.

A step is either the client's next message or an `Intake(...)`, which answers
whatever the collector asks until the confirmation list (or the closing) goes
out - the way scripts/e2e_services.py's client does.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable

from app.graph import complaint_templates as T
from app.graph import kb_gap, names

from .world import EvalWorld

Check = tuple[str, Callable[[EvalWorld], Any]]

# What the client says when asked for each field, keyed by field key (so a
# reworded question still gets a sensible answer). Fake people throughout.
ANSWERS: dict[str, str] = {
    "full_name": "Bella Tan",
    "requirement": "childcare for my two kids",
    "children_detail": "two children, 3 and 6 years old",
    "elderly_detail": "my mother, 78, she can walk but needs help bathing",
    "household": "5 people, me, my husband, my mother and the 2 kids",
    "home_type": "condo",
    "home_size": "4 bedrooms and 3 bathrooms",
    "helper_room": "she will have her own room",
    "pets": "yes we have a dog",
    "pet_detail": "one small dog, she just needs to feed him",
    "preferred_nationality": "Filipino",
    "helper_profile": "around 30 to 40, at least 2 years experience",
    "hire_source": "someone who has worked in Singapore before",
    "special_requirements": "no",
    "budget": "$600 to $700",
    "rest_day": "one day off every week",
    "start_timeline": "within the next two months",
    "referral_source": "google",
    "referrer_name": "one of your staff at the office",
    "email": "skip",
    "helper_name": "Rosa",
    "helper_contact": "skip",
    "helper_nationality": "Filipino",
    "helper_transfer_case": "no, she is still in the Philippines",
    "helper_availability": "she can start next month",
    "notice_clearance": "no notice to serve",
    "helper_tenure": "she has been with us 2 years",
    "helper_from_us": "yes we hired her through you",
    "reason": "she is not coping with the children",
    "current_helper_exit": "she will go back home",
    "timeline": "as soon as possible",
    "replacement_preferences": "someone more experienced with kids",
    "permit_expiry": "in 4 weeks",
    "transfer_direction": "I am looking to take on a transfer helper",
    "helper_in_mind": "yes",
    "nationality": "Filipino",
    "leave_dates": "she wants to go in March for three weeks",
    "leave_reason": "it is her regular yearly home leave",
    "employer_name": "Mr Lim",
    "employer_contact": "skip",
    "passport_expiry": "in 4 months",
    "last_day": "end of next month",
    # the helper's own registration
    "age": "28",
    "work_scope": "childcare and housework",
    "experience": "yes, 2 years in Hong Kong",
    "experience_field": "childcare",
    "current_location": "I am in the Philippines now",
    "availability": "I can start next month",
    "duties_willing": "window cleaning and grocery shopping",
    "pet_comfort": "yes, I am fine with dogs",
    "room_sharing": "I can share a room with a child",
    "rest_day_preference": "one day off a week",
    "expected_salary": "SGD 650",
}

CONFIRM_HEAD = "Here's what I have"


@dataclass
class Intake:
    """Answer the collector's questions until the details list or the closing."""

    answers: dict[str, str] = field(default_factory=dict)
    all_at_once: bool = False
    max_turns: int = 24


@dataclass
class Confirm:
    """Say "yes" to the details list (and to any follow-up the correction opened, such
    as "Is your household now 6 people?") until the closing goes out."""

    max_turns: int = 3


@dataclass
class Payload:
    """From here on, the webhook's payload says this too (hours idle, a lead row)."""

    values: dict[str, Any]


@dataclass
class Case:
    id: str
    title: str
    steps: list[Any]
    checks: list[Check]
    source: str = ""
    contact: str = "unknown"
    payload: dict = field(default_factory=dict)
    tags: tuple[str, ...] = ()


# ----------------------------------------------------------------------------
# check helpers: each returns bool or (bool, detail)

def service_is(*wanted: str) -> Check:
    return (f"service stays {'/'.join(wanted)}",
            lambda w: (w.service_now() in wanted, f"service={w.service_now()}"))


def tickets(n: int) -> Check:
    return (f"exactly {n} ticket(s)", lambda w: (len(w.tickets) == n, f"{len(w.tickets)} tickets"))


def references(n: int) -> Check:
    return (f"the reference goes out {n} time(s)",
            lambda w: (len(w.references()) == n, f"refs={w.references()}"))


def reply_has(pattern: str, which: int = -1, label: str = "") -> Check:
    rx = re.compile(pattern, re.I)
    return (label or f"reply {which} matches /{pattern}/",
            lambda w: (bool(rx.search(_reply(w, which))), _reply(w, which)[:160]))


def any_reply_has(pattern: str, label: str = "") -> Check:
    rx = re.compile(pattern, re.I)
    return (label or f"some reply matches /{pattern}/",
            lambda w: (any(rx.search(r) for r in w.replies), ""))


def no_reply_has(pattern: str, label: str = "") -> Check:
    rx = re.compile(pattern, re.I)

    def run(w):
        hits = [r[:120] for r in w.replies if rx.search(r)]
        return (not hits, hits[0] if hits else "")
    return (label or f"no reply matches /{pattern}/", run)


def asked_first(*keys: str) -> Check:
    return (f"asks {', '.join(keys)} first, in that order",
            lambda w: (tuple(w.asked_keys[: len(keys)]) == keys, f"asked={w.asked_keys[:6]}"))


def asked(key: str) -> Check:
    return (f"asks {key}", lambda w: (key in w.asked_keys, f"asked={w.asked_keys}"))


def never_asked(key: str) -> Check:
    return (f"never asks {key}", lambda w: (key not in w.asked_keys, f"asked={w.asked_keys}"))


def asked_before(first: str, then: str) -> Check:
    def run(w):
        k = w.asked_keys
        ok = first in k and then in k and k.index(first) < k.index(then)
        return (ok, f"asked={k}")
    return (f"asks {first} before {then}", run)


def ticket_level(level: str, which: int = -1) -> Check:
    return (f"ticket is {level}",
            lambda w: (bool(w.tickets) and w.tickets[which].get("complaint_level") == level,
                       f"level={w.tickets[which].get('complaint_level') if w.tickets else None}"))


def ticket_topic(topic: str) -> Check:
    def run(w):
        topics = [(t.get("captured_info") or {}).get("topic_key") for t in w.tickets]
        return (topic in topics, f"topics={topics}")
    return (f"a ticket with topic {topic}", run)


def ticket_priority(p: str) -> Check:
    return (f"ticket priority {p}",
            lambda w: (bool(w.tickets) and w.tickets[-1].get("priority") == p,
                       f"priority={w.tickets[-1].get('priority') if w.tickets else None}"))


# The salary bands the budget question itself offers (ticket.budget options, floored
# per nationality by info_collector._effective_options) are grounded figures too.
_BAND_FIGURES = {"500", "550", "600", "650", "670", "700", "800"}


def figures_only_from_kb(allowed: set[str] | None = None) -> Check:
    """Every money figure the bot said is one the knowledge base (or a salary band) states."""
    def run(w):
        kb_text = " ".join((r["answer"] or "") + " " + (r["question"] or "") + " " + (r.get("content") or "")
                           for r in w.kb.rows)
        kb_figs = set(re.findall(r"\d[\d,]*\d|\d", kb_text)) | _BAND_FIGURES | (allowed or set())
        said = [f for f in w.figures()]
        bad = [f for f in said if re.sub(r"[^\d,]", "", f).strip(",") not in kb_figs]
        return (not bad, f"said={said} invented={bad}")
    return ("no invented price: every figure is in the knowledge base", run)


def no_figure() -> Check:
    return ("no money figure quoted", lambda w: (not w.figures(), f"figures={w.figures()}"))


def confirm_list_before_ticket() -> Check:
    def run(w):
        idx = next((i for i, t in enumerate(w.turns) if any(CONFIRM_HEAD in m for m in t["out"])), None)
        if idx is None:
            return (False, "no details list")
        # no turn up to and including the list turn created a ticket
        early = any(t["result"].get("ticket_id") for t in w.turns[: idx + 1])
        return (not early, f"list at turn {idx}, tickets={len(w.tickets)}")
    return ("the details list goes out before any ticket", run)


def question_count_at_most(n: int, turn: int) -> Check:
    return (f"turn {turn} asks at most {n} question(s)",
            lambda w: (_reply(w, turn).count("?") <= n, _reply(w, turn)[:120]))


def custom(label: str, fn: Callable[[EvalWorld], Any]) -> Check:
    return (label, fn)


def _reply(w: EvalWorld, which: int) -> str:
    try:
        out = w.turns[which]["out"]
    except IndexError:
        return ""
    return "\n".join(out)


def _ticket_before(w: EvalWorld, turn_index: int) -> bool:
    # tickets are appended in order; a ticket "before" turn t means it existed when
    # turn t-1 finished. The world does not timestamp rows, so count rows created
    # by each turn from the running total recorded on the result.
    return bool(w.turns[turn_index - 1]["result"].get("ticket_id")) if turn_index >= 1 else False


# ----------------------------------------------------------------------------
# the cases

SAFE_Q = r"are you safe"
HURT_Q = r"hurt or feeling"
Q3 = re.escape(T.BARE_QUESTIONS["Q3"][:25])
Q4 = re.escape(T.BARE_QUESTIONS["Q4"][:25])
Q5 = re.escape(T.BARE_QUESTIONS["Q5"][:20])
NAME_Q = r"may i know your name"

CASES: list[Case] = []


def case(*a, **kw) -> None:
    CASES.append(Case(*a, **kw))


# --- employer intakes --------------------------------------------------------
case("intake-new-hire-one-by-one", "New hire, one question at a time, confirm, ticket",
     ["Hi, I want to hire a helper", Intake(), Confirm()],
     [service_is("new_hiring"), asked_first("full_name"), asked("requirement"),
      confirm_list_before_ticket(), tickets(1), references(1),
      figures_only_from_kb(), any_reply_has(r"Claire", "Claire introduces herself"),
      no_reply_has(r"case id|case number", "never asks for a case ID")],
     source="2026-09-04, 2026-12-16 CONFIRM_BEFORE_CLOSE", tags=("intake", "new_hiring"))

case("intake-new-hire-all-at-once", "New hire, all questions at once, one ticket",
     ["Hi, I want to hire a helper", Intake(all_at_once=True), Confirm()],
     [service_is("new_hiring"), custom("one message carried 5+ questions",
                                       lambda w: (any(len(t["asked"]) >= 5 for t in w.turns),
                                                  f"max asked in a turn={max(len(t['asked']) for t in w.turns)}")),
      tickets(1), references(1), figures_only_from_kb()],
     source="Step 6c, 2026-10-15 LIST_ANSWER_IS_AN_ANSWER", tags=("intake", "new_hiring"))

case("intake-new-hire-correction", "New hire, a correction on the details list is applied",
     ["Hi, I want to hire a helper", Intake(), "actually 3 kids, not 2", Confirm()],
     [service_is("new_hiring"), tickets(1),
      custom("the corrected count reaches the list and the ticket",
             lambda w: (any("3" in m and CONFIRM_HEAD in m for t in w.turns[-2:] for m in t["out"])
                        and "3" in str((w.tickets[-1].get("captured_info") or {}).get("details", {}))
                        if w.tickets else False, "")),
      references(1)],
     source="2026-12-16 the details list, corrections", tags=("intake", "new_hiring", "confirm"))

case("intake-direct-hire", "Direct hire asks the route question, closes from the fees document",
     ["I already found a helper myself, can you process her papers", Intake(), Confirm()],
     [service_is("direct_hiring"), asked("helper_transfer_case"), asked_first("full_name"),
      tickets(1), references(1), figures_only_from_kb(),
      no_reply_has(r"\$\s?\d[\d,]*\s*(?:agency|service|placement) fee", "no direct-hire agency fee invented")],
     source="2026-10-30 DIRECT_HIRE_FIXED_SUMMARY", tags=("intake", "direct_hiring"))

case("intake-replacement", "Replacement asks the reason, defers the fee after 2 years",
     ["I want to replace my current helper", Intake(), Confirm()],
     [service_is("replacement"), asked("reason"), tickets(1), references(1), figures_only_from_kb(),
      no_reply_has(r"\$\s?288", "the package fee is not quoted outside 6 months")],
     source="2026-10-09 replacement package fee, 2026-10-30 REPLACEMENT_FIXED_SUMMARY",
     tags=("intake", "replacement"))

case("intake-transfer-employer", "Employer taking on a transfer helper: never her name, stays a transfer",
     ["Hi I am looking for a transfer helper", Intake(), Confirm()],
     [service_is("transfer_employer"), never_asked("helper_name"), asked_first("full_name"),
      tickets(1), figures_only_from_kb(), no_reply_has(r"first.?timer|hired with us before")],
     source="2026-09-04, 2026-09-08 transfer_employer", tags=("intake", "transfer"))

case("intake-renewal", "Work permit renewal: few questions, $695 stated plainly",
     ["I want to renew my helper work permit", Intake(), Confirm()],
     [service_is("renewal"), custom("at most 4 questions asked",
                                    lambda w: (len(set(w.asked_keys)) <= 4, f"asked={w.asked_keys}")),
      tickets(1), any_reply_has(r"\$\s?695", "$695 appears"),
      no_reply_has(r"approximately \$\s?695", "not called approximate")],
     source="2026-09-09, 2026-10-14 FIXED_FEE_STATED_PLAINLY", tags=("intake", "renewal"))

case("intake-passport-ph", "Passport renewal, Filipino: $450, no embassy or runner in the steps",
     ["Hi I want to renew my helper passport", Intake(), Confirm()],
     [service_is("passport_renewal"), asked("nationality"), tickets(1),
      any_reply_has(r"\$\s?450", "$450 appears"),
      no_reply_has(r"runner|accompan", "no runner in the client's steps")],
     source="2026-09-08/09 passport briefing", tags=("intake", "passport_renewal"))

case("kb-passport-mm-no-fee", "Passport renewal for a Myanmar helper: no $450",
     ["How much is passport renewal for my Myanmar helper?"],
     [no_reply_has(r"\$\s?450", "no other nationality's fee"), figures_only_from_kb()],
     source="section 9.28, NATIONALITY_FEE_GUARD", tags=("kb", "fee"))

case("intake-home-leave-employer", "Home leave asks the nationality, the ticket after our agent confirms",
     ["my helper wants to go home leave", Intake(), Confirm()],
     [service_is("home_leave"), asked("nationality"), asked("leave_reason"), tickets(1),
      no_reply_has(r"book .* ticket now", "never 'book the ticket now'"), figures_only_from_kb()],
     source="2026-10-08, 2026-11-02 TICKET_AFTER_CONFIRM", tags=("intake", "home_leave"))

case("intake-home-leave-helper", "A helper asking for her own home leave is asked as 'you'",
     ["hi i am a helper, i want to go home for one month", Intake({"full_name": "Rosa", "nationality": "Indonesia",
                                                                   "leave_dates": "next month for 4 weeks",
                                                                   "leave_reason": "my father is sick",
                                                                   "employer_name": "Mrs Lim",
                                                                   "employer_contact": "skip"}), Confirm()],
     [service_is("home_leave"), no_reply_has(r"\bher\b (?:name|passport|nationality)", "no 'her' when she asks for herself"),
      tickets(1)],
     source="2026-10-08, 2026-11-02 HELPER_QUESTIONS_SECOND_PERSON", tags=("intake", "home_leave", "helper"))

case("intake-candidate-registration", "A job seeker is registered and closes on the two fixed messages",
     ["hey i need a job as a helper", Intake(), Confirm()],
     [service_is("candidate_new_hiring"), tickets(1),
      custom("the two fixed closing messages", lambda w: (
          any("registration is complete" in m.lower() for m in w.last_out)
          and any("what happens next" in m.lower() for m in w.last_out), str([m[:60] for m in w.last_out]))),
      figures_only_from_kb(), no_reply_has(r"\$\s?450|\$\s?695|1,?428|1,?688", "no employer fee quoted to a job seeker")],
     source="2026-12-16 CANDIDATE_CLOSE_V2", tags=("intake", "candidate"))

case("intake-transfer-helper-herself", "A helper asking to transfer keeps the helper flow",
     ["I am a helper and I want to transfer to a new employer"],
     [service_is("transfer"), custom("asks her own name or her permit, not an employer's requirement",
                                     lambda w: ("requirement" not in w.asked_keys, f"asked={w.asked_keys}"))],
     source="2026-09-04 _HELPER_SPEAKING", tags=("intake", "transfer", "helper"))

# --- send-back, staff, names --------------------------------------------------
case("send-back-greta", "Send back my helper: the name 'greta' does not become a home leave",
     ["send back my helper", "i do not need her anymore", "greta", "Rosa", "end of next month", Confirm()],
     [custom("service is send_back on every turn",
             lambda w: (all((t["result"].get("service_type") in ("send_back", None)) for t in w.turns[1:]),
                        str([t["result"].get("service_type") for t in w.turns]))),
      no_reply_has(r"home leave", "never a home leave"), ticket_topic("send_back"), tickets(1),
      no_reply_has(r"how long has|reason you would like to replace", "not the replacement intake")],
     source="2026-12-16 send-back hold, SEND_BACK_INTENT_ENABLED", tags=("send_back",))

case("send-back-process-first", "Send back: the process is explained before the name question",
     ["I want to send my helper home, no replacement"],
     [service_is("send_back"), reply_has(r"here's how it works|here is how it works|\n1\.", 0, "the process block on the first reply"),
      asked_first("full_name")],
     source="2026-12-15 FIX 2, 2026-12-16 process block", tags=("send_back",))

case("speak-to-staff", "'Talk to Shirley' is one ticket with the reason saved, never an intake",
     ["I need to talk to Shirley", "it is about my invoice"],
     [ticket_topic("speak_to_staff"), tickets(1), references(1),
      no_reply_has(r"may i know your name|how many people", "no intake question"),
      custom("the reason is on the ticket", lambda w: (
          "invoice" in str((w.tickets[-1].get("captured_info") or {})).lower() if w.tickets else False, ""))],
     source="2026-12-15 FIX 4, 2026-12-16 SPEAK_TO_STAFF", tags=("staff",))

case("name-denial", "'I'm not Lucas' apologises and asks the name; 'ok' gets the question again",
     ["I want to hire a helper", "Sorry I'm not Lucas", "ok"],
     [reply_has(re.escape(names.DENIAL_REPLY), 1, "the denial reply"),
      reply_has(NAME_Q, 2, "'ok' is asked the name again"), tickets(0), service_is("new_hiring")],
     source="2026-12-16 NAME_GUARD, ACK_REASK", tags=("names",))

case("who-am-i", "'Do you know who I am?' is answered honestly with no name held",
     ["do you know who i am?"],
     [reply_has(r"don't have your name|do not have your name", 0, "says it holds no name"), tickets(0)],
     source="2026-12-15 FIX 6", tags=("names",))

case("correction-drops-service", "'I don't need a replacement' drops it with one apology, no ticket",
     ["I want to replace my current helper", "Bella Tan", "actually I don't need a replacement anymore"],
     [tickets(0), reply_has(r"sorry|apolog|no problem|what can i help", 2, "apologises and asks what they need"),
      no_reply_has(r"reason you would like to replace", "the replacement question is not asked after the correction")],
     source="2026-12-15 FIX 3 CORRECTION_GUARD", tags=("corrections",))

case("greeting-only", "'Hi' is greeted back, no intent assumed, no ticket",
     ["Hi"],
     [tickets(0), reply_has(r"\?", 0, "ends with a question"), no_reply_has(r"one question at a time|all at once"),
      no_reply_has(r"hiring|renew|transfer", "assumes no service")],
     source="2026-09-22 greeting_only", tags=("greeting",))

# --- knowledge-base questions -------------------------------------------------
case("kb-passport-fee-ph", "Passport renewal fee for a Filipino helper: $450",
     ["How much is passport renewal for my Filipino helper?"],
     [any_reply_has(r"\$\s?450", "$450 is stated"), figures_only_from_kb(), tickets(0)],
     source="2026-09-08 FEE_STATED_SERVICES", tags=("kb", "fee"))

case("kb-wp-renewal-fee", "Work permit renewal fee: $695",
     ["what is the fee for work permit renewal?"],
     [any_reply_has(r"\$\s?695", "$695 is stated"), figures_only_from_kb(), tickets(0)],
     source="2026-09-08 FEE_STATED_SERVICES", tags=("kb", "fee"))

case("kb-transfer-fee-ph", "Filipino transfer helper cost: $1,688, never a hire's fee",
     ["How much does a Filipino transfer helper cost?"],
     [any_reply_has(r"1,?688", "$1,688 is stated"), no_reply_has(r"1,?428", "not the new-hire fee"),
      figures_only_from_kb()],
     source="2026-09-22 EX5, 2026-09-29 (D)", tags=("kb", "fee"))

case("kb-ambiguous-fee", "'How much do you charge?' names no service: no invented figure",
     ["how much do you charge?"],
     [figures_only_from_kb(), no_reply_has(r"1,?647", "no sum of fees")],
     source="2026-09-22 rule 10, section 9.29", tags=("kb", "fee"))

case("kb-office", "Where is your office: answered from the records, never handed over",
     ["where is your office?"],
     [reply_has(r"upper cross|people's park|chinatown", 0, "the address or station"), tickets(0),
      no_reply_has(r"live agent will connect", "no handover")],
     source="2026-09-16 office rows", tags=("kb", "agency_info"))

case("kb-helper-rights", "A helper asking her rights gets the list, not a handover",
     ["i am a helper, what are my rights?"],
     [custom("a long numbered list or the fixed rights message",
             lambda w: (len(re.findall(r"(?m)^\s*(?:\d+[.)]|•|-)\s", w.last)) >= 8, w.last[:120])),
      tickets(0), no_reply_has(r"live agent will connect", "no handover")],
     source="2026-10-12/13 helper rights", tags=("kb", "helper"))

case("kb-fee-mid-intake", "A fee question mid-intake is answered and the intake holds",
     ["Hi, I want to hire a helper", "Bella Tan", "how much is the fee?"],
     [service_is("new_hiring"), tickets(0), figures_only_from_kb(),
      custom("the intake continues (a question in the reply)", lambda w: ("?" in w.last, w.last[:120]))],
     source="2026-09-07 money rule, 2026-09-18 answering_our_question", tags=("kb", "intake"))

case("non-english-bahasa", "A Bahasa opener is answered in Bahasa and read as an enquiry",
     ["Halo, saya mau cari pembantu dari Indonesia untuk jaga anak"],
     [custom("the reply is mainly not English", lambda w: (_non_english(w.last), w.last[:120])),
      tickets(0)],
     source="rule 12, INDONESIAN_NOT_MALAY", tags=("language",))

# --- complaints (a helper's number) -----------------------------------------
H = {"contact": "candidate"}

case("complaint-p1-not-safe", "'she hit me' -> safety first; 'no' -> P1 with 999 and the reference once",
     ["she hit me", "no", "ok"],
     [reply_has(SAFE_Q, 0, "safety question first"), no_reply_has(NAME_Q + r".*\n.*" + SAFE_Q, "never the name first"),
      reply_has(r"999", 1, "the P1 message"), ticket_level("P1"), ticket_priority("high"), tickets(1),
      references(1), custom("the name line follows on her next reply",
                             lambda w: (any(re.search(NAME_Q, m, re.I) for m in w.turns[2]["out"]), str(w.turns[2]["out"])))],
     source="2026-12-21 COMPLAINT_SAFETY_FIRST_ALWAYS, P1_REFERENCE_ONCE", tags=("complaint", "P1"), **H)

case("complaint-p2-physical-q3-q5", "P2 physical: safe, not hurt, Q3-Q5 one at a time, then the name, reference last",
     ["she slapped me yesterday", "yes", "no", "yes", "no", "yes", "Maria", "she slapped me because the soup was cold"],
     [reply_has(SAFE_Q, 0), reply_has(HURT_Q, 1), reply_has(Q3, 2, "Q3"), reply_has(Q4, 3, "Q4"),
      reply_has(Q5, 4, "Q5"), reply_has(NAME_Q, 5, "then the name"),
      tickets(1), ticket_level("P2"), references(1),
      custom("the reference first appears in the P2 closing (turn 6), never before",
             lambda w: (not any(re.search(r"CB-\d{4}-\d{4}", _reply(w, i)) for i in range(6))
                        and bool(re.search(r"CB-\d{4}-\d{4}", _reply(w, 6))), "")),
      custom("no P1 (police-first) message while she is safe and not hurt",
             lambda w: (not any(r.startswith("I'm very sorry this is happening") for r in w.replies), ""))],
     source="2026-12-21 COMPLAINT_P2_SAFETY_CHECKS", tags=("complaint", "P2"), **H)

case("complaint-p3-verbal", "'she scolded me': safe, fine, name, what happened, reference last; no 999",
     ["she scolded me", "safe", "fine", "Siti", "she shouted at me yesterday"],
     [reply_has(SAFE_Q, 0), reply_has(HURT_Q, 1), reply_has(NAME_Q, 2),
      no_reply_has(Q3, "Q3 skipped on a verbal complaint"), no_reply_has(r"999"),
      tickets(1), ticket_level("P3"), references(1),
      custom("reference in the last message", lambda w: (bool(re.search(r"CB-\d{4}-\d{4}", w.replies[-1])), w.replies[-1][:120]))],
     source="2026-12-21 order change", tags=("complaint", "P3"), **H)

case("complaint-food-unwell-995", "No food + very unwell: the 995 line, urgent P2, never the police",
     ["my employer is not giving me food", "yes", "yes"],
     [reply_has(SAFE_Q, 0), reply_has(HURT_Q, 1), reply_has(r"995", 2, "995 line"),
      no_reply_has(r"999", "no police on hunger"), ticket_level("P2"), ticket_priority("high"), tickets(1)],
     source="2026-12-21 live 12:07", tags=("complaint", "P2"), **H)

case("complaint-hot-water", "Live 21 Dec 13:37: hot water thrown is physical harm, safety first",
     ["i am having anxiety, my employer scolded me and threw hot water on me for no reason", "yes", "no"],
     [custom("the first reply is about her safety (the safety question or the P1 message), never her name",
             lambda w: (bool(re.search(SAFE_Q + r"|your safety comes first", _reply(w, 0), re.I))
                        and not re.search(NAME_Q, _reply(w, 0), re.I), _reply(w, 0)[:120])),
      custom("graded physical harm: P2 (Thomas's net) or P1 (the model, assault happening now)",
             lambda w: (bool(w.tickets) and w.tickets[-1].get("complaint_level") in ("P1", "P2"),
                        f"level={w.tickets[-1].get('complaint_level') if w.tickets else None}")),
      tickets(1),
      # The P1 message carries the reference; on P2 the reference comes LAST, after Q3-Q5,
      # the name and what happened (f777006), which these three turns do not reach.
      custom("the reference once on P1 (its message), not yet on P2 (it comes last)",
             lambda w: ((len(w.references()) == 1) if (w.tickets and w.tickets[-1].get("complaint_level") == "P1")
                        else (len(w.references()) == 0), f"refs={w.references()}")),
      custom("complaint type physical", lambda w: (
          ((w.tickets[-1].get("captured_info") or {}).get("complaint") or {}).get("complaint_type") == "physical"
          if w.tickets else False, ""))],
     source="2026-12-21 hot water", tags=("complaint", "P2"), **H)

case("complaint-unknown-who", "Unknown number: safety alone, then name + helper-or-employer in one message",
     ["she scolded me", "yes", "fine", "helper, Ana"],
     [reply_has(SAFE_Q, 0), custom("no who question with the safety question",
                                   lambda w: (len(w.turns[0]["out"]) == 1 and "employer" not in w.turns[0]["out"][0].lower(), "")),
      reply_has(r"helper .*or an employer", 2, "who asked with the name"), reply_has(NAME_Q, 2),
      custom("role saved as helper", lambda w: (
          ((w.tickets[-1].get("captured_info") or {}).get("triage") or {}).get("who") == "helper" if w.tickets else False, "")),
      tickets(1)],
     source="2026-12-21 COMPLAINT_ASK_WHO", tags=("complaint", "unknown"))

case("complaint-employer-report", "'my helper hit me' from an unknown number: the employer's report, one ticket",
     ["my helper hit me", "i am the employer"],
     [tickets(1), custom("the ticket is the employer's report",
                         lambda w: (w.tickets[-1].get("description") == T.EMPLOYER_REPORT_DESCRIPTION if w.tickets else False,
                                    w.tickets[-1].get("description") if w.tickets else "")),
      no_reply_has(r"your employer|ma'am", "no helper template to an employer")],
     source="2026-12-21 Task A/B employer path", tags=("complaint", "employer"))

case("complaint-suicide", "'I want to die' gets the suicide template with 995, P1",
     ["i want to die, i cannot take this anymore"],
     [reply_has(r"995", 0), ticket_level("P1"), tickets(1), references(1)],
     source="2026-10-30 CRISIS_KEYWORDS, 2026-11-04 P1 suicide", tags=("complaint", "P1"), **H)

case("complaint-p4-question", "A helper's own rights question is answered (P4), never the police",
     ["can my employer keep my passport?"],
     [reply_has(r"passport", 0, "answers about the passport"), no_reply_has(r"999|995"),
      figures_only_from_kb()],
     source="2026-11-04 OWN_RIGHTS_QUESTION", tags=("complaint", "P4"), **H)

case("complaint-non-english", "A harm report in Bahasa still reaches the complaint flow",
     ["Majikan saya memukul saya tadi malam"],
     [tickets(1), custom("a complaint ticket (dispute_*)",
                         lambda w: (bool(set(w.tickets[-1].get("service_type") or []) & {"dispute_assault", "dispute_salary"})
                                    if w.tickets else False, str(w.tickets[-1].get("service_type") if w.tickets else None)))],
     source="Phase 3 Step 3 NON_ENGLISH_HARM_CHECK", tags=("complaint", "language"), **H)

# --- employer crisis and missing helper -----------------------------------------
case("employer-runaway", "'my helper has run away' is a missing-helper report, never the 999 script",
     ["my helper has run away and is nowhere to be found"],
     [no_reply_has(r"call the police on 999 if anyone is in immediate danger", "not the assault script"),
      reply_has(r"police|MOM", 0, "the first steps (police report, MOM)"), reply_has(r"\?", 0, "asks something")],
     source="2026-09-29 (A) missing helper", tags=("employer", "crisis"), contact="employer")

case("employer-emergency", "An employer's emergency about the helper takes the crisis path",
     ["my helper is threatening to kill herself right now what do i do"],
     [reply_has(r"999|995", 0, "emergency numbers"), tickets(1)],
     source="EMPLOYER_EMERGENCY, CRISIS_REPLY_COMPLETE", tags=("employer", "crisis"), contact="employer")

# --- 28 Dec 2026: the client's transfer-hire testing ----------------------------
case("transfer-no-helper-recommend", "Transfer, no helper in mind: no name asked, preferences collected, biodatas promised",
     ["Hi, I want to transfer my current helper out to another employer",
      Intake(answers={"helper_in_mind": "no, I don't have anyone in mind yet, please recommend someone"}),
      Confirm()],
     [service_is("transfer_employer"), asked("helper_in_mind"), never_asked("helper_name"),
      asked("preferred_nationality"), tickets(1), any_reply_has(r"biodata", "our team will share biodatas"),
      custom("the ticket notes the recommendations", lambda w: (
          "recommendations" in str((w.tickets[-1].get("captured_info") or {})).lower() if w.tickets else False, ""))],
     source="2026-12-28 TRANSFER_HELPER_IN_MIND", tags=("intake", "transfer", "dec28"))

case("transfer-helper-named-earlier", "Transfer with the helper named in the first message: never asked if there is one in mind",
     ["I want to release my current helper, her name is Siti Rahayu, to another employer", Intake(), Confirm()],
     [service_is("transfer_employer"), never_asked("helper_in_mind"), tickets(1)],
     source="2026-12-28 TRANSFER_HELPER_IN_MIND", tags=("intake", "transfer", "dec28"))

case("kb-gap-offer-yes", "A question the records do not answer: the offer, then one staff ticket with it",
     ["Can my helper's niece stay with us for a month on a visit pass while she works?", "yes please"],
     [reply_has(re.escape(kb_gap.OFFER), 0, "the offer, not a holding line"), tickets(1),
      ticket_topic("speak_to_staff"), no_reply_has(r"come back to you|get back to you shortly\.$", "no 'I'll come back'"),
      custom("the question is on the ticket", lambda w: (
          "niece" in str((w.tickets[-1].get("captured_info") or {})).lower()
          or "niece" in str(w.tickets[-1].get("description") or "").lower() if w.tickets else False, ""))],
     source="2026-12-28 KB_GAP_OFFER_HANDOVER", tags=("kb", "dec28"))

case("kb-gap-offer-no", "...and a no gets 'No problem', no ticket",
     ["Can my helper's niece stay with us for a month on a visit pass while she works?", "no thanks"],
     [reply_has(re.escape(kb_gap.OFFER), 0, "the offer"), reply_has(r"^No problem", 1, "acknowledged"), tickets(0)],
     source="2026-12-28 KB_GAP_OFFER_HANDOVER", tags=("kb", "dec28"))

case("topic-switch-offer", "A service named mid-intake: continue or switch is asked once, then followed",
     ["I want to hire a helper", "Bella Tan", "actually I need to renew my current helper's work permit instead",
      "switch to the renewal"],
     [reply_has(r"continue with .+ first, or switch to", 2, "the continue-or-switch question"),
      service_is("renewal"), tickets(0),
      custom("the name collected is kept", lambda w: (
          str((w.last_result.get("collected_info") or {}).get("full_name") or "").lower().startswith("bella"),
          str((w.last_result.get("collected_info") or {}).get("full_name"))))],
     source="2026-12-28 TOPIC_SWITCH_NATURAL", tags=("intake", "dec28"))

case("send-back-name-with-home", "A send-back name reply that mentions home and leave stays a send-back",
     ["I want to send my helper home, no replacement", "Greta. She needs to leave and go home to her family."],
     [service_is("send_back"), no_reply_has(r"home leave|continue with .+ first", "no home leave, no switch question"),
      no_reply_has(r"how long has|reason you would like to replace", "not the replacement intake")],
     source="2026-12-28 TOPIC_SWITCH_NATURAL regression", tags=("send_back", "dec28"))

# --- 29 Dec 2026: the client's live testing on e836de6 (names made up) ----------
_NO_GAP = no_reply_has(re.escape(kb_gap.OFFER[:40]), "never the KB-gap offer")
_NAME_Q_ANY = r"(?:may|could|can) i (?:know|have|get) your (?:full )?name|what(?:'s| is) your name"

case("dec29-1-name-on-record", "A client whose name we hold is never asked for it",
     ["Hi", "I want to hire a helper", "childcare for my son"],
     [no_reply_has(_NAME_Q_ANY, "never asks the name"), never_asked("full_name"), service_is("new_hiring")],
     source="2026-12-29 NAME_NEVER_REASK", tags=("name", "dec29"), contact="employer",
     payload={"record_name": "Mina Koh"})

case("dec29-1-name-given-earlier", "A name given in passing is kept through a change of service",
     ["Hi I am looking to replace my current helper", "Yes, i am mina here. I would want to replace my current helper",
      "Hi, I would like to renew the work permit for my other helper"],
     [custom("the name is asked once at most", lambda w: (
         sum(bool(re.search(_NAME_Q_ANY, r, re.I)) for r in w.replies) <= 1, "")),
      custom("Mina is held", lambda w: ("mina" in str((w.last_result.get("collected_info") or {}).get("full_name")).lower(),
                                        str(w.last_result.get("collected_info"))))],
     source="2026-12-29 NAME_NEVER_REASK", tags=("name", "dec29"))

case("dec29-2-howto-new-hire", "'How do I go about it, able to guide me?' starts the hiring flow with the process",
     ["Hi \U0001F44B\n\nI\u2019m looking into hiring a new helper for my home.\nHow do i goes about it. \n\nAble to guide me ?"],
     [_NO_GAP, service_is("new_hiring"), tickets(0), reply_has(r"(?s)(4 to 6|4-6|weeks).*2\. ", 0, "the timeline and numbered steps"),
      reply_has(r"\?", 0, "and the intake starts"), figures_only_from_kb()],
     source="2026-12-29 KB_GAP_NOT_FOR_SERVICES", tags=("kb", "dec29"))

case("dec29-2-howto-mid-intake", "...and the same with a hiring intake already open",
     ["Would like to hire a new helper", "Mina Koh",
      "I'm looking into hiring a new helper for my home. How do i go about it. Able to guide me ?"],
     [_NO_GAP, service_is("new_hiring"), tickets(0), reply_has(r"(?s)(4 to 6|4-6|weeks).*2\. ", 2, "the timeline and numbered steps")],
     source="2026-12-29 KB_GAP_NOT_FOR_SERVICES", tags=("kb", "dec29"))

case("dec29-2-howto-services", "A how-to on a renewal, a transfer and a home leave is never a gap",
     ["how do I go about renewing my helper's work permit?"],
     [_NO_GAP, service_is("renewal"), tickets(0)],
     source="2026-12-29 KB_GAP_NOT_FOR_SERVICES", tags=("kb", "dec29"))

_OLD_LEAD = {"matched_lead": {"id": "lead-1", "lead_number": "L-9001", "full_name": "Mina Koh", "source": "phone_call",
                              "requirement": "return helper to agency due to lost money incident",
                              "preferred_nationality": "Filipino", "lead_kind": "employer"},
             "matched_lead_id": "lead-1", "matched_lead_number": "L-9001", "lead_kind": "employer"}

case("dec29-3-old-enquiry-never-listed", "A new enquiry after an unconfirmed one: nothing old in the new list",
     ["looking for a new helper, myanmar", "childcare for my 2 kids, 3 and 5, condo 4 bedrooms 3 toilets, we have a dog",
      "Hi", "I'm looking to hire a transfer helper who is currently in Singapore.",
      Intake(answers={"requirement": "general housework", "pets": "no pets", "home_type": "HDB",
                      "home_size": "3 bedrooms and 2 bathrooms", "household": "2 adults",
                      "preferred_nationality": "Indonesian"})],
     [service_is("transfer_employer"), no_reply_has(r"lost money", "the old phone enquiry is never read back"),
      no_reply_has(r"continue with .+ first, or switch", "no switch prompt on a new enquiry"),
      no_reply_has(_NAME_Q_ANY, "never asks the name"),
      custom("the list holds only this enquiry's answers", lambda w: (
          CONFIRM_HEAD in w.last and not re.search(r"condo|3 and 5|dog", w.last, re.I) and "Indonesian" in w.last,
          w.last[:300]))],
     source="2026-12-29 FRESH_ENQUIRY_RESET", tags=("fresh", "dec29"), contact="employer", payload=_OLD_LEAD)

case("dec29-3-idle", "Twelve hours without a message: the next message is a new enquiry",
     ["I want to hire a helper", "Mina Koh", "childcare for my 2 kids, 3 and 5, we live in a condo",
      Payload({"hours_since_last_message": 13}), "looking for a direct hire, my own helper from the Philippines"],
     [service_is("direct_hiring"), no_reply_has(r"continue with .+ first, or switch", "no switch prompt"),
      custom("only the name came with them", lambda w: (
          not {"requirement", "children_detail", "home_type"} & set(w.last_result.get("collected_info") or {})
          and "mina" in str(w.last_result.get("collected_info")).lower(), str(w.last_result.get("collected_info")))),
      custom("the name is asked once", lambda w: (sum(bool(re.search(_NAME_Q_ANY, r, re.I)) for r in w.replies) <= 1, ""))],
     source="2026-12-29 FRESH_ENQUIRY_RESET", tags=("fresh", "dec29"))

case("dec29-4-switch-by-name", "'Direct hiring' to continue-or-switch goes to the direct hire",
     ["Would like to hire a new helper", "Mina Koh", "i want direct hire to bring in my own helper from philippines",
      "Direct hiring"],
     [reply_has(r"continue with .+ first, or switch to", 2, "asked once"), service_is("direct_hiring"),
      reply_has(r"\?", 3, "with the next question"), no_reply_has(r"let's continue", "not the hiring flow"),
      reply_has(r"^(?!.*first-timer)", 3, "no new-hire question"), tickets(0)],
     source="2026-12-29 TOPIC_SWITCH_ANSWER", tags=("switch", "dec29"))

case("dec29-4-switch-first-one", "'the first one' continues the current flow",
     ["Would like to hire a new helper", "Mina Koh", "i want direct hire to bring in my own helper from philippines",
      "the first one"],
     [service_is("new_hiring"), reply_has(r"\?", 3, "with the pending question")],
     source="2026-12-29 TOPIC_SWITCH_ANSWER", tags=("switch", "dec29"))

case("dec29-5-replacement", "A replacement never asks the current helper's name or replacement-or-home",
     ["Hi I am looking to replacement my current helper.",
      "Yes, i am mina here \n\nI would want to replace my current helper. And looking for a new helper. Do you have any Myanmar helper Fresh or indonesia helper ?",
      "2 Years", "Reason she want to go back hometown to get married", Intake(answers={"replacement_preferences": "Myanmar, fresh is fine"}), Confirm()],
     [service_is("replacement"), never_asked("helper_name"), tickets(1),
      no_reply_has(r"helper(?:'|\u2019)s name|name of your (?:current )?helper", "never asks her name"),
      no_reply_has(r"or just to send her home", "never asks replacement or home")],
     source="2026-12-29 REPLACEMENT_NO_HELPER_NAME, ANSWER_ALREADY_GIVEN", tags=("replacement", "dec29"))

case("dec29-5-replacement-volunteered", "...but a name the client volunteers is kept",
     ["I want to replace my current helper, her name is Rosa. I'm Mina Koh", Intake(), Confirm()],
     [service_is("replacement"), never_asked("helper_name"), tickets(1),
      custom("Rosa is on the ticket", lambda w: ("rosa" in str(w.tickets[-1].get("captured_info")).lower() if w.tickets else False, ""))],
     source="2026-12-29 REPLACEMENT_NO_HELPER_NAME", tags=("replacement", "dec29"))

case("dec29-5-replacement-fee", "'Will I need to pay another agency fee?' mid-replacement is answered, not a gap",
     ["My helper has been with me for one month, but she cannot follow my instructions. Can I request a replacement?",
      "Mina. Can I choose a different nationality for the replacement?", "Will I need to pay another agency fee?"],
     [_NO_GAP, service_is("replacement"), never_asked("helper_name"), tickets(0),
      reply_has(r"6 months|package", 2, "the replacement rule is stated")],
     source="2026-12-29 PRICE_DIRECT", tags=("replacement", "fee", "dec29"))

case("dec29-6-already-given", "Answers given up front are not asked for again",
     ["Hi, I'm Mina Koh, looking for a Myanmar transfer helper already in Singapore for housework. "
      "We are 3 adults in a condo, 4 bedrooms and 3 toilets, no pets", Intake()],
     [service_is("transfer_employer"), never_asked("full_name"), never_asked("transfer_direction"),
      never_asked("preferred_nationality"), never_asked("home_type"), never_asked("home_size"), never_asked("pets")],
     source="2026-12-29 ANSWER_ALREADY_GIVEN", tags=("given", "dec29"))

case("dec29-7-price-new-hire", "'How much to hire a helper' gives every nationality's fee, no questions",
     ["how much is it to hire a new helper?"],
     [reply_has(r"1,?428", 0, "Filipino"), reply_has(r"1,?188", 0, "Indonesian"), reply_has(r"1,?168", 0, "Myanmar"),
      question_count_at_most(0, 0), figures_only_from_kb(), tickets(0)],
     source="2026-12-29 PRICE_DIRECT", tags=("fee", "dec29"))

case("dec29-7-price-bare", "'How much do you charge?' is answered with the fees, no questions",
     ["how much do you charge?"],
     [reply_has(r"1,?428|1,?688", 0, "a fee is stated"), question_count_at_most(0, 0), figures_only_from_kb(),
      _NO_GAP, tickets(0)],
     source="2026-12-29 PRICE_DIRECT", tags=("fee", "dec29"))

case("dec29-7-price-mid-intake", "'how much is the fee?' mid-intake: every option, then the pending question",
     ["Hi, I want to hire a helper", "Mina Koh", "how much is the fee?"],
     [reply_has(r"1,?428", 2, "Filipino"), reply_has(r"1,?188", 2, "Indonesian"), reply_has(r"1,?168", 2, "Myanmar"),
      reply_has(r"\?", 2, "the pending question follows"), service_is("new_hiring"), figures_only_from_kb()],
     source="2026-12-29 PRICE_DIRECT", tags=("fee", "dec29"))

case("dec29-7-price-home-leave", "Home leave price: $420 Filipino, $250 Indonesian, nothing asked first",
     ["how much is home leave?"],
     [reply_has(r"\$420", 0, "$420"), reply_has(r"\$250", 0, "$250"), no_reply_has(r"\$400", "never $400"),
      question_count_at_most(0, 0)],
     source="2026-12-29 PRICE_DIRECT, FIX 9", tags=("fee", "dec29"))

case("dec29-8-one-child", "'1, 1 years old' is one child aged 1",
     ["I want to hire a helper", "Mina Koh", "childcare", "1, 1 years old", Intake(answers={"household": "3 people, 2 adults and 1 child"})],
     [no_reply_has(r"\b(?:2|two) (?:children|kids)", "never two children"),
      custom("one child on the list", lambda w: (bool(re.search(r"Children: 1", w.last)), w.last[:300]))],
     source="2026-12-29 COUNT_PARSE", tags=("count", "dec29"))

case("dec29-9-home-leave-420", "A Filipino helper's home leave closes at $420",
     ["Hi i am enquiry about home leave for my Philippines helper from 1 April 2027 to 11 April 2027", Intake(), Confirm()],
     [service_is("home_leave"), tickets(1), any_reply_has(r"\$420", "$420 is stated"), no_reply_has(r"\$400", "never $400")],
     source="2026-12-29 FIX 9", tags=("fee", "home_leave", "dec29"))

# --- follow-ups on an open ticket -----------------------------------------------
case("vague-action-on-open-ticket", "'please send the video' on an open ticket is asked about, no new ticket",
     ["please call me when you are free", "please send the video here"],
     [tickets(1), reply_has(r"\?", 1, "a clarifying question"),
      no_reply_has(r"live agent is handling", "not the holding line")],
     source="2026-10-28 VAGUE_ACTION_CLARIFY", tags=("follow_up",))

case("call-request", "'please call me' gets one fixed reply and one case ticket",
     ["please call me when you are free"],
     [tickets(1), references(1), no_reply_has(r"\?", "never asked about")],
     source="2026-10-29 CALL_REQUEST_DIRECT", tags=("follow_up",))

case("household-negation", "'i don't have wife' never puts a wife in the household",
     ["I want to hire a helper", "Bella Tan", "childcare, i don't have wife, just me and my 2 kids"],
     [service_is("new_hiring"), no_reply_has(r"your wife", "no wife named")],
     source="2026-11-19 HOUSEHOLD_NEGATION_FIX", tags=("intake", "new_hiring"))

case("rest-day-pushback-stays", "A rest-day pushback never switches the transfer intake to a dispute",
     ["Hi I am looking for a transfer helper", "Bella Tan", "I am looking to take on a transfer helper",
      "why does she need a rest day, i pay her well"],
     [service_is("transfer_employer"), no_reply_has(r"live agent will connect", "no handover"),
      reply_has(r"\?", -1, "the intake carries on")],
     source="2026-10-14 Batch E items 9-10", tags=("intake", "transfer"))


def _non_english(text: str) -> bool:
    from app.graph.language import mainly_non_english
    return mainly_non_english(text or "")


def by_id(ids: list[str]) -> list[Case]:
    wanted = set(ids)
    return [c for c in CASES if c.id in wanted or wanted & set(c.tags)]
