"""Node 4 — collect the basic info a service request needs.

Asks one question at a time, in the agency's own voice. The client should not
feel like they are filling in a form.
"""

from __future__ import annotations

import asyncio
import contextvars
import dataclasses
import json
import logging
import re
from typing import Any

from app.graph.complaint import (
    COMPLAINT_COLLECT_NOTE,
    complaint_closing,
    complaint_opening,
    states_a_complaint,
)
from app.graph import client_facts
from app.graph import guards
from app.graph.guards import (
    claire_has_spoken,
    one_mention_of_known_helper,
    COST_DEFERRAL_REPLY,
    asks_for_documents,
    asks_for_process,
    clamp_reply,
    guard_nationality_fee,
    FIXED_FEE_STATED_PLAINLY,
    state_fixed_fee_plainly,
    with_after_mom_approval,
    quotes_hiring_package_cost,
    is_degenerate,
    last_bot_line,
    leaks_internal_reasoning,
    looks_like_document,
    near_duplicate,
    reasks_previous,
    recent_bot_lines,
    same_opening,
    speaks_of_us_as_a_third_party,
    strip_handover_talk,
    strip_leading_name,
    strip_meta_commentary,
    strip_repeated_opener,
    ungrounded_figures,
)
from app import timing
from app.graph.llm import complete, complete_json
from app.config import settings
from app.services import call_context
from app.services import kb_rules
from app.graph.nodes.intent_classifier import _WANTS_SERVICE, _named_service, asks_what_we_meant
from app.graph.prompts.system import build_system_prompt
from app.graph.prompts.templates import (
    CANDIDATE_PROCESS_COMES_LAST_NOTE,
    EXPIRING_SOON_NOTE,
    HELPER_HOME_LEAVE_BRIEFING_NOTE,
    HELPER_OWN_LEAVE_NOTE,
    HELPER_OWN_PASSPORT_NOTE,
    HELPER_PASSPORT_BRIEFING_NOTE,
    OWN_PASSPORT_NOTE,
    REPLACEMENT_PACKAGE_FEE_NOTE,
    UNPLACEABLE_NATIONALITY_NOTE,
    CANDIDATE_BRIEFING_NOTE,
    HOME_LEAVE_TICKET_NOTE,
    SERVICE_BRIEFING_NOTE,
    ACKNOWLEDGE_ONLY_INSTRUCTION,
    ANSWER_THEN_ASK_INSTRUCTION,
    COLLECTOR_INSTRUCTION,
    EXTRACTION_SYSTEM,
    EXTRACTION_ALREADY_GIVEN_NOTE,
    EXTRACTION_SAID_NOTE,
    EXTRACTION_USER,
    ENQUIRY_OVERVIEW_NOTE,
    FEE_ANSWER_NOTE,
    FEE_HANDOVER_INSTRUCTION,
    FEE_NEEDS_NATIONALITY_NOTE,
    PRICE_OPTIONS_NOTE,
    HOW_TO_NOTE,
    FEE_NOT_HELD_FOR_NATIONALITY_NOTE,
    HANDOVER_CLOSER_INSTRUCTION,
)
from app.graph.state import CLEAR_KEY, RESET_KEY, ConversationState, effective_contact_type
from app.graph import corrections as _corrections
from app.graph import kb_gap as _kb_gap
from app.graph import names as _names
from app.graph import send_back as _send_back
from app.graph import confirm as _confirm
from app.graph import candidate_close as _candidate_close
from app.graph.language import mainly_non_english, reply_language
from app.services import lead as lead_service
from app.services import ticket as ticket_service
# SERVICE_LABELS/service_label live in app.services.ticket now — the SAME_ISSUE
# merge-candidate check needs them from a services module, which cannot import
# graph.nodes. Re-exported here so nothing else in the graph package has to
# change its import.
from app.services.ticket import SERVICE_LABELS, service_label
from app.utils import redact_nric

logger = logging.getLogger(__name__)

ENQUIRY_SERVICES = {"fee_enquiry", "salary_enquiry"}

# §0: phone, source, tenant, branch, temperature, status and lead_number are all
# known before the conversation starts and are never asked. The transfer flow's
# only phone question is which number to use, which is a different thing.
#
# Beyond those, anything this number already told us is on its lead row. §1B
# makes that row permanent — one phone, one lead, never updated — so a returning
# client was being asked their name, nationality and email again every time,
# while the prompt sat above the question saying "they have spoken to us before,
# so do not start their details again". The prompt cannot win that: the field is
# chosen in code before the model is called.

# leads.preferred_nationality / leads_candidate.nationality store the code
# nationality_code() produced. Reading it back as 'MM' would put that in the
# ticket and in the reply, so it is turned back into words.
_NATIONALITY_NAMES = {
    "PH": "Philippines",
    "ID": "Indonesia",
    "MM": "Myanmar",
    "none": "no preference",
}

# lead column -> the collector field key it answers.
_LEAD_FIELD_SOURCES = (
    ("full_name", "full_name"),
    ("full_name", "helper_name"),
    ("email", "email"),
    ("nationality", "nationality"),
    ("preferred_nationality", "preferred_nationality"),
    ("requirement", "requirement"),
    ("salary_expectation", "salary_expectation"),
)


# WhatsApp push names that are not a person. The push name is whatever the
# client set on their own profile, so it is a shop, a role, or an emoji at least
# as often as it is a name — which is why has_real_name() will not open a lead
# on one. It is still worth using for full_name when it plainly IS a name: the
# prompt already prints it and the model already greets with it, so asking "may
# I know your name?" straight after "Hi Gurdeep!" reads as a machine that is not
# listening. Anything that fails this test falls through and is asked for.
_NOT_A_PERSON = {
    # businesses
    "pte", "ltd", "llp", "inc", "co", "company", "agency", "agencies",
    "employment", "service", "services", "trading", "enterprise", "enterprises",
    "shop", "store", "cleaning", "catering", "transport", "construction",
    "renovation", "contractor", "maid", "maids", "helper", "helpers",
    # roles and relationships people use as a display name
    "mummy", "mommy", "mum", "mom", "mama", "daddy", "dad", "papa", "boss",
    "sir", "madam", "mdm", "maam", "auntie", "aunty", "uncle", "bro", "sis",
    "me", "myself", "home", "house", "wife", "husband",
}

# Letters in any script (so 陈美玲 and Nurul both pass) plus the punctuation that
# appears inside real names. Digits and emoji are what this is here to reject.
_NAME_PUNCTUATION = set(" .'-")


# Phase 3 Step 5 Batch E item 6 (2026-10-14). Phone test, one chat, no
# clearing: a replacement question at 3:00 pm, then "hey I want to direct hire
# one helper" at 3:01 pm got "Hi, I'm Claire ... May I know your name?" - the
# client's name had been given three minutes earlier. A switch carries the name
# only when the earlier COLLECTION held it; a name given on another path is
# lost. A name the client gave in this conversation, in reply to us asking for
# THEIR name (never "your helper's name"), now counts as known.
# guards.NO_REINTRODUCTION_ANYWHERE covers the introduction half.
# False = names come only from the collection, the record and the lead.
NO_NAME_REASK = True
_ASKED_THEIR_NAME = re.compile(
    r"\b(?:may\s+i\s+(?:know|have|get)|what(?:'s|\s+is)|could\s+(?:you\s+)?(?:share|tell\s+me|give\s+me)"
    r"|can\s+i\s+(?:have|get|know))\s+your\s+(?:full\s+)?name\b",
    re.IGNORECASE,
)
# Phone test 2026-10-16: "my vd growwstacks" (a typo of "myself") got "Sorry,
# I didn't catch your name" and was then filed as "my vd growwstacks". The
# lead-in now takes the typo forms of "myself" / "my self" / "my name is", and a
# bare "my" before a name; what is left must still pass _looks_like_a_person.
_NAME_LEAD_IN = re.compile(
    r"^\s*(?:(?:hi|hello|hey)[,!.]?\s+)?(?:(?:my\s*n[ae]?m[ae]?\s*(?:is|iz|s|:)?|my\s+name's"
    r"|i\s+am|i'm|im|i\s+m|it\s+is|it's|its|this\s+is|name\s*(?:is|:)?"
    r"|my\s*s[ea]?l?[fv]e?|mysef|myslef|my)\s+)?",
    re.IGNORECASE,
)
# False = the name is left to the extractor alone on the turn it is given.
NAME_FROM_REPLY = True


def name_in_reply(state: dict) -> str | None:
    """This turn's message as the client's name, when our last line asked for
    their name and what is left after the lead-in reads as a person's name."""
    if not NAME_FROM_REPLY:
        return None
    previous = last_bot_line(state.get("history_text") or "")
    if not _ASKED_THEIR_NAME.search(previous or ""):
        return None
    text = (state.get("incoming_text") or "").strip().splitlines()
    if len(text) != 1:
        return None
    name = _NAME_LEAD_IN.sub("", text[0].strip()).strip(" .!")
    if _names.NAME_GUARD_ENABLED:
        # FIX 6: "I'm not Lucas" lost "I'm" to the lead-in and "not Lucas" was
        # taken as a name ("Thanks not."). A name must be one.
        return _names.valid_client_name(name) if _looks_like_a_person(name) else None
    return name if _looks_like_a_person(name) else None


def name_given_earlier(history_text: str) -> str | None:
    """The client's own answer to our 'may I know your name?', if any."""
    found = None
    lines = (history_text or "").splitlines()
    for index, line in enumerate(lines):
        if not (line.startswith("You:") and _ASKED_THEIR_NAME.search(line)):
            continue
        for answer in lines[index + 1:]:
            if answer.startswith(("You:", "Agent:")):
                break
            if answer.startswith("Client:"):
                name = _NAME_LEAD_IN.sub("", answer[7:].strip()).strip(" .!")
                if _looks_like_a_person(name):
                    if _names.NAME_GUARD_ENABLED:
                        found = _names.valid_client_name(name) or found
                    else:
                        found = name
                break
    return found


def _looks_like_a_person(name: str) -> bool:
    """Whether a WhatsApp push name can stand in for the client's own name."""
    cleaned = " ".join((name or "").split())
    if not 2 <= len(cleaned) <= 60:
        return False
    if not all(char.isalpha() or char in _NAME_PUNCTUATION for char in cleaned):
        return False
    words = cleaned.split()
    if not 1 <= len(words) <= 4:
        return False
    return not any(word.strip(".'-").lower() in _NOT_A_PERSON for word in words)


# A requirement, condition or house rule the client states off their own bat, as
# opposed to an answer to whatever we asked. The prompt is told to acknowledge
# these; this is the half that does not depend on the model noticing. Live,
# 2026-09-03: "She shouldn't do smoke and drinks not allowed in my home please"
# was met with the next question and no reaction, the client asked "Did you read
# this?", and the model answered "Yes, I read it" while paraphrasing a
# completely different message.
#
# Deliberately narrow. "can't" and "don't" are left out because they are far
# more often about the CLIENT ("I can't say yet", "I don't have a case ID") than
# a requirement about the helper, and a note that fires on every other turn
# would put the echoing back that the no-repeat rule exists to stop.
_VOLUNTEERED_REQUIREMENT = re.compile(
    r"\b(?:should|must|shall|will)\s+not\b"
    r"|\b(?:shouldn|mustn|wouldn|won|isn|aren)\'?t\b"
    r"|\bnot\s+(?:allowed|permitted|acceptable)\b"
    r"|\bno\s+(?:smoking|smoke|drinking|drinks|alcohol|boyfriend|boyfriends|"
    r"handphone|tattoo|pork|beef)\b"
    r"|\b(?:must|should|needs?\s+to|has\s+to)\s+(?:be\s+able\s+to|know\s+how)\b"
    r"|\bprefer(?:ably)?\s+(?:someone|a\s+helper|her\s+to|non[- ])\b"
    r"|\bi\s+(?:want|need)\s+(?:someone|a\s+helper|her)\s+(?:who|to\s+be)\b",
    re.IGNORECASE,
)


# Services the client calls "small-ticket": short, well-defined jobs we can
# describe end to end rather than qualify and hand off. For these the first
# collector message leads with what the records say the work involves, instead
# of opening on a question and leaving the client with "a live agent will
# connect with you shortly" as the only thing they ever learn. Client
# instruction, 2026-09-04: "provide relevant information instead of immediately
# pushing the customer to a live agent".
# Why we are about to ask a run of questions, per flow. Said once, at the top of
# a qualification, because a question-answer-question-answer march with no
# reason given reads as an interrogation and is the single biggest driver of
# people simply not replying — the client's own feedback, 2026-09-04: "this
# feels like an interrogation and will increase the drop-off rate".
#
# The PURPOSE is supplied, never the wording. A fixed sentence used at the top
# of every conversation becomes the formula that the no-repeat rules exist to
# stop, so the model is told what the reason is and left to say it in its voice.
COLLECTOR_INTRO_NOTE = (
    f"{chr(10)}{chr(10)}This is the first message you have sent this client, and your introduction is "
    "NOT optional: before anything else, say who you are — Claire, Ming Hwee's AI "
    "assistant. One short sentence, your own words, then the rest of your reply. Do "
    "not skip it because you have an answer to give; give the answer after it."
    f"{chr(10)}{chr(10)}"
    "Do NOT promise a consultant, a colleague or a live agent in this message. "
    "Nobody has asked for one and nothing has gone wrong yet, so offering one "
    "unprompted reads as hedging before you have even started — the client called "
    "it weird. Rule 1 already covers what to say if they ask what you are, and a "
    "real handover is announced when it actually happens."
)


# The opening turn of a missing-helper report: what to do NOW, then the first
# question. Live 2026-09-29, conversation 1687: the only thing the employer was
# told was to call 999 "if anyone is in immediate danger" and that an agent
# would be in touch - the agency's words, "bot is misreading the situation".
# The steps come from the records (report to the police and MOM within 24
# hours, contact us), never from the model's own idea of what an employer
# should do, and nothing is said about why she left.
MISSING_HELPER_NOTE = (
    f"{chr(10)}{chr(10)}THEIR HELPER HAS RUN AWAY OR GONE MISSING. Before your "
    "question, in one or two short sentences, show you understand this is "
    "worrying and tell them what to do now, taken ONLY from the records above - "
    "the report to the police and to MOM, the time limit on it, and that we will "
    "guide them through it. Then ask your question.\n"
    "- Do NOT tell them to call 999 or talk about anyone being in danger: nobody "
    "has said anyone is hurt, and that script is what the agency called misreading "
    "the situation.\n"
    "- Do NOT guess why she left, say nothing about her character, and do not "
    "suggest the client did anything to cause it.\n"
    "- Do NOT say a live agent will connect with them: we are collecting what the "
    "agent needs first, and the handover is announced when it happens."
)


# The REASON for a run of questions, never the wording of it.
#
# Not one of these may describe the client's own situation. The agency,
# 2026-09-19, testing new hiring: "hey i need helper" was answered "I'll ask a
# few details so we can understand your household and find a suitable helper",
# and they wrote back - "their intent is not clear. I didn't say that I want
# household help. How can the bot say I want to understand your household?"
# They are right: on that turn we know four words, and "YOUR household" is a
# decision about them that they have not made and cannot see us making. A
# reason says why WE are asking; it does not tell a client what they want.
_COLLECTION_PURPOSE = {
    "new_hiring": "so we only put forward helpers who suit the job they need doing",
    "candidate_new_hiring": "so we can put her in front of the right employers",
    # "For Direct Hire, the bot should avoid using the word paperwork"
    # - the agency, 2026-09-17. It is our word for our own filing, and to a
    # client who has already chosen their helper it makes a placement sound
    # like an administrative obstacle. What they are actually buying is the
    # submission being right first time, so the reason says that instead.
    "direct_hiring": "so her application goes to MOM complete and correct the first time",
    "replacement": "so the right person picks this up and we find a suitable replacement",
    "home_leave": "so we can prepare the right embassy documents and arrange it in time",
    "transfer_employer": "so we can shortlist transfer helpers who actually fit",
    # The helper's own transfer. Six questions about her permit, her employer's
    # consent and her availability is exactly the march this note exists for,
    # and she has less patience for it than an employer does.
    "transfer": "so we can find you an employer who suits",
}


# The fixed half of the opening-turn note: everything that is not the
# per-service reason above. A module constant rather than an inline string
# so selfcheck_flows.py can assert the rules it carries - the same reason
# RECORD_NAME_NOTE is one.
PURPOSE_NOTE_RULES = (
    "\n\nTHE REASON BELONGS TO THE QUESTIONS AS A WHOLE, NOT TO THE ONE "
    "YOU ARE ABOUT TO ASK. Say it as its OWN SENTENCE, ending in a full "
    "stop, and then ask the first question as a separate sentence. A "
    "semicolon, a dash or a \"so\" joining the two makes it the reason for "
    "THAT question again - the same fault wearing different punctuation, "
    "which is what went out on 2026-09-19: \"I'll ask a few details so we "
    "can understand your household and find a suitable helper; may I know "
    "your name?\". "
    "Never bolt it onto that question as the reason for THAT question. "
    "Live, 2026-09-17: \"May I know your name so we can recommend a "
    "helper suited to your household?\" - a name does not help anyone "
    "match a helper, and the client came straight back with \"why will "
    "knowing my name help you in recommending a helper that suits my "
    "household?\". A reason that does not survive being questioned is "
    "worse than no reason at all."
    "\n\nOPEN THAT SENTENCE BY NAMING WHAT YOU HAVE UNDERSTOOD. They "
    "have told you what they want in a handful of words and you have "
    "picked one of our services off it, so put that back to them as a "
    "short clause at the FRONT of the reason sentence, not as a sentence "
    "of its own: \"So you are looking to hire a helper - I will ask a few "
    "things, <reason>.\" AN INFERENCE THE CLIENT CANNOT SEE IS ONE THEY "
    "CANNOT CORRECT, and on 2026-09-19 the agency tested exactly that: "
    "\"hey i need helper\" got the reason and the name question with "
    "nothing saying what we had taken it to mean, and they wrote back "
    "\"how you know for what service i need helper\"."
    "\n\nSTATE NOTHING ABOUT THEIR SITUATION THAT THEY HAVE NOT SAID. "
    "Not their household, not their family, not where they live, not "
    "which kind of help they want, not whether they have had a helper "
    "before. On this turn you know one thing: the words they used. "
    "Everything else is what the questions are for, and a client whose "
    "circumstances are described back to them before they have given any "
    "reads it as us having decided about them."
    "\n\nAND THE MESSAGE STILL ENDS WITH THE QUESTION. All of the above "
    "is framing for the question you are actually here to ask, and "
    "framing that arrives without it is a message the client cannot "
    "reply to - they wait, or they answer a question nobody put. Two "
    "sentences of preamble at the very most, then ask."
)


_SMALL_TICKET_SERVICES = frozenset({"renewal", "passport_renewal", "insurance"})

# Every service that explains itself BEFORE the questions rather than after.
#
# The agency, 2026-09-17: "Once the service or intent has been identified, the
# bot should proactively explain the relevant process and expected
# timeline/lead time, without waiting for the user to ask", and the flow they
# want is "Intent -> Process & Timeline -> Cost/Fee -> continue the service
# workflow -> live agent handoff."
#
# The small-ticket services have done this since 2026-09-04. The two hiring
# flows are the ones that never did, and they are the longest: `new_hiring` is
# 25 questions, `direct_hiring` 9, and a client was being walked into both
# having been told nothing about what they were buying. It is the same
# complaint as the 2026-09-04 one that created this note, arriving against the
# flows it was never applied to.
#
# NOT the same thing as _SMALL_TICKET_SERVICES, and the two are kept apart on
# purpose: "a short, well-defined job we handle end to end" is true of an
# insurance renewal and false of a first-time hire, and the note says so
# differently for each.
#
# A service that briefs at the END is excluded below, so nothing briefs twice.
_OVERVIEW_AT_START = _SMALL_TICKET_SERVICES | frozenset({"new_hiring", "direct_hiring"})


# A passport-renewal question whose ANSWER changes with the helper's
# nationality. The agency's process flow (2026-09-07) is explicit that the
# routes genuinely differ and that the bot must not assume one fits all:
#
#     Philippines  -> holds an embassy contract; SHE reports to the embassy
#                     herself and meets the runner there
#     Indonesia    -> holds an embassy contract; the runner collects her from
#                     the employer's home and brings her back
#     Myanmar      -> NO embassy contract, so three more forms are signed
#                     first; runner collects her from the home
#
# Retrieval cannot protect us here on its own. The nationality filter is
# dropped when we do not know the nationality — deliberately, because for most
# services a nationality-labelled row is still useful — so every route is in
# scope at once. Measured 2026-09-07 with nationality unknown: "what is the
# process" returned the MYANMAR row top (0.472) and "does someone go with her
# to the embassy" returned the FILIPINO one (0.609). Answer either confidently
# to an employer of the other nationality and we have told them to prepare the
# wrong forms.
#
# So when the route matters and we do not yet know which route it is, the model
# is told to say so and ask, rather than pick whichever row scored highest.
_NATIONALITY_DEPENDENT = re.compile(
    r"\b(process|procedure|step|steps|document|documents|paperwork|form|forms|"
    r"requirement|requirements|need(?:ed)?|require[ds]?|submit|sign|embassy|"
    r"contract|appointment|how\s+does\s+it\s+work|what\s+happens)\b",
    re.IGNORECASE,
)


# Home leave runs the same two-route problem one service along, and it bites
# harder: for a passport renewal the nationality changes the paperwork, but for
# home leave it changes the paperwork AND the lead time AND the price. The
# Philippines needs her ORIGINAL passport, a ticket itinerary and six embassy
# forms returned with original signatures, takes about 4 weeks and costs $420.
# Indonesia needs copies and one form we provide, takes about 2 weeks and costs
# $250. Answer the wrong one and the client has budgeted the wrong amount
# against the wrong deadline and gathered the wrong documents.
#
# So this pattern deliberately carries what _NATIONALITY_DEPENDENT leaves out -
# the timing and the money words. It is a separate regex rather than a widening
# of that one for exactly the reason recorded there: the passport durations come
# from rows that are NOT nationality-split, and a cost question on a passport
# renewal has one answer ($450 either way), so making the passport note fire on
# "how long" or "how much" would suppress answers it can safely give.
_HOME_LEAVE_ROUTE_DEPENDENT = re.compile(
    r"\b(process|procedure|step|steps|document|documents|paperwork|form|forms|"
    r"requirement|requirements|need(?:ed)?|require[ds]?|submit|sign|embassy|"
    r"endorsement|itinerary|contract|appointment|"
    r"how\s+long|how\s+soon|how\s+much|how\s+quickly|how\s+early|"
    r"when\s+can|when\s+should|when\s+would|when\s+do\s+i|"
    r"lead\s?time|timeline|time\s?frame|duration|"
    r"cost|costs|price|prices|fee|fees|charge|charges|"
    r"how\s+does\s+it\s+work|what\s+happens)\b",
    re.IGNORECASE,
)


# Which services answer differently depending on the helper's nationality, and
# what counts as a question whose answer would change. Per-service rather than
# one shared pattern, because the two services are route-split on different
# things - see the note above _HOME_LEAVE_ROUTE_DEPENDENT.
#
# The second half of each entry is what the model is told NOT to name. That is
# also per-service: a passport renewal must not name a form belonging to one
# route, and a home leave must not name a fee or a lead time either.
_ROUTE_BY_NATIONALITY: dict[str, tuple[re.Pattern[str], str]] = {
    "passport_renewal": (
        _NATIONALITY_DEPENDENT,
        "a nationality, an embassy, or a form that only one route needs",
    ),
    "home_leave": (
        _HOME_LEAVE_ROUTE_DEPENDENT,
        "a nationality, an embassy, a form, a fee, or a lead time that only "
        "one route needs",
    ),
}


# A direct hire runs two routes and the client's question almost never says
# which. A helper already in Singapore on a valid permit skips the embassy and
# the flight entirely; one overseas goes through both. Unlike the passport
# branch this changes the TIMELINE as well as the paperwork - 2 to 3 weeks
# against 4 to 6 - so answering the wrong one hands the client a delivery date
# they will plan around. Timing words are in this pattern and not in
# _NATIONALITY_DEPENDENT for exactly that reason.
_LOCATION_DEPENDENT = re.compile(
    r"\b(process|procedure|step|steps|document|documents|paperwork|form|forms|"
    r"requirement|requirements|need(?:ed)?|require[ds]?|submit|sign|embassy|"
    r"contract|travel|flight|ticket|arrive|arrival|"
    r"how\s+long|how\s+soon|how\s+quickly|when\s+can|when\s+would|timeline|"
    r"time\s?frame|duration|how\s+does\s+it\s+work|what\s+happens)\b",
    re.IGNORECASE,
)


# How soon the passport they told us about runs out, in days, when the answer
# is clear enough to act on.
#
# Live 2026-09-17: a client said Bella's passport expires "in 5 days" and the
# closing briefing replied "It takes approximately 6 to 8 weeks" - the two
# numbers one line apart, and not a word connecting them. Reproduced 2 runs out
# of 2 before this was written. The expiry has been collected since the flow was
# built and put on the ticket; nothing ever read it.
#
# Deliberately coarse, and it FAILS TOWARDS SILENCE, which is the
# `_heavy_workload` shape: anything this cannot read plainly returns None and
# the briefing goes out exactly as it does today. "Next March", "when the
# contract ends" and "not sure" are all None on purpose - guessing at a date and
# then calling somebody's passport urgent on the strength of it is worse than
# the omission this fixes.
_EXPIRY_PATTERN = re.compile(
    r"\b(\d{1,3})\s*(day|week|month|year)s?\b", re.IGNORECASE
)
_EXPIRY_WORDS = {
    "today": 0, "tomorrow": 1, "this week": 7, "next week": 14,
    "this month": 30, "next month": 45,
}
_UNIT_DAYS = {"day": 1, "week": 7, "month": 30, "year": 365}

# 60 days covers the slowest route we hold - a Filipino renewal is quoted at 6
# to 8 weeks, which is 42 to 56 days - so anything beyond this finishes
# comfortably whatever her nationality, and the note stays out of the way. A
# per-nationality table was considered and rejected: it would be a second copy
# of lead times that live in the knowledge base, which is how two numbers drift
# apart (section 9.8).
_EXPIRY_SOON_DAYS = 60


def _expiry_in_days(value: str) -> int | None:
    """Roughly how long until it expires, or None if we cannot tell."""
    text = str(value or "").strip().lower()
    if not text:
        return None
    match = _EXPIRY_PATTERN.search(text)
    if match:
        amount, unit = int(match.group(1)), match.group(2)
        return amount * _UNIT_DAYS[unit]
    for phrase, days in _EXPIRY_WORDS.items():
        if phrase in text:
            return days
    return None


def _expires_before_we_finish(collected: dict) -> bool:
    """Whether the briefing has to say that this one is tight."""
    days = _expiry_in_days(collected.get("passport_expiry", ""))
    return days is not None and days <= _EXPIRY_SOON_DAYS


# A client asking about THEIR OWN passport, inside a service that only ever
# renews a HELPER's.
#
# Live 2026-09-17, on two different numbers. On the first, after a helper's
# passport renewal had completed: "Also I want to renew my passport also" ->
# the word "renew" classified it as WORK PERMIT renewal, so the client was
# asked "was Polo's current Work Permit issued through Ming Hwee or hired
# elsewhere?" On the second, and this is the serious one: "I want to renew my
# passport" -> "There isn't any helper here. I want to renew my passport" ->
# and four questions later the bot produced a full closing briefing quoting
# "approximately 3 working days", "approximately $450", and asking for "a copy
# of your NRIC" AND "a copy of your Work Permit" - a contradiction on its face,
# because somebody holding an NRIC does not hold a Work Permit. It is the
# HELPER's document list with the pronouns swapped, priced at her embassy's
# fee, for a service Ming Hwee does not offer to that person at all.
#
# Nothing in the flow knew whose passport it was. All 21 `passport_renewal`
# knowledge-base rows are about a helper and all four questions are written
# about her - but none of that is a TEST, so the model simply reworded the
# questions when it was told there was no helper.
_HELPER_WORD = re.compile(
    r"\b(helpers?|maids?|domestic\s+worker|fdw)\b", re.IGNORECASE
)

# (1) EXPLICIT - they have denied a helper, or said "my own" outright. This
#     wins even when the sentence also contains the word "helper", because
#     "not my helper" is how the denial is actually written.
_OWN_PASSPORT_EXPLICIT = re.compile(
    r"\b(?:no|not|isn'?t|aren'?t)\s+(?:any\s+)?(?:helpers?|maids?)\b"
    r"|\b(?:do\s?n'?t|do\s+not|does\s?n'?t)\s+have\s+(?:any\s+|a\s+)?(?:helpers?|maids?)\b"
    r"|\bnot\s+(?:my\s+|the\s+)?(?:helpers?|maids?)\b"
    r"|\bmy\s+own\s+passport\b"
    r"|\bpassport\s+for\s+myself\b"
    r"|\bmy\s+personal\s+passport\b",
    re.IGNORECASE,
)

# (2) CONTEXTUAL - "my passport" with no helper named. Only trusted once we
#     already hold a helper for this conversation: at that point we know her
#     name, so "my passport" cannot be hers. On the FIRST message it stays
#     ambiguous ON PURPOSE - plenty of employers say "renew my passport"
#     meaning their maid's - and the flow's own first question ("May I know
#     your helper's name?") is what surfaces it, which is exactly how the
#     second transcript reached the explicit denial above.
_MY_PASSPORT = re.compile(r"\bmy\s+(?:own\s+)?passport\b", re.IGNORECASE)

# ---------------------------------------------------------------------------
# ...and the other half of the same question, which took until 2026-09-19 to
# arrive: the HELPER herself, renewing her own passport.
#
# The agency tested it as a new user. "i want to renew my passport" -> "May I
# know your name?" -> "my self kareena" -> "Thanks, kareena. May I know your
# HELPER's name?" -> "i want to renew my passport then why you are asking about
# my helper name i dont have any helper" - and the branch above then REFUSED
# her: "Ming Hwee handles passport renewal for domestic helpers only, not
# clients' own passports." She wrote back "what ?? i can understand that i just
# to your agency to renew my passport because agency provide this service then
# why you are telling me these things ?" and was refused a second time.
#
# She is right and the refusal was built one case too narrow. Their words:
# "The Passport Renewal service is available who approaches the agency,
# including the helper herself, who wants to renew her own passport, and the
# employer, who wants to renew the passport of their helper. Since the passport
# being renewed will always be the helper's passport, the flow should handle
# both scenarios accordingly."
#
# THE FIRST ANSWER TO THIS WAS A QUESTION, AND THE AGENCY TOOK IT BACK THE SAME
# DAY. It read "my passport" as ambiguous - an employer might say it meaning
# their maid's - and put one disambiguating question before the collection.
# Their reply: "when someone is messaging i want to renew my passport then what
# is the need for this question - the intent is clear naa, it means the user is
# helper and wants to renew their passport. if someone message like i want to
# renew my helper passport it means the user wants to renew their helper
# passport, then this question does not make any sense."
#
# They are right, and what makes them right is the nationality question that
# was built underneath the question in the first place. The passport we renew
# goes through the Philippine, Indonesian or Myanmar embassy here, so a
# passport from anywhere else is not a domestic helper's - which is the
# 2026-09-17 client, and the refusal still catches him one turn later, on
# evidence. The disambiguating question was therefore buying a certainty we
# already get for free, at the cost of a question put to every helper who asks
# us plainly for the service.
#
# So "my passport", with no helper named, means the person writing IS the
# passport holder. "my helper's passport" means they are not, and never reaches
# any of this. The one case that is neither is an employer who has ALREADY
# named his helper and then asks about "my passport" - there we know he is the
# employer, so that goes straight to the refusal with no nationality test at
# all.

# What this conversation has settled about whose passport it is. Both live in
# `flagged_once`, which _merge_unique accumulates and _TURN_RESET leaves alone
# - the same store the two branches above already use, rather than a third
# piece of state that can drift out of step with them.
_HOLDER_IS_SENDER = "passport_holder_is_the_sender"


def _whose_passport(state: ConversationState, collected: dict) -> str | None:
    """Whose passport this renewal is for: "sender", "own" or None.

    "sender" - the person writing is the passport holder, i.e. a helper.
    "own"    - they hold a helper of their own on this file and are now asking
               about THEIR passport, which is not a service we sell.
    None     - there is nothing to decide and the collection runs exactly as it
               did before, which is every employer who names a helper, i.e.
               almost all of them.
    """
    flags = state.get("flagged_once") or []
    text = state.get("incoming_text") or ""
    if _HOLDER_IS_SENDER in flags:
        # A DENIAL, and her saying outright that she is a helper, both beat the
        # word "helper" inside them - "i dont have any helper" names one in
        # order to say there is not one, and "i am a helper" is the sentence
        # only she writes. Read helper-word-first, either one silently undoes
        # what she has already told us.
        if _SPEAKING_AS_HELPER.search(text) or _OWN_PASSPORT_EXPLICIT.search(text):
            return "sender"
        # Otherwise naming a helper takes it back, so a client who corrects us
        # costs nothing and needs no special case (the 2026-09-11 rule).
        return None if _HELPER_WORD.search(text) else "sender"
    if not text.strip():
        return None
    # She says so herself. This wins over everything below, including the
    # helper-word test, because "i am a helper" and "my employer" both contain
    # the words that would otherwise rule them out.
    if _SPEAKING_AS_HELPER.search(text):
        return "sender"
    named_helper = bool(str(collected.get("helper_name") or "").strip())
    # "my passport", with nobody else's named beside it, is the passport of the
    # person writing. Decided on the FIRST message rather than waiting for
    # their name, so the helper-name question is never even queued - it is that
    # question, not the refusal, that the agency objected to twice.
    if not named_helper and (
        _OWN_PASSPORT_EXPLICIT.search(text)
        or (_MY_PASSPORT.search(text) and not _HELPER_WORD.search(text))
    ):
        return "sender"
    # ...and the one case where "my passport" is genuinely NOT the sender's: we
    # already hold a helper for this conversation, so we know they employ one
    # and that the passport they have just asked about is their own. No
    # nationality test is needed - there is positive evidence here, which is
    # what that test is a substitute for everywhere else.
    return "own" if _asks_about_own_passport(state, collected) else None


# The two services "renew my passport" actually lands in. Measured rather than
# assumed: a bare "I want to renew my passport" classifies as
# `passport_renewal`, while "Also I want to renew my passport also" classifies
# as `renewal`, because the word carrying the intent is "renew".
_PASSPORT_SERVICES = frozenset({"passport_renewal", "renewal"})


def _asks_about_own_passport(state: ConversationState, collected: dict) -> bool:
    """Whether this turn is about the CLIENT's passport rather than a helper's."""
    text = state.get("incoming_text") or ""
    if not text.strip():
        return False
    if _OWN_PASSPORT_EXPLICIT.search(text):
        return True
    # Once established it STAYS established until they mention a helper again,
    # which is what lets "why not?" land here rather than being met with the
    # next collection question. The unplaceable-nationality branch gets this
    # free because its evidence is a stored FIELD; ours is a message, so it is
    # remembered explicitly - and a correction still costs nothing, because
    # naming a helper takes the turn straight back to the collection.
    if "own_passport" in (state.get("flagged_once") or []):
        return not _HELPER_WORD.search(text)
    if _MY_PASSPORT.search(text) and not _HELPER_WORD.search(text):
        return bool(str(collected.get("helper_name") or "").strip())
    return False


# A HELPER asking about her OWN home leave, inside a service written entirely
# for the employer.
#
# Live 2026-09-18, the agency's own test: "hey i want to go home for personal
# purpose" -> "May I know your name?" -> "myself kareena" -> "Thanks, kareena.
# May I know your HELPER's name?" - put to the helper. She said "i said i want
# to go home i am helper" and was asked her name a second time, wrote "are you
# out of your mind i told you my name is kareena", and four questions later
# received the employer's closing briefing: "$250", "Copy of your employer's
# NRIC", "Copy of your Work Permit", and "Please book your air ticket now and
# send us a copy" - a bill she does not pay, a document that is not hers, and
# an instruction she cannot act on.
#
# It is the 2026-09-17 passport defect one service along, and it has the same
# cause: all twelve `home_leave` knowledge-base rows are written to the
# employer ("What do I need to do as the employer...") and all four questions
# are about "her", but none of that is a TEST, so the model reworded the
# questions for whoever was in front of it and the flow never noticed. The
# briefing is what gives it away: "Copy of your EMPLOYER'S NRIC" beside "Copy
# of YOUR Work Permit" is the employer's list with half the pronouns swapped.
#
# `home_leave` is hard-forced to contact_type='employer' in the classifier
# (_CONTACT_BY_INTENT), which is right for almost all of it - this is the one
# shape it gets wrong, and she says so in the first person.
#
# (1) EXPLICIT - she identifies herself, or says something only a helper says.
#     This WINS over _HELPER_WORD below, because "i am helper" and "my
#     employer" both contain the word that would otherwise rule them out.
_SPEAKING_AS_HELPER = re.compile(
    r"\b(?:i\s*am|i'?m|im)\s+(?:a\s+|the\s+|your\s+)?"
    r"(?:helper|maid|domestic\s+worker|fdw|dh)\b"
    r"|\bi\s+work\s+as\s+(?:a\s+|the\s+)?(?:helper|maid|domestic\s+worker)\b"
    r"|\bmy\s+(?:current\s+)?(?:employer|boss|madam|ma'?am|sir)\b",
    re.IGNORECASE,
)

# (2) CONTEXTUAL - a first-person home leave with no helper named anywhere in
#     the sentence. An employer says "my helper wants to go home" or "I want to
#     send her home"; only she says "I want to go home". The helper-word test
#     is what keeps the two apart, and it is why the employer transcript from
#     the same afternoon ("hey i my helper wants to go home") is untouched.
#     Nothing may stand between the verb and "go home" except a filler word.
#     "I want HER to go home" is the employer saying the same sentence about
#     somebody else, and it carries no helper word to be caught by - so the gap
#     is closed rather than widened, the way _NO_PREFERENCE is anchored.
#     2 Nov phone test: "i am sick i wanna go home" matched nothing ("wanna"),
#     so she was asked her helper's name twice in a row. The colloquial forms
#     (wanna / wana / gonna / gotta, "i'd like"), and going back to her own
#     country or village, count too (`OWN_LEAVE_COLLOQUIAL`).
OWN_LEAVE_COLLOQUIAL = True
_WANT = (r"(?:want|need|would\s+like|wish|plan|am\s+planning|wanna|wana|wan|gonna|gotta|"
         r"'?d\s+like)" if OWN_LEAVE_COLLOQUIAL
         else r"(?:want|need|would\s+like|wish|plan|am\s+planning)")
_OWN_HOME_LEAVE = re.compile(
    r"\bi\s*" + _WANT + r"\s+(?:to\s+)?"
    r"(?:really\s+|just\s+|also\s+)?go(?:ing)?\s+(?:back\s+)?home\b"
    + (r"|\bi\s*" + _WANT + r"\s+(?:to\s+)?(?:really\s+|just\s+)?go\s+back\s+to\s+my\s+"
       r"(?:own\s+)?(?:country|hometown|home\s*town|village|family|kampung|province|"
       r"philippines|indonesia|myanmar)\b" if OWN_LEAVE_COLLOQUIAL else "")
    + r""
    r"|\bcan\s+i\s+go\s+(?:back\s+)?home\b"
    r"|\bi\s+(?:want|need|would\s+like|wish)\s+(?:to\s+)?"
    r"(?:take\s+|apply\s+for\s+|go\s+on\s+)?(?:my\s+)?home\s+leave\b"
    r"|\bmy\s+home\s+leave\b"
    r"|\bi\s+am\s+going\s+(?:back\s+)?home\b"
    # "Hey I need leave for 1 month" (live, 4551, 2026-10-08) - a first-person
    # request for LEAVE, which only the helper makes about herself.
    r"|\bi\s+(?:want|need|would\s+like|wish)\s+(?:to\s+(?:take|apply\s+for)\s+)?"
    r"(?:a\s+|some\s+)?(?:\d+|one|two|three)?\s*(?:days?|weeks?|months?)?\s*(?:of\s+)?leave\b",
    re.IGNORECASE,
)


def _home_leave_for_herself(state: ConversationState) -> bool:
    """Whether the HELPER is the one asking about this home leave."""
    text = state.get("incoming_text") or ""
    if not text.strip():
        return False
    if _SPEAKING_AS_HELPER.search(text):
        return True
    # Remembered for the same reason `own_passport` is: "why not?", "who do I
    # ask then?" and "can you help me" all land back here instead of being met
    # with "May I know your helper's name?". Naming a helper releases it, so an
    # employer who wandered in is back on the collection with no special case.
    if "helper_home_leave" in (state.get("flagged_once") or []):
        return not _HELPER_WORD.search(text)
    return bool(_OWN_HOME_LEAVE.search(text)) and not _HELPER_WORD.search(text)


def _known_transfer_case(state: ConversationState) -> str | None:
    """Which of the two direct-hire routes applies, if we have been told yet.

    Read straight off the collected field rather than guessed from the message,
    so the answer is either on the record or it is not.

    Keyed on `helper_transfer_case` since 2026-09-17. It read `helper_location`
    until then, and that field was three-way ("in Singapore / in her home
    country / working in another country") where the route is two-way - a
    helper is either on a work permit here, which skips the embassy and the
    flight, or she is not. The agency collapsed the question for that reason,
    and the guard is keyed on the same answer it always wanted: not where she
    is, but whether this is a transfer case.
    """
    value = str(
        (state.get("collected_info") or {}).get("helper_transfer_case") or ""
    ).strip()
    return value or None


def _known_nationality(state: ConversationState) -> str | None:
    """The PH/ID/MM code this conversation is about, if we have it yet.

    Same source and same normalisation as rag_retriever._nationality, so the
    note below fires on exactly the turns where the retrieval filter was
    dropped. 'none' is "no preference", which is the absence of an answer, not
    an answer.

    That "same source" was a claim rather than a fact until 2026-09-22: this
    read `nationality` alone while rag_retriever read `preferred_nationality`
    as well, so on a HIRING turn the retrieval filter narrowed and this
    returned None. It did not show, because the only services keyed on a
    nationality were passport renewal and home leave, and both ask
    `nationality` outright. Adding the hiring and transfer fees to
    FEE_BY_NATIONALITY is what made the gap load-bearing - an employer answers
    "Filipino" into `preferred_nationality`, and without this every hiring
    briefing would have deferred a fee we hold. Section 9.8, one definition
    read by two callers, found by using the second one.
    """
    return nationality_for_turn(state)


# A replacement is priced only where the agency gave us a price for it: the
# "replacement and documentation fee" of the package the helper came with,
# which covers 2 replacements within 6 months (filed under new_hiring and
# transfer, per nationality). Agency, 2026-10-09, asked how the replacement
# closing should treat cost: quote that fee when the helper being replaced was
# placed by us less than 6 months ago, and defer everything else to our agent.
# Both tests FAIL TOWARDS DEFERRING: a tenure we cannot read, or an origin that
# is not plainly ours, quotes nothing - a package fee quoted to a client whose
# helper is outside the package is a price they will be held to.
_REPLACEMENT_PERIOD_MONTHS = 6
_TENURE = re.compile(
    r"(\d+(?:\.\d+)?|an?|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)"
    r"\s*(days?|weeks?|wks?|months?|mths?|mos?|years?|yrs?)\b",
    re.IGNORECASE,
)
_TENURE_WORDS = {
    "a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11,
    "twelve": 12,
}
_PLACED_BY_US = re.compile(
    r"placed by us|ming\s*hwee|minghwee|through you|from you|by you|your agency|\byes\b",
    re.IGNORECASE,
)
_NOT_PLACED_BY_US = re.compile(
    r"\bno\b|\bnot\b|elsewhere|another|other agency|different|direct",
    re.IGNORECASE,
)


def months_with_us(value: object) -> float | None:
    """How long the helper has been with them, in months, or None if unclear.

    The longest span named wins, so "1 year and 2 months" is not read as two
    months. Anything we cannot read plainly is None, never a guess.
    """
    best = None
    for amount, unit in _TENURE.findall(str(value or "")):
        number = _TENURE_WORDS.get(amount.lower())
        if number is None:
            number = float(amount)
        unit = unit.lower()
        months = (
            number / 30 if unit.startswith("d")
            else number / 4.33 if unit.startswith("w")
            else number * 12 if unit.startswith("y")
            else number
        )
        best = months if best is None else max(best, months)
    return best


def placed_by_us(value: object) -> bool:
    """The helper being replaced came through Ming Hwee - from our records
    ("from Ming Hwee - placed by us") or the client's own plain yes."""
    text = str(value or "")
    return bool(_PLACED_BY_US.search(text)) and not _NOT_PLACED_BY_US.search(text)


def replacement_package_fee_due(state: ConversationState) -> bool:
    """A replacement inside the package replacement period: we may quote its
    replacement and documentation fee. Read by the retriever (to fetch those
    rows) and by the closing briefing (to quote them and lift the cost guard)."""
    if (state.get("service_type") or "") != "replacement":
        return False
    collected = state.get("collected_info") or {}
    if not placed_by_us(collected.get("helper_from_us")):
        return False
    months = months_with_us(collected.get("helper_tenure"))
    return months is not None and months < _REPLACEMENT_PERIOD_MONTHS


def replaced_helper_nationality(state: ConversationState) -> str | None:
    """The PH/ID/MM code of the helper being REPLACED - from our placement
    record only. Never the nationality wanted for the new helper, which is a
    different person and does not decide the package fee."""
    placed = state.get("placed_helper")
    if not isinstance(placed, dict):
        return None
    code = lead_service.nationality_code(placed.get("nationality"))
    return code if code in ("PH", "ID", "MM") else None


def nationality_for_turn(state: ConversationState) -> str | None:
    """nationality_in_play, minus a nationality that belongs to the PREVIOUS
    request's helper (see nationality_carries). rag_retriever and this node
    both read it; both run before the collector's switch reset has dropped it."""
    collected = dict(state.get("collected_info") or {})
    resolved = ticket_service.resolve_service(state.get("service_type"), effective_contact_type(state))
    if not nationality_carries(state.get("collected_service"), resolved) or (
        resolved in _HELPER_SPECIFIC_NATIONALITY and finished_collection(state)
    ):
        collected.pop("nationality", None)
    return lead_service.nationality_in_play(collected, state.get("incoming_text"))


def finished_collection(state: ConversationState) -> str | None:
    """The topic, if the collection still in memory is one that already became
    a ticket our team has since resolved or closed.

    Live, conversation 3766, 2026-10-08: CB-2026-0029 (Choral's work permit
    renewal) was resolved in the dashboard, and the next turn that reached the
    collector - "can you tell me the nationality of choral" - found the old
    answers complete and filed them again as CB-2026-0030. "Tell me about your
    agency" did the same to a resolved home leave (CB-2026-0028). Nothing
    else ever clears a collection: an OPEN ticket parks the topic, and a
    resolved one lifted the park and handed the stale answers straight back.

    It is the finished collection while it has nothing left to ask (a field
    asked and never answered counts as asked - the ticket filed it "not
    provided"), and until the collector has restarted it once for that same
    ticket (`restarted_topics`). The marker is what keeps a NEW request for the
    same service from being mistaken for the old one once its own questions
    are all out: the topic stays completed until the new ticket is raised.
    """
    contact = effective_contact_type(state)
    service = ticket_service.resolve_service(state.get("service_type"), contact)
    if not service or state.get("collected_service") != service:
        return None
    key = ticket_service.topic_key_for(service, contact, state.get("intent"))
    if not key or key in (state.get("blocked_topics") or {}):
        return None
    done = (state.get("completed_topics") or {}).get(key)
    if not isinstance(done, dict):
        return None
    if (state.get("restarted_topics") or {}).get(key) == done.get("ticket_number"):
        return None
    collected = state.get("collected_info") or {}
    asked = state.get("asked_field_counts") or {}
    if not collected:
        return None
    if any(not asked.get(field.key) for field in ticket_service.missing_fields(service, collected)):
        return None
    return key


def asks_for_service_again(state: ConversationState) -> bool:
    """A new request for a service, as opposed to a turn merely labelled with
    one ("okayy" came back intent=renewal, live): it names the work, or asks
    for it."""
    text = state.get("incoming_text") or ""
    return bool(_named_service(text) or _WANTS_SERVICE.search(text))


def _is_first_contact(state: ConversationState) -> bool:
    """Whether we have never said anything to this client before.

    A function rather than a local, because it was a local: the intro note read
    `first_contact` eighty lines above the line that assigned it, and every
    single turn raised UnboundLocalError. Live 2026-09-04 14:02, and the graph
    caught it as "bot_confused" and handed each message to a human, so the
    client got silence rather than an error — the failure looked like the bot
    ignoring them.

    "Said anything" means CLAIRE said anything: a history full of our human
    team's messages is still one she has never spoken in (2026-10-07,
    conversation 26 - see guards.claire_has_spoken).
    """
    return not claire_has_spoken(state.get("history_text") or "")


def _prior_hires(state: ConversationState) -> int:
    """Placements on file for this number, coerced safely to an int."""
    try:
        return int(state.get("prior_hires") or 0)
    except (TypeError, ValueError):
        return 0


def _undecidable_gate_keys(service_type: str, collected: dict[str, Any]) -> list[str]:
    """Gate keys holding a value that opens NOTHING. The question was not answered.

    A disambiguating question exists to open one of two branches. Gate.state()
    ends `return "open" if _mentions(value, matches) else "closed"`, so a value
    matching neither list CLOSES the gate - and where two opposing gates key off
    the same field, a value recognised by neither closes BOTH and the flow has
    nowhere left to go.

    Live, 2026-09-07, ticket CB-2026-0004. "Hi I'm looking for a transfer
    helper" was extracted as transfer_direction='transfer' - true, useless, and
    matching neither _TAKING_ON_TRANSFER nor _RELEASING_HELPER. Both gates
    closed, which shut all six of the fields that would have qualified the
    request, and the only ungated field left in transfer_employer was
    `timeline`. So the entire conversation was "when are you hoping to have the
    transfer arranged?" -> "Asap" -> collection complete -> live agent, and the
    ticket that reached the agent read:

        {'timeline': 'as soon as possible - within 2 weeks',
         'transfer_direction': 'transfer'}

    Nothing about what the client needs, their household, or a nationality -
    the client's own words: "Live agent won't be able to do any candidate
    matching just based on [that]".

    This is deliberately generic: every gated service (transfer_employer,
    insurance, direct_hiring, new_hiring) can hit it the moment the extractor
    returns a plausible-sounding value the gate does not recognise.
    """
    gated: dict[str, list[Any]] = {}
    for field in ticket_service.fields_for(service_type):
        if field.gate:
            gated.setdefault(field.gate.field, []).append(field.gate)

    stuck = []
    for key, gates in gated.items():
        value = str((collected or {}).get(key) or "").strip()
        if not value or value.lower() == ticket_service.UNANSWERED:
            continue  # genuinely unanswered - the gates are undecided, which is right
        if not _gates_are_exhaustive(service_type, key, gates):
            continue
        if not any(gate.state(collected) == "open" for gate in gates):
            stuck.append(key)
    return stuck


def _gates_are_exhaustive(
    service_type: str, key: str, gates: list[Any]
) -> bool:
    """Whether opening NO gate really means the question was not answered.

    It only means that where the gates cover the whole answer space. On
    `transfer_direction` they do: two opposing gates, two options, every valid
    answer opens one of them, so a value opening neither is a value we did not
    understand.

    On `requirement` they emphatically do not, and shipping the rule without
    this test broke a live conversation on 2026-09-08. Its gates are
    `children_detail` (childcare) and `elderly_detail` (eldercare) - partial
    branches off a field whose own options include "general housework and
    cooking", which is a complete, correct answer that opens neither. So the
    client said "General house work", the value was blanked as undecidable and
    the question re-asked; they answered "Only general housework" and it was
    blanked again; the third time they wrote "I have tell several time I need
    general housework" and the flow only moved on because max_asks ran out.
    Their words, on the second re-ask, are the whole bug report.

    Derived from the field's own declared options rather than a list of
    exempt keys, so a new gate or a reworded option cannot leave this stale.
    A field with no options cannot be checked and is left alone - the rule is
    off unless it can be shown to be safe.
    """
    field = next(
        (f for f in ticket_service.fields_for(service_type) if f.key == key), None
    )
    if not field or not field.options:
        return False
    return all(
        any(gate.state({key: option}) == "open" for gate in gates)
        for option in field.options
    )


# Which of the two opposite things an employer means by "transfer", read off
# their own words instead of put back to them as a question.
#
# Agency, 2026-09-18, on being asked "Are you looking to take on a transfer
# helper already in Singapore, or to release your current helper to another
# employer?" one message after opening with "hi i want transfer helper":
# "this does not make any sence, because if someone is coming and telling that
# i want transfer helper it means user intent is clear that he/she want
# transfer helper that is already in singapore".
#
# This is the fix section 9.12 named and did not take - "resolving the
# direction from the client's own opening message, which almost always says
# it" - and it is worth being clear about why the other one was not enough.
# `transfer_direction` HAS options and the extractor is not constrained to
# them, so it keeps returning the bare word "transfer": true, useless, and
# recognised by neither gate. `_undecidable_gate_keys` then does its job
# correctly and re-asks, which is how a question the client had already
# answered came back at them.
#
# The two patterns are NOT mirror images, and the asymmetry is the whole of the
# accuracy here: a release is always written with a possessive - "transfer MY
# helper", "release HER", "my current helper to another employer" - while
# taking one on is written with "transfer" as an adjective, "a transfer
# helper". "transfer my helper" therefore matches only the release pattern and
# "transfer helper" only the take-on one, which is the pair of sentences this
# has to tell apart.
_RELEASES_THEIR_OWN = re.compile(
    r"\b(?:transfer|release|send|move|pass)\s+(?:out\s+)?"
    r"(?:my|our|her|his|the|this)\s+(?:current\s+|existing\s+|own\s+)?"
    r"(?:helper|maid|worker|domestic\s+helper|mdw)\b"
    r"|\btransfer(?:ring)?\s+(?:her|him)\b"
    r"|\brelease\s+(?:my|our|her|his|the)\b"
    r"|\btransfer(?:ring)?\s+out\b"
    r"|\blet\s+(?:her|him)\s+go\b"
    r"|\b(?:my|our)\s+(?:current\s+|existing\s+)?(?:helper|maid)\b"
    r"[^.?!]{0,40}?\b(?:to\s+)?(?:another|new|different)\s+employer\b",
    re.IGNORECASE,
)

_TAKES_ON_A_TRANSFER = re.compile(
    r"\btransfer(?:red)?\s+(?:helper|maid|worker|domestic\s+helper|mdw)\b"
    r"|\b(?:tak(?:e|ing)\s+(?:on|over))\b[^.?!]{0,30}?\btransfer\b"
    r"|\btransfer\b[^.?!]{0,25}?\balready\s+in\s+singapore\b"
    r"|\b(?:looking|want|wants|need|needs|hire|hiring)\s+(?:for\s+)?(?:a\s+)?transfer\b",
    re.IGNORECASE,
)

# Two of the field's own options, so the value we write is one the gates
# already recognise. Asserted against `Field.options` in selfcheck_flows.py
# rather than trusted: a value outside them opens neither gate, which is the
# exact deadlock this function exists to end. The third option (returning her
# to us, 2026-09-29) is only ever reached by asking.
_TAKING_ON_VALUE = "taking on a transfer helper"
_RELEASING_VALUE = "releasing your current helper"


def _direction_is_decided(service_type: str, collected: dict[str, Any]) -> bool:
    """Whether the stored direction already opens one of the two branches.

    The same test `_undecidable_gate_keys` makes, derived from the flow's own
    gates rather than from an imported pair of private constants.
    """
    gates = [
        field.gate
        for field in ticket_service.fields_for(service_type)
        if field.gate and field.gate.field == "transfer_direction"
    ]
    return any(gate.state(collected) == "open" for gate in gates)


def _transfer_direction_said(
    state: ConversationState, service_type: str, collected: dict[str, Any]
) -> str:
    """The direction the client has just stated in so many words, or "".

    Only ever fills a direction that is NOT already decided. A client who has
    answered the question, or whose earlier message already settled it, is left
    alone - flipping a live collection's direction mid-flow on the strength of
    one sentence would strand every gated field behind it, which is the failure
    `_undecidable_gate_keys` was written to end rather than to cause.

    Fails towards ASKING: a message that matches both patterns, or neither,
    returns "" and the disambiguating question is put exactly as it is today.
    """
    if service_type != ticket_service.TRANSFER_EMPLOYER:
        return ""
    text = state.get("incoming_text") or ""
    if not text.strip() or _direction_is_decided(service_type, collected):
        return ""
    releasing = bool(_RELEASES_THEIR_OWN.search(text))
    taking_on = bool(_TAKES_ON_A_TRANSFER.search(text))
    if client_facts.ANSWER_ALREADY_GIVEN and not releasing and not taking_on:
        # Said a message or two earlier, or across several short ones ("Any
        # helper not scared of pets" / "Myanmar" / "Transfer").
        text = client_facts.this_enquiry(dict(state))
        releasing = bool(_RELEASES_THEIR_OWN.search(text))
        taking_on = bool(_TAKES_ON_A_TRANSFER.search(text) or (
            re.search(r"\b(?:any|need|want|looking\s+for)\b[^.?!\n]{0,20}\b(?:helper|maid)\b", text, re.I)
            and re.search(r"\btransfer\b", text, re.I)))
    if releasing == taking_on:
        return ""
    return _RELEASING_VALUE if releasing else _TAKING_ON_VALUE


def _settled_transfer_direction(
    state: ConversationState,
    service_type: str,
    previous: dict[str, Any],
    collected: dict[str, Any],
) -> str:
    """The direction to write this turn: what they said, or what already stood.

    The second half was found by REPLAYING the agency's own transcript against
    the real model rather than by reading the code, and it is the half that
    makes the first one hold. `collected = {**previous, **extracted}`, so the
    extractor wins over what is already on file - by design, because a client
    correcting us must beat our own fill (2026-09-17). The cost is that the
    extractor handing back the same undecidable word on a LATER turn silently
    overwrites a direction that was already settled, and the flow then asks the
    question again exactly as it did before. Live: turn one settled it, turn two
    ("myself sanjay dutt") returned "transfer" once more, and the
    disambiguating question came back.

    A value that opens no branch is not an answer, so it may not replace one
    that does. Narrow on purpose: it only ever restores THIS field's own
    previous value, and only when the new one decides nothing - a real
    correction ("actually I want to release my own helper") decides something,
    opens the other gate, and wins as it should.
    """
    said = _transfer_direction_said(state, service_type, collected)
    if said:
        return said
    if service_type != ticket_service.TRANSFER_EMPLOYER:
        return ""
    if _direction_is_decided(service_type, collected):
        return ""
    if _direction_is_decided(service_type, previous):
        return str(previous.get("transfer_direction") or "")
    return ""


def _speaks_as_helper(state: ConversationState) -> bool:
    """The helper herself, on a number that may be her employer's."""
    return bool(_home_leave_for_herself(state) or _HOLDER_IS_SENDER in (state.get("flagged_once") or [])
                or _whose_passport(state, dict(state.get("collected_info") or {})) == "sender")


def _known_fields(
    state: ConversationState, service_type: str | None = None
) -> dict[str, str]:
    known: dict[str, str] = {}

    # The name on their FILE. Filled before the lead and the push name, because
    # a master record is the strongest thing we have and the one the agency
    # means by "if the name is in the database". Absent for a number we have
    # never matched, which is exactly when the flow must ask.
    record_name = str(state.get("record_name") or "").strip()
    # Dec 2026 FIX 6 (NAME_GUARD): only a name given in THIS conversation - never
    # one from a record, a lead, a case, a placement or the WhatsApp profile.
    if record_name and not _names.NAME_GUARD_ENABLED:
        known["full_name"] = record_name[:300]
    # 29 Dec 2026 (NAME_NEVER_REASK, the client's instruction): a name we hold -
    # given in this chat, on their record or their lead - is used, not asked for.
    # "I'm not X" still takes it back (name_removed). Not on a helper's own
    # flow: the number may be her employer's, and she has her own confirmation.
    if (client_facts.NAME_NEVER_REASK and service_type not in ticket_service.CANDIDATE_SERVICES
            and not (service_type in ("home_leave", "passport_renewal") and _speaks_as_helper(state))):
        stored = client_facts.held_name(dict(state))
        if stored:
            known["full_name"] = stored[:300]

    # Thomas, 2026-10-15: a helper is not asked "Is this the best number to
    # reach you on?" - she is writing from it. No digits here: collected values
    # reach the prompt, and the number is on the conversation already.
    if ticket_service.CONTACT_NUMBER_FROM_WHATSAPP and state.get("phone"):
        known["contact_number"] = "the WhatsApp number she is writing from"

    # Whether they are a returning client is a matter of record, not a question,
    # and as of 2026-09-04 it is NEVER asked either way. The webhook counts this
    # number's non-archived `placements` rows every turn and the answer is
    # filled from that count, so the field reaches the ticket without a question
    # ever going out.
    #
    # Zero is read as "first time with us" on the client's explicit instruction:
    # not being in the database IS the answer, and asking a brand-new client
    # whether they have hired with us before is a question whose answer we
    # already have. The cost, accepted knowingly: someone who hired through us
    # under a different number, or long enough ago that no placement was
    # recorded, is filed as a first-timer. The agent sees the wording below and
    # can tell the two apart — "no placement on record" is a statement about our
    # records, not about the client.
    prior_hires = _prior_hires(state)
    if prior_hires:
        known["first_time_hire"] = (
            f"hired through us before - {prior_hires} placement"
            f"{'s' if prior_hires > 1 else ''} on record"
        )
    else:
        known["first_time_hire"] = "first time with us - no placement on record"

    # ... and a client we have placed a helper for did not find us on Google.
    # Asking them how they heard about us is the same question as asking
    # whether they are returning, one step removed, and the client called it
    # out on 2026-09-08. Only filled when there IS a placement: zero means "no
    # placement on record", which is not evidence of how a first-timer found
    # us, so a first-timer is still asked.
    if prior_hires:
        known["referral_source"] = "returning client - placed with us before"

    # The helper on their file, when our records name exactly one. Ahead of the
    # lead below because a placement is a harder fact than an enquiry: `leads`
    # records what somebody once said they wanted, `placements` records a helper
    # we actually placed. Both are filtered by allowed_keys at the call site, so
    # this only ever reaches a flow that asks about the employer's own helper
    # (passport_renewal, replacement, transfer_employer) — never new_hiring,
    # which has no helper_name, and never a candidate flow, where the contact is
    # the helper and matched_employer_id is None.
    placed = state.get("placed_helper")
    # ...but on the services that CONFIRM a helper (agency, 2026-10-08) she is
    # offered, not assumed: one placement on file does not mean this request
    # is about her. confirmed_helper() fills these once the client says so.
    if isinstance(placed, dict) and service_type not in HELPER_CONFIRM_SERVICES:
        for field_key, value in placed.items():
            text = str(value or "").strip()
            if not text:
                continue
            if field_key == "nationality":
                text = _NATIONALITY_NAMES.get(text, text)
            known.setdefault(field_key, text[:300])

    # Where THIS helper came from, answered from the records rather than put to
    # anyone. The agency, 2026-09-17, on seeing it asked live: "chatbot should
    # check the backend - if the user exists then this question didn't come,
    # and if the user is new then also this message should not, because if the
    # user is new it means the work permit is not from Ming Hwee."
    #
    # The second half is the one that settles it, and it is not a preference.
    # `prior_hires` counts every non-archived placement on this number, so a
    # zero is not an absence of evidence - it IS the answer. We cannot have
    # placed this helper with an employer we have never placed anyone with.
    # That is the reading `first_time_hire` has taken since 2026-09-04 ("not
    # being in the database is the answer") and it carries the same accepted
    # cost in the same words: a client who hired through us on a different
    # number reads as "no placement on record", which is a statement about our
    # records rather than about them, so a consultant can tell the two apart.
    #
    # This REVERSES the note on `ticket._HELPER_FROM_US`, which argued the
    # question had to be asked because a positive count does not identify WHICH
    # helper. That half is still true - it is why the third branch says what we
    # hold instead of claiming her - but it was never an argument for asking a
    # brand-new client, which is most of the people this service is for.
    #
    # No branch carries a digit, deliberately: these values are grounding for
    # `ungrounded_figures`, and a count in here is a number the model may then
    # quote back (2026-09-09 D).
    if not prior_hires:
        known["helper_from_us"] = "hired elsewhere - no placement on record"
    elif isinstance(placed, dict) and placed.get("helper_name"):
        known["helper_from_us"] = "from Ming Hwee - placed by us"
    else:
        # Placements on file, but not one we can pin to a helper -
        # `get_placed_helper` returns nothing unless there is exactly ONE live
        # placement naming a candidate, and live only 2 of 6 rows did. Saying
        # what our records hold beats both alternatives: claiming she is ours
        # puts a guess on a ticket, and asking is the question the agency has
        # just had removed. The consultant has her name on the same ticket and
        # the placement list one click away.
        known["helper_from_us"] = (
            "placed with us before - this helper not matched on file"
        )

    # Batch E item 6: a name they already gave us in this chat is not asked again.
    if NO_NAME_REASK and not known.get("full_name"):
        earlier = name_given_earlier(state.get("history_text") or "")
        if earlier:
            known["full_name"] = earlier[:300]

    lead = state.get("matched_lead")
    if not isinstance(lead, dict):
        return _with_push_name(state, known, service_type)

    # leads.full_name is the EMPLOYER's name; leads_candidate.full_name is the
    # helper's. The same column answers helper_name only on a candidate lead —
    # mapped unconditionally it filed a replacement ticket reading "Helper:
    # Vaidik Dubey", which is the employer, and the client was never asked who
    # the helper actually is.
    is_candidate_lead = (state.get("lead_kind") or "").strip().lower() == "candidate"

    for column, field_key in _LEAD_FIELD_SOURCES:
        if field_key == "helper_name" and not is_candidate_lead:
            continue
        # FIX 6: "Lucas" was lead L-2026-0001's full_name, written by the bot
        # from an earlier test chat on the same number. A lead's name is never
        # the client's name in this conversation.
        if _names.NAME_GUARD_ENABLED and column == "full_name":
            continue
        # 29 Dec 2026: the lead's other columns are what an EARLIER enquiry said
        # (live: a phone call's "return helper to agency due to lost money
        # incident" was listed as this hire's help needed). Never prefilled.
        if client_facts.FRESH_ENQUIRY_RESET and column != "full_name":
            continue
        value = str(lead.get(column) or "").strip()
        # 'not provided' is what the collector records for a field the client
        # would not answer. Reusing it would make the refusal permanent.
        if not value or value.lower() == UNANSWERED:
            continue
        if column in {"nationality", "preferred_nationality"}:
            value = _NATIONALITY_NAMES.get(value, value)
        # §23.7 — a client who would not give a name got "WhatsApp Lead +65...".
        # That is a placeholder, not something to tell them we already know.
        if field_key in {"full_name", "helper_name"} and value.lower().startswith("whatsapp lead"):
            continue
        known.setdefault(field_key, value[:300])
    return _with_push_name(state, known, service_type)


def _with_push_name(
    state: ConversationState,
    known: dict[str, str],
    service_type: str | None = None,
) -> dict[str, str]:
    """Fall back to the WhatsApp push name for full_name, when it is one.

    Applied last, so a name the client actually gave us on an earlier enquiry
    (the lead row above) always wins over whatever they set on their profile.
    Only ever full_name — never helper_name: the push name belongs to whoever
    holds the phone, and on a replacement or transfer enquiry that is the
    employer, not the helper being asked about.
    """
    # ...and on some flows it is not a fallback at all. See
    # ticket.NAME_FROM_RECORD_ONLY: a passport renewal asks for the name unless
    # our own records hold it, because the push name is a profile label and this
    # flow is collecting the name that goes on paperwork.
    if service_type in ticket_service.NAME_FROM_RECORD_ONLY or _names.NAME_GUARD_ENABLED:
        return known
    push_name = str(state.get("customer_name") or "").strip()
    if not known.get("full_name") and _looks_like_a_person(push_name):
        known["full_name"] = push_name[:300]
    return known


FALLBACK_QUESTION = "Sorry, could you tell me a bit more about what you need?"
# CONFIRM_BEFORE_CLOSE: a question asked while confirming the details. PENDING
# THOMAS APPROVAL.
_CONFIRM_ANSWER_INSTRUCTION = (
    "The client has been shown the details they gave and asked to confirm them, and "
    "has asked a question instead. Answer that question in one or two sentences, from "
    "the records above only. Do not ask any question, do not repeat or summarise their "
    "details, and do not say anything about a handover - the confirmation question is "
    "added after your answer."
)

FALLBACK_CLOSING = (
    "Noted, thanks for the details. I've passed this to our team and a live agent "
    "will connect with you shortly. Anything else I can help you with?"
)
FALLBACK_ACKNOWLEDGEMENT = (
    "Got it. A live agent will pick this up and connect with you shortly. "
    "Is there anything else I can help with in the meantime?"
)

# Values that only mean anything as an answer to a question that was asked.
#
# The extractor is told to record "no preference" when a client says "any" or
# "up to you", which is right — but it also applies it to fields nobody has
# raised. One message, "can you find 3 myanmar maid for my elderly mother",
# produced a complete new_hiring ticket claiming the client had no preference on
# experience, budget and timeline. Sales then works a lead whose requirements
# were never established, and the client is never asked.
# Deferring the choice back to us is not a preference. The optional lead-in
# matters: this was anchored hard at ^, so "whatever you want" matched and
# "you do whatever you want" did not - and the second is how people say it.
# Live, 2026-09-10, on a replacement enquiry (ticket CB-2026-0006).
#
# The prefix list is deliberately pure filler - pronouns and auxiliaries that
# cannot introduce a real answer. "want" is NOT in it: "I want any Filipino"
# is a preference, not the absence of one.
_NO_PREFERENCE = re.compile(
    r"^(?:(?:i|you|we|it|its|it'?s|that|that'?s|thats|just|do|really|honestly|please)\s+){0,3}"
    r"(any|anything|any\s?one|no\s+preference|no\s+pref|up\s+to\s+you|you\s+decide|"
    r"doesn'?t\s+matter|does\s+not\s+matter|whatever|either|both|flexible|open)\b",
    re.IGNORECASE,
)

_SINGAPORE = re.compile(r"\b(?:singapore|singaporean|sg)\b", re.IGNORECASE)

SINGAPORE_NOT_HOME_NOTE = (
    "\n\nTheir answer to the nationality question was Singapore. Home leave is "
    "her trip back to her HOME country, so Singapore - where she works - is not "
    "the answer we need. Say that briefly and kindly, and ask which country she "
    "is from (the country of her passport)."
)

# Any sign in the MESSAGE of an open answer, for checking an extracted "no
# preference" against what the client actually wrote. Broad on purpose: it only
# has to fail on a message that is plainly about something else.
_SAYS_NO_PREFERENCE = re.compile(
    r"\b(no|not|none|nothing|any|anything|any\s?one|whatever|either|both|flexible|"
    r"open|up\s+to\s+you|you\s+decide|doesn'?t\s+matter|does\s+not\s+matter|"
    r"don'?t\s+mind|not\s+sure|no\s+idea|don'?t\s+know|fine|ok|okay)\b",
    re.IGNORECASE,
)

# After this many attempts at the same field, take the client at their word and
# move on. "I don't have this kind of stuff" is an answer; asking a ninth time —
# which is what happened live on a replacement case reference — is not
# persistence, it is a machine that cannot hear.
MAX_ASKS_PER_FIELD = 3
UNANSWERED = "not provided"

def _restates_the_service(text: str, service_type: str | None) -> bool:
    """Is this value nothing but the name of the service they asked for?

    Live 2026-09-18, found by REPLAYING the direct-hire transcript rather than
    by reading the code, and reproduced 4 runs of 4 against the real
    extractor. The opening message "i want to do direct hire" filled
    `helper_transfer_case` - "Is she currently in Singapore, working under a
    Work Permit with another employer?" - with the value **"direct hire"**.

    A filled field is never put to anyone, so the one question that decides
    the ROUTE was never asked: whether she is a transfer case governed by MOM
    requirements or a standard placement, which is the difference between 2-3
    weeks and 4-6, decides whether the notice-period question applies at all,
    and is the only thing that field exists for (2026-09-17).

    The same shape as the care-type defect (2026-09-07, again 2026-09-16) and
    `replacement_preferences` (2026-09-10): a value that restates the ENQUIRY,
    filed as the answer to a question about something else.

    Only where it names the service IN HAND, not any service. `current_helper_exit`
    offers "going home", which `_named_service` reads as `home_leave` - a real
    option on the replacement flow, and dropping it would be a regression on a
    flow the agency signed off hours earlier. And `transfer_direction`'s junk
    value "transfer" resolves to `transfer`, not to `transfer_employer`, so the
    machinery built for it on 2026-09-18 is untouched.
    """
    stripped = re.sub(r"[^a-z ]+", " ", (text or "").lower())
    stripped = re.sub(
        r"^\s*(?:i\s+)?(?:want|need|would\s+like|looking|am\s+looking|for|to|do|a|the)\s+",
        "",
        stripped,
    ).strip()
    if not stripped or len(stripped.split()) > 3:
        return False
    return _named_service(stripped) == service_type


# A field whose written question asks WHEN. Derived from the question rather
# than written out as a list of keys, for the reason every other set in this
# file has had to be re-derived at least once: a rule written over the flow
# that was reported is false on the other seven until somebody checks. There
# are eight of these across the services - `start_timeline`, `availability`,
# `helper_availability`, `timeline`, `permit_expiry`, `policy_expiry`,
# `leave_dates` and `passport_expiry` - and every one of them is exposed to
# the same shape.
_ASKS_WHEN = re.compile(r"\bwhen\b|\bhow\s+soon\b", re.IGNORECASE)

# How much of another answer has to reappear before this counts as an echo.
# Four characters, so "no", "yes" and "PH" cannot make every sentence
# containing them look like a restatement - "no idea, maybe next month"
# contains "no", and dropping that would be worse than the defect.
_ECHO_MIN_CHARS = 4


def _echoes_another_answer(text: str, captured: dict[str, Any], key: str) -> bool:
    """Does this value carry an answer we already hold for a DIFFERENT field?

    Live 2026-09-18, direct hire, reproduced 3 runs of 3. The client was asked
    "Is she currently in Singapore, working under a Work Permit with another
    employer?" and answered "No she is on Myanmar right Now". The extractor
    returned `helper_transfer_case: 'no'` - correct - and, out of the same
    seven words, `helper_availability: 'Myanmar right now'`. A filled field is
    never put to anyone, so "When would she be available to start?" was never
    asked, and ticket CB-2026-0009 reached a consultant reading "helper
    availability: Myanmar right now" - a country where a start date belongs.

    Matching on the words rather than on a substring, so `full_name` "john"
    cannot fire inside "johnson" and a nationality cannot fire inside a longer
    word that contains it.
    """
    lowered = " %s " % re.sub(r"[^a-z0-9 ]+", " ", text.lower()).strip()
    for other_key, other_value in (captured or {}).items():
        if other_key == key:
            continue
        other = re.sub(r"[^a-z0-9 ]+", " ", str(other_value or "").lower()).strip()
        if len(other) < _ECHO_MIN_CHARS or other == UNANSWERED:
            continue
        if " %s " % other in lowered:
            return True
    return False


# Fields that must name the work, not the enquiry.
_CARE_TYPE_FIELDS = {"requirement", "care_type"}

# A message that ASKS FOR care, as opposed to one that merely mentions it.
#
# The difference decides whether an already-answered care type may be
# rewritten. "In my family there are 8 peoples ... and 1 is elderly care" is
# an answer to "who lives in your household" and asks for nothing; "I also
# need someone to look after my mother" is a client changing what they want.
#
# Deliberately narrow and first-person: it is the difference between naming a
# person and asking for a service. A message matching nothing here leaves the
# stated requirement exactly as the client gave it.
_ASKS_FOR_CARE = re.compile(
    r"\b(?:i|we)\s+(?:also\s+|will\s+|would\s+)?(?:want|need|require|"
    r"am\s+looking|are\s+looking|prefer)\b"
    r"|\bshe\s+(?:should|will|would|must|has\s+to|needs?\s+to|can)\b"
    r"|\b(?:also|as\s+well|in\s+addition|on\s+top\s+of\s+that)\b"
    r"|\blooking\s+for\b",
    re.IGNORECASE,
)

# The same trap as _CARE_TYPE_FIELDS, one field along: a value that restates
# the REQUEST rather than describing the helper they want.
#
# Live 2026-09-10, ticket CB-2026-0006. The client wrote "I have not decided
# yet but I don't want her anymore you do whatever you want just replace her",
# the extractor filed `replacement_preferences = 'replace her'`, the field
# looked answered, and so it was NEVER PUT TO THEM - the collection went
# straight from the timeline to the handover. The agent opened a ticket
# reading "Wants in the replacement: replace her", which says nothing about
# who to look for, on the one field that exists to say exactly that.
#
# Its own filler rather than _CARE_TYPE_FILLER, so `requirement` is untouched:
# adding words there makes THAT test stricter and could start dropping real
# care types. The words to strip here are the ones belonging to the request -
# replace/change/new - plus the pronouns standing in for the helper.
# `reason` joined on 2026-09-18, from the agency's two replacement transcripts.
# Both opened "i want to replace my helper", and in both the extractor filed
# `reason = "replace current helper"` off that one sentence - so the field
# looked answered, the question "what is the reason for the replacement?" was
# never asked in either conversation, and a consultant opened a ticket whose
# stated reason for the replacement is that they want a replacement.
#
# Exactly the shape this set was made for, one field along: the value restates
# the REQUEST. The same subtractive filler already covers it - replace, change,
# helper and the pronouns all strip out and nothing is left - while a real
# answer ("she is not doing the work properly", "i dont want her anymore")
# survives untouched.
_PREFERENCE_FIELDS = {"replacement_preferences", "reason"}

# Phase 3 Step 5 Batch E item 1 (2026-10-14). The employer's home leave
# stopped asking "is this her regular home leave, or a family matter?". Phone
# test, every run: the opening "my helper wants to go back to her home country
# for leave" was extracted as leave_reason "return to her home country" - the
# request restated - so the field looked answered and was never put (1 run in
# 2 replayed). With the reason unknown the caring line and the urgent-fee
# condition cannot fire. An UNASKED leave_reason is kept only when the client's
# own message names a reason; once asked, their answer is their answer. Fails
# towards asking: a volunteered reason that slips past costs one question.
# False = the extraction as returned.
LEAVE_REASON_ASKED = True

# Phase 3 Step 5 Batch E item 4 (2026-10-14). Phone test, direct hire: asked
# "Would you prefer updates by email, here on WhatsApp, both...?", the client
# asked "how much does a direct hire cost" instead; Claire answered and closed
# CB-2026-0104 with no closing summary. Reproduced 1 of 1: update_channel
# (max_asks=1) was filed "not provided" on that turn, the collection completed,
# and the briefing was skipped because the client had asked a question. Now a
# question asked INSTEAD of answering the pending field does not use up its
# ask (it is answered, then asked again), and a collection that does complete
# on a question turn still gets its closing summary, with the answer first.
# False = the old behaviour on both.
SIDE_QUESTION_KEEPS_PENDING = True

# 2026-10-29 (4443, CB-2026-0133): the intake closed on the bare ticket line
# because the briefing's key field ended "not provided". True = the closing
# summary goes out whenever the collection completes. See closing_due_now.
CLOSING_SUMMARY_ALWAYS = True

# 2026-10-30 (3766): see sibling_switch. False = only the portable keys carry.
SIBLING_SWITCH_KEEPS_ANSWERS = True
_HIRING_SIBLINGS = frozenset({"new_hiring", "transfer", ticket_service.TRANSFER_EMPLOYER})

# 2026-10-30 (3766): "i did not understand what is this for ?" about the pets
# follow-up got "Sorry, I meant to ask about your pets... Will she have her own
# room...?" - a different question. A client asking what we meant gets the
# SAME pending question again, with its subject. False = the next field.
CLARIFY_REASKS_PENDING = True
CLARIFY_NOTE = (
    "\n\nTHE CLIENT DID NOT UNDERSTAND YOUR LAST QUESTION. In one short sentence say "
    "what it is about and why we ask, then ask THAT SAME question again, naming its "
    "subject: \"{question}\". Do not ask any other question in this message."
)

# 2026-10-30 (3766): "yes" to "Will she have her own room, or would she be
# sharing?" - an either/or question - filled helper_room with "yes". A bare
# yes or no to such a question is mapped to the option it plainly means.
# False = the value as extracted.
EITHER_OR_YES_NO = True
_EITHER_OR_MEANING = {"helper_room": ("own room", "sharing")}

# 2026-10-30 (3766): "at least 4 year experience" was followed by "Are you open
# to a first-timer, or would you rather someone with experience...?". Experience
# stated in helper_profile answers hire_source. False = still asked (narrowed).
EXPERIENCE_ANSWERS_HIRE_SOURCE = True

# 2026-10-29 (4443): "one helper covering elderly care, cooking and a large
# household may be difficult to do well; would you prefer to focus her duties
# or consider more than one helper" questioned the client's choice and stopped
# the list. Now: one gentle sentence at most, the intake carries on in the same
# message, and more than one helper is never suggested unless they ask. In the
# all-at-once flow the sentence is fixed (WORKLOAD_LINE) and leads the list.
# False = the 2026-09-17 note (asks them to choose; can offer a second helper).
GENTLE_WORKLOAD_NOTE = True
WORKLOAD_LINE = "Noted - that is a full set of duties, so we'll look for an experienced helper who can manage it well."
GENTLE_WORKLOAD_INSTRUCTION = (
    "\n\nThe household and duties they describe are a full workload for one "
    "helper. You may mention that ONCE, in ONE gentle sentence (for example "
    "that we will look for an experienced helper who can manage it), and then "
    "ask your next question in the same message.\n"
    "- Do NOT question their choice and do NOT ask them to choose between "
    "options about it.\n"
    "- NEVER suggest more than one helper unless they have asked about it.\n"
    "- Quote no figure of any kind. Do not raise it again in this conversation."
)

# 2026-10-29 (4443): the all-at-once reply said "I want someone to handle my
# parents because they are very old", and the missing-details message asked
# the whole household question again. When the client's own lines already name
# who lives at home but give no total, the household line asks only for the
# rest. False = the field's full question.
PARTIAL_ANSWER_FOLLOW_UP = True
_HOUSEHOLD_MEMBER = re.compile(
    r"\b(my\s+)?(parents|mother|father|mum|mom|dad|grandparents?|grandmother|grandfather"
    r"|children|kids|son|sons|daughters?|wife|husband|sister|brother|in-laws)\b",
    re.IGNORECASE,
)


# 19 Nov 2026: Thomas's own answer "yes, with childcare and cooking, i don't
# have wife" was asked "Besides your wife and children, who else lives with
# you...". A spouse the client says they do not have ("don't have wife", "no
# husband", "I'm single", "living alone with my kids") is no spouse: it is left
# out of the household line, and a collector reply that names a spouse anyway
# is replaced by the field's own question. Only when such a negation is in the
# client's own lines, so "my wife and I both work" is unchanged.
# False = the line and the reply as before.
HOUSEHOLD_NEGATION_FIX_ENABLED = settings.household_negation_fix_enabled
_SPOUSE_WORDS = ("wife", "husband")
_SPOUSE_IN_REPLY = re.compile(r"\b(?:wife|husband|spouse|partner)\b", re.IGNORECASE)
_DENIES_A_SPOUSE = re.compile(
    r"\b(?:don'?t|do\s+not|doesn'?t|didn'?t|haven'?t|have\s+not|has\s+no|have\s+no|no|not|never|without)"
    r"\s+(?:have\s+|had\s+|got\s+)?(?:a\s+|any\s+|my\s+)?(?:wife|husband|spouse|partner)\b"
    r"|\b(?:i'?m|i\s+am)\s+(?:a\s+)?(?:single|divorced|widowed|separated|unmarried|not\s+married)\b"
    r"|\bsingle\s+(?:mum|mom|mother|dad|father|parent)\b"
    r"|\b(?:liv(?:e|es|ing)|stay(?:s|ing)?)\s+alone\b",
    re.IGNORECASE,
)


def denies_a_spouse(text: str) -> bool:
    """The client's own words say there is no spouse at home."""
    return bool(_DENIES_A_SPOUSE.search(text or ""))


def _client_words(state: dict) -> str:
    since = _history_since(state.get("history_text") or "", state.get("collected_since"))
    lines = [l[len("Client:"):] for l in since.splitlines() if l.startswith("Client:")]
    lines.append(str(state.get("incoming_text") or ""))
    return "\n".join(lines)


def household_follow_up(state: dict, missing: list) -> str | None:
    """'Besides your parents, who else lives with you...' when the client named
    some of the household but the household field is still empty."""
    if not PARTIAL_ANSWER_FOLLOW_UP or not any(f.key == "household" for f in missing):
        return None
    since = _history_since(state.get("history_text") or "", state.get("collected_since"))
    lines = [l[len("Client:"):] for l in since.splitlines() if l.startswith("Client:")]
    lines.append(str(state.get("incoming_text") or ""))
    named: list[str] = []
    for m in _HOUSEHOLD_MEMBER.finditer("\n".join(lines)):
        word = m.group(2).lower()
        if word not in named:
            named.append(word)
    if "parents" in named:
        named = [w for w in named if w not in ("mother", "father", "mum", "mom", "dad")]
    if HOUSEHOLD_NEGATION_FIX_ENABLED and denies_a_spouse("\n".join(lines)):
        named = [w for w in named if w not in _SPOUSE_WORDS]
    if not named:
        return None
    who = named[0] if len(named) == 1 else ", ".join(named[:-1]) + " and " + named[-1]
    return f"Besides your {who}, who else lives with you, and how many people are there in total?"

# Phone test 2026-10-16: the second half of a combined question that got a
# partial answer is asked once more on its own instead of being filed
# unanswered (last_question["partner"]). False: both halves count as asked.
REASK_PAIR_PARTNER = True
_NAMES_A_LEAVE_REASON = re.compile(
    r"\b(?:regular|annual|yearly|routine|usual|normal|holiday|vacation|break|contract"
    r"|festival|eid|raya|lebaran|christmas|new\s+year|thingyan|wedding|marr\w*|visit\w*"
    r"|family|parents?|mother|father|mum|mom|dad|grand\w+|child\w*|kids?|son|daughter"
    r"|husband|brother|sister|relatives?|sick|ill|unwell|hospital\w*|passed\s+away|died"
    r"|death|dying|funeral|emergenc\w*|urgent\w*|accident|surgery|operation|birth"
    r"|baby|pregnan\w*|medical|personal|graduation|religious|pilgrimage|rest)\b",
    re.IGNORECASE,
)


_NAMES_A_HEALTH_REASON = re.compile(
    r"\bnot\s+(?:feeling\s+)?(?:well|good|fine|ok(?:ay)?)\b|\bhealth\b|\bdoctor\b"
    r"|\btreatment\b|\bcheck\s*-?\s*up\b",
    re.IGNORECASE,
)


def names_a_leave_reason(text: str) -> bool:
    """Does the client's own message say WHY she is going home?"""
    return bool(_NAMES_A_LEAVE_REASON.search(text or "")) or bool(
        OPENING_ANSWERS_KEPT and _NAMES_A_HEALTH_REASON.search(text or ""))


# Phase 3 Step 5 Batch E item 3 (2026-10-14). Phone test: "My helper needs to
# go home urgently, her father is in hospital" was asked name, helper and
# country, then closed - the travel dates were never asked. Reproduced 2 of 2:
# "urgently" was extracted as leave_dates "as soon as possible - within 2
# weeks", the second half invented. Urgent or not, the agent needs the dates
# for the embassy paperwork. An UNASKED leave_dates is kept only when the
# client's own message states a date or a time; once asked, their answer
# stands. The closing briefing also says once that we will flag it as urgent,
# without promising it will be any faster (URGENT_LEAVE_NOTE).
# False = the extraction as returned, and no urgency line.
LEAVE_DATES_ASKED = True
_STATES_A_DATE = re.compile(
    r"\d|\b(?:jan(?:uary)?|feb(?:ruary)?|march|april|june|july|aug(?:ust)?"
    r"|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?|in\s+may|may\s+\d"
    r"|mon(?:day)?|tue(?:s(?:day)?)?|wed(?:nesday)?|thu(?:rs(?:day)?)?|fri(?:day)?"
    r"|sat(?:urday)?|sun(?:day)?|weekend|today|tonight|tomorrow|next\s+(?:week|month|year)"
    r"|this\s+(?:week|month|year)|end\s+of|(?:a|one|two|three|four|five|six|few)\s+"
    r"(?:days?|weeks?|months?)|christmas|new\s+year|raya|lebaran|eid|thingyan)\b",
    re.IGNORECASE,
)


def states_a_date(text: str) -> bool:
    """Does the client's own message say WHEN she is travelling?"""
    return bool(_STATES_A_DATE.search(text or ""))


URGENT_LEAVE_NOTE = (
    "\n\nTHIS LEAVE IS URGENT (the client gave a family matter or an emergency as "
    "the reason). Add ONE short sentence saying we will flag it as urgent with our "
    "team, on its own just before the handover line - never as a numbered step. Do "
    "NOT promise it will be done faster than the timing stated above, do not "
    "invent a quicker route or a date, and say it once only."
)


def urgent_leave(collected: dict) -> bool:
    """A home leave whose filed reason is a family matter or an emergency."""
    return bool(guards._FAMILY_MATTER.search(str(collected.get("leave_reason") or "")))


# Home leave tests, 2 Nov (IST), each False for the earlier behaviour:
# HELPER_QUESTIONS_SECOND_PERSON - a helper asking for her own home leave or
#   passport renewal (Meera, 2:54 PM) got "Which country is she from? When is she
#   planning to travel...?" in the all-at-once list: the written questions are
#   the employer's. Every question she is asked is now put to her ("you").
# TICKET_AFTER_CONFIRM - step 1 said "Please book Sneaky's air ticket now";
#   the client books only once our agent confirms. Any numbered step about the
#   ticket becomes the fixed sentence, and no step says "now".
# OPENING_ANSWERS_KEPT - "my helper want to go home she is not well" was asked
#   the reason again: "not well" was not a reason to the check, and the check
#   read only the current message. It reads the client's lines for this request.
# LEAVE_TIMELINE_CONFLICT - "this week" against an Indonesian home leave of
#   about 2 weeks got no comment. The timing line now says it plainly.
HELPER_QUESTIONS_SECOND_PERSON = True
TICKET_AFTER_CONFIRM = True
OPENING_ANSWERS_KEPT = True
LEAVE_TIMELINE_CONFLICT = True
# 2 Nov phone test (Pogo, PH, all answers in one message): the closing summary
# had no cost and no handover line. BRIEFING_FEE_THIS_TURN - the fee check read
# the nationality before this turn's answers. URGENT_SENTENCE_ONLY - the
# urgency clean-up dropped the whole closing line ("We will flag your request
# as urgent... I have passed everything to our team..."), so the reference
# landed in step 1; only the urgent sentence goes now.
BRIEFING_FEE_THIS_TURN = True
URGENT_SENTENCE_ONLY = True

_SECOND_PERSON = (
    (re.compile(r"\bis she\b"), "are you"), (re.compile(r"\bshe is\b"), "you are"),
    (re.compile(r"\bdoes she\b"), "do you"), (re.compile(r"\bhas she\b"), "have you"),
    (re.compile(r"\bshe has\b"), "you have"), (re.compile(r"\bshe\b"), "you"),
    (re.compile(r"\bherself\b"), "yourself"), (re.compile(r"\bher\b"), "your"),
    (re.compile(r"\byour helper's\s+"), "your "),
)


def to_second_person(text: str) -> str:
    """'Which country is she from?' -> 'Which country are you from?'"""
    for pattern, repl in _SECOND_PERSON:
        text = pattern.sub(repl, text)
    return text


def for_herself(field: ticket_service.Field) -> ticket_service.Field:
    """The field as asked of the helper herself."""
    return dataclasses.replace(field, question=to_second_person(field.question),
                               label=to_second_person(field.label))


TICKET_STEP_EMPLOYER = ("Once our agent confirms, you can book her air ticket and send us a copy "
                        "of the itinerary, so we can prepare her embassy paperwork with the "
                        "travel dates.")
TICKET_STEP_HERSELF = ("Once our agent confirms, you or your employer can book your air ticket "
                       "and send us a copy of the itinerary, so we can prepare your embassy "
                       "paperwork with the travel dates.")
_TICKET_STEP = re.compile(r"\b(?:air\s*)?tickets?\b|\bitinerar(?:y|ies)\b|\bflights?\b", re.I)
_ITEM = re.compile(r"^(\s*\d+\.\s+)")
_PROCESS_HEAD = re.compile(r"\b(?:process|steps?|next)\b.*:\s*$", re.I)


def ticket_step_after_confirm(reply: str, herself: bool) -> str:
    """Every numbered ticket step becomes the one fixed sentence (once)."""
    if not TICKET_AFTER_CONFIRM or not reply:
        return reply
    fixed = TICKET_STEP_HERSELF if herself else TICKET_STEP_EMPLOYER
    lines, out, placed, group_head = reply.split("\n"), [], False, ""
    for line in lines:
        item = _ITEM.match(line)
        if not item:
            group_head = line if line.strip().endswith(":") else group_head
            out.append(line)
            continue
        in_documents = bool(re.search(r"\bdocument|\bneed\b|\bprovide\b", group_head, re.I))
        if _TICKET_STEP.search(line) and not in_documents:
            if not placed:
                out.append(item.group(1) + fixed)
                placed = True
            continue
        out.append(line)
    if not placed:
        for i, line in enumerate(out):
            if _PROCESS_HEAD.search(line) and not _ITEM.match(line):
                out.insert(i + 1, "1. " + fixed)
                placed = True
                break
    return "\n".join(out)


_HOME_LEAVE_USUAL = {"ID": (14, "about 2 weeks"), "PH": (28, "about 4 weeks")}
_TRAVEL_START = re.compile(r"\b(?:back|return\w*|until|till|coming)\b|,|\bto\b(?=\s+\d)", re.I)


def _travel_in_days(value: str) -> int | None:
    """Roughly how soon she travels, from the start of the dates given."""
    start = _TRAVEL_START.split(str(value or ""), maxsplit=1)[0].strip()
    if not start:
        return None
    if _ASAP.search(start) or re.search(r"\b(?:now|today|tonight)\b", start, re.I):
        return 0
    return _expiry_in_days(start)


def leave_timeline_line(collected: dict) -> str:
    """The two fixed sentences when she travels sooner than the usual time."""
    if not LEAVE_TIMELINE_CONFLICT:
        return ""
    code = lead_service.nationality_code(str(collected.get("nationality") or ""))
    usual = _HOME_LEAVE_USUAL.get(code or "")
    days = _travel_in_days(collected.get("leave_dates"))
    if not usual or days is None or days >= usual[0]:
        return ""
    return (f"It usually takes {usual[1]}. We'll treat it as urgent, but we can't promise "
            "it will be ready by then.")


def briefing_fee_known(state: ConversationState, collected: dict, service_type: str | None) -> bool:
    """Whether we hold this service's fee for her nationality, this turn's answers included."""
    fee_state = {**state, "collected_info": collected} if BRIEFING_FEE_THIS_TURN else state
    return ticket_service.fee_is_known_for(service_type, _known_nationality(fee_state))


def with_leave_timeline_line(reply: str, line: str) -> str:
    """The timing line replaced by the two fixed sentences; other urgency lines go."""
    if not line or not reply:
        return reply
    lines, out, placed = reply.split("\n"), [], False
    for i, text in enumerate(lines):
        bare = not _ITEM.match(text) and not text.strip().endswith(":")
        if bare and not placed and i > 0 and re.search(r"\bweeks?\b|working days", text, re.I):
            out.append(line)
            placed = True
            continue
        if bare and placed and re.search(r"\burgent", text, re.I) and len(text) < 220:
            if URGENT_SENTENCE_ONLY:
                kept = [s for s in re.split(r"(?<=[.!?])\s+", text.strip())
                        if not re.search(r"\burgent", s, re.I)]
                if kept:
                    out.append(" ".join(kept))
            continue
        out.append(text)
    if not placed:
        head = 1 if len(out) > 1 else 0
        out[head:head] = ["", line] if out and out[0].strip() else [line]
    return "\n".join(out)

_PREFERENCE_FILLER = re.compile(
    # `current` and `existing` joined 2026-09-18: "replace current helper" was
    # the value the extractor filed for `reason` off the opening message, and
    # it survived this list on that one word. `\bcurrent\b` does not match
    # "currently", so "someone currently in Singapore" is untouched.
    r"\b(replace|replaces|replaced|replacing|replacement|change|changing|changed|"
    r"current|existing|"
    r"swap|switch|new|another|next|other|else|different|"
    r"her|him|his|she|he|them|they|it|this|that|one|someone|somebody|anyone|"
    r"i|we|my|our|me|us|you|your|a|an|the|to|for|of|in|is|am|are|and|but|just|do|"
    r"want(?:ed|ing|s)?|need(?:ed|ing|s)?|look(?:ing)?|get(?:ting)?|find(?:ing)?|"
    r"like|please|kindly|asap|soon|now|"
    r"helper|helpers|maid|maids|domestic|worker|mdw|fdw)\b",
    re.IGNORECASE,
)


def _states_a_preference(text: str) -> bool:
    """Whether the value says anything about the helper they actually want.

    Subtractive for the same reason as _states_a_care_type: the agency's
    vocabulary keeps growing, and a whitelist would drop the first unfamiliar
    thing anyone asks for.
    """
    remainder = _PREFERENCE_FILLER.sub(" ", text or "")
    return bool(re.sub(r"[^a-z0-9]+", "", remainder.lower()))


# ADDITIVE, and the opposite shape to the test above, for exactly the reason
# `_mentions_care` is the opposite shape to `_states_a_care_type` (2026-09-16):
# the two answer different questions and one shape cannot serve both.
# Subtractive is right for the VALUE - "does this describe a helper rather than
# restate the request" - and a whitelist there would drop the first unfamiliar
# thing anyone asks for. For the MESSAGE the question is "did they describe a
# helper AT ALL", and a subtractive test says yes to almost any sentence.
#
# Live 2026-09-18, the agency's replacement test, 2 runs in 3: asked "when
# would you ideally like the new helper to start?" the client answered "as soon
# as possible after she leaves", and the extractor filed that as
# `replacement_preferences`. It survives the subtractive test easily - "soon",
# "leaves", "possible" - so the field looked answered, was never asked, and the
# collection completed one question early. The closing briefing then went out
# built on the ordinary turn's records rather than the briefing set, so it said
# "I'll check the timeline and cost with the team" while the 4-to-6-week
# timeline was sitting in the knowledge base, and listed "Confirmation of
# Loolia's departure" as a required document.
#
# FAILS TOWARDS ASKING, like `_mentions_care`: a volunteered preference this
# misses costs one question we were going to ask anyway, while a timing answer
# accepted as a preference costs the client the question AND corrupts the
# closing message. Only applied when the field was never put to them - once
# asked, their answer is their answer.
_DESCRIBES_A_HELPER = re.compile(
    r"\b(?:filipin\w*|philippin\w*|indonesian?|myanmar|burmese|sri\s*lankan|indian)\b"
    # "years" only counts beside the word experience. A bare number of years is
    # what this flow's OWN tenure question is answered with - "since last
    # year", "she has been with us for 3 years", "about 2 years" - three
    # questions earlier, and filing that here is the same defect wearing a
    # different hat.
    r"|\bexperience[ds]?\b|\byears?\s+(?:of\s+)?experience\b"
    r"|\bfresh\b|\bex[- ]?singapore\b"
    r"|\benglish\b|\bmandarin\b|\bmalay\b|\btamil\b|\bcantonese\b|\bhokkien\b"
    r"|\blanguages?\b|\bspeaks?\b|\bspeaking\b"
    r"|\bcook\w*\b|\bchildcare\b|\bchildren\b|\bkids?\b|\bbaby\b|\binfant\b"
    r"|\belderly\b|\beldercare\b|\bnewborn\b|\bcaring\b|\bclean\w*\b"
    r"|\bhousework\b|\bpets?\b|\bdogs?\b|\bcats?\b"
    r"|\bsmok\w*\b|\bdrink\w*\b|\bpolite\b|\bhonest\b|\bpatient\b|\bactive\b"
    r"|\breligion\b|\bmuslim\b|\bchristian\b|\bcatholic\b|\bhindu\b|\bbuddhist\b"
    r"|\bsingle\b|\bmarried\b|\bage[ds]?\b|\byoung\b|\beducat\w*\b"
    r"|\bmust\s+be\b|\bshould\s+be\b|\bat\s+least\b|\bprefer\w*\b"
    r"|\bsomeone\s+who\b|\bable\s+to\b",
    re.IGNORECASE,
)


def _describes_a_helper(text: str) -> bool:
    """Whether the client's own message says anything about the helper wanted."""
    return bool(_DESCRIBES_A_HELPER.search(text or ""))


# Facts about the CLIENT that stay true when the service changes, and so survive
# the switch-reset below.
#
# The reset exists to stop one service's answers being filed as another's — a
# case ID given for a renewal is not a passport renewal's case ID. But it wiped
# everything, including things that do not belong to a service at all. Live
# (2026-09-02 18:31): a client finished a hiring enquiry having said "Filipino",
# then asked about salary; the service switched to salary_enquiry, the reset
# cleared the lot, and the bot asked "which nationality are you looking at?" —
# they had to answer "I have tell you the nationality before".
#
# Only identity and preference keys are listed. Anything tied to a specific
# helper, case or document (helper_name, case_id, permit_expiry,
# passport_expiry, transfer_direction) is deliberately absent: those DO belong
# to one service and carrying them across is the contamination the reset is for.
_PORTABLE_ACROSS_SERVICES = {
    "full_name",
    "email",
    "contact_number",
    "nationality",
    "preferred_nationality",
    "requirement",
    "care_type",
    "household",
    "home_type",
    "home_size",
    "languages",
    "budget",
    "referral_source",
}

# A value the extractor handed back that is itself a QUESTION, not an answer.
# Live (screenshot, 2026-09-02): a client mid-hiring asked "is there a monthly
# salary budget in mind?" back to us, and the extractor recorded it as the
# `budget` answer — so the field looked filled, the salary question was never
# answered, and the client had to ask again. A field answer is never a
# question: "how much", "what is", "is there", a trailing "?" — none of that is
# the client stating their own budget/nationality/timeline. Dropping it lets the
# question fall to the ANSWER_THEN_ASK path (which answers it) and leaves the
# field genuinely open so it is still asked.
_VALUE_IS_QUESTION = re.compile(
    r"\?|^\s*(?:how\s+(?:much|long|many|do|does|about)|what(?:'?s|\s+is|\s+are|\s+do)?|"
    r"which|when|where|why|who|is\s+there|are\s+there|do\s+you|can\s+(?:i|you|we)|"
    r"could\s+you|would\s+(?:it|you)|any\s+idea|tell\s+me)\b",
    re.IGNORECASE,
)

# Words that describe wanting a helper rather than what the helper is for.
# "I want to hire a helper" is entirely made of these; "helper for my elderly
# mother" is not, and neither is "cooking and cleaning".
_CARE_TYPE_FILLER = re.compile(
    r"\b(i|we|my|our|me|us|a|an|the|to|for|of|in|is|am|are|and|"
    # A greeting is filler wherever it appears. "hey i want to hire a
    # helper" subtracted to "hey" and passed, 2026-09-16.
    r"hey|hi|hii+|hello|helo|halo|yo|good\s+(?:morning|afternoon|evening|day)|"
    r"please|thanks|thank\s+you|ok|okay|sir|mam|maam|"
    r"want(?:ed|ing|s)?|need(?:ed|ing|s)?|look(?:ing)?|hire|hiring|get(?:ting)?|"
    r"find(?:ing)?|new|another|one|first|time|please|kindly|"
    r"helper|helpers|maid|maids|domestic|worker|mdw|fdw|house\s*help|"
    r"service|services|enquiry|enquire|interested)\b",
    re.IGNORECASE,
)


# A message that puts a question to us in the middle of a collection flow.
# Answering it before asking the next thing is the difference between a
# consultant and a form: live, "How much is your agency fee?" asked during a
# hiring flow got "Thanks, I'll pull the details together and come back to you"
# — the question was never even acknowledged, let alone answered.
#
# Widened after a live round on 2026-09-02: "In 2 weeks can you provide" was
# answered by moving straight on to the next question. It carries no question
# mark and none of the words listed here, so ANSWER_THEN_ASK never fired —
# while _VALUE_IS_QUESTION, which is far broader, DID match and threw the "in 2
# weeks" half away as well. The client's answer was lost and their question
# ignored in the same turn. The two patterns have to agree about what reads as
# a question, so the openers below now mirror that one.
_ASKS_SOMETHING = re.compile(
    # "what if" / "what about" / "what happens" carry no question mark and none
    # of the other openers, so live on 2026-09-08 "what if her work permit
    # expires at the same time" got only the next question back - the client's
    # question was never acknowledged, let alone answered. _VALUE_IS_QUESTION
    # already reads all three as questions (its `what` suffix is optional), so
    # until now the two patterns disagreed about the same words, which is the
    # exact mismatch the note below this one was written about.
    r"\?|\bwhat\s+(?:if|about|happens)\b|"
    r"\b(how\s+(much|long|many|do|does)|what\s+(documents?|do\s+i|is|are)|"
    r"which\s+documents?|when\s+(can|will|do)|cost|price|fee|fees|charge|"
    r"salary|levy|deposit|require[ds]?|needed|"
    r"can\s+(you|we|i)|could\s+you|do\s+you\s+(have|provide|offer|know)|"
    r"are\s+you\s+able|will\s+you|is\s+it\s+possible|"
    r"any\s+(idea|chance)|possible\s+to)\b"
    # "is there" / "are there" only count when they OPEN the message. As an
    # interrogative they always do ("is there a fee?"); trailing, they are the
    # ordinary Singaporean and Indian English way of stating that something
    # exists. Live, 2026-09-08: "6 bedroom and 6 bathrooms are there" matched
    # here, so the collector believed a question had been asked and closed on
    # "Will she have her own room...? I'll confirm your question with the team
    # and come back to you." - a promise to answer a question the client had
    # never asked, which leaves them waiting for a reply that cannot come.
    # _VALUE_IS_QUESTION anchors all of its own word alternatives at ^ for
    # exactly this reason; these two were the pair that got left unanchored.
    r"|^\s*(?:is|are)\s+there\b"
    # A question about US - what we have just assumed, or why we are asking at
    # all. Not one of these carries a question mark in practice and not one of
    # them matched anything above, so the collector did not know a question had
    # been put and simply asked its next field. Live 2026-09-19, the agency's
    # own new-hiring test: "hey i need helper" -> "how you know for what
    # service i need helper" was answered by restating what we would do and
    # asking for the name again, because ANSWER_THEN_ASK never fired.
    #
    # `_VALUE_IS_QUESTION` already reads four of these five as questions - so
    # the two patterns disagreed about the same sentence, which is the mismatch
    # the note above this one exists to prevent. Measured before the fix:
    # 5 of 8 phrasings read as a question by one and not the other, and one of
    # the five is the HELPER's own line from the 2026-09-19 passport transcript
    # ("why you are asking about my helper name").
    #
    # "who said" is anchored at ^ because it is a relative clause anywhere else
    # ("my friend who said you are good"); the rest carry their own verb, so
    # "this is why you should send profiles" does not match while "why you are
    # asking" does.
    r"|\bhow\s+(?:do\s+|did\s+|does\s+)?(?:you|u)\s+know\b"
    r"|\bwhy\s+(?:are\s+you|you\s+are|you\s+asking|do\s+you|did\s+you|"
    r"would\s+you|is\s+it)\b"
    r"|\bwhat\s+makes\s+you\s+think\b"
    r"|^\s*who\s+(?:said|told)\b",
    re.IGNORECASE,
)


# An answer that confirms something EXISTS without ever saying what it is.
#
# Live, 2026-09-02 19:38. Asked "anything else we should know — like if your
# grandmother has any medical conditions or mobility issues?", the client
# answered "Yes grandmother has medical condition". The field filled, the flow
# moved on to how they heard about us, and four messages later they were
# writing "You didnt asked for which medical condition my grandmother is
# suffering from is that looks normal for you tell me you are ignoring that" —
# then asking twice more. missing_fields() only asks whether the key is set,
# and by that test this was answered.
#
# Anchored at the end on purpose: the vague word has to be the LAST thing said.
# "a heart condition", "some mobility issues" and "diabetes and high blood
# pressure" all name the thing and are left alone; "has medical condition",
# "has a condition" and "there are some issues" do not.
_ASSERTS_WITHOUT_DETAIL = re.compile(
    r"\b(?:has|have|had|is|are|got|some|any|a|an|the|with|of|medical|health)\s+"
    r"(?:medical\s+|health\s+)?"
    r"(?:conditions?|illnesses?|issues?|problems?|ailments?|difficulties|"
    r"disabilit(?:y|ies)|requirements?|preferences?|needs?|allerg(?:y|ies))"
    r"\s*[.!,]*\s*$",
    re.IGNORECASE,
)

# A question that a bare yes or no cannot answer: one that does not open with
# an auxiliary verb. "Will she have her own room?" and "Do you have any pets?"
# are settled by "yes"; "Any preference on her age or how much experience she
# should have?" is not - it is grammatically a yes/no question and carries no
# information at all when answered that way.
#
# Live, 2026-09-08: that exact question was answered "Yes", the field closed on
# it, and the ticket reached the agent saying the client had a preference about
# age and experience without saying what it was. `additional_notes` survived the
# same shape only because the model happened to ask again unprompted.
_YES_NO_QUESTION = re.compile(
    r"^\s*(?:do|does|did|is|are|was|were|will|would|can|could|shall|should|"
    r"have|has|had|may|might)\b",
    re.IGNORECASE,
)

def _yes_no_question(question: str) -> bool:
    """Whether a bare yes or no actually answers this question.

    The auxiliary does not have to be the first word. Live, 2026-09-09:
    `special_duties` is written "Beyond the usual cleaning and cooking, WOULD
    she need to do things like high-rise window cleaning...", which is a
    yes/no question wearing a subordinate clause - and a client who answered
    "no" had it read as an unfinished answer and got the whole question again.
    Exactly the anchoring mistake `_ASKS_SOMETHING` made in the other
    direction on 2026-09-08.
    So: the opening of the question, or the opening of any clause after a
    comma. `helper_profile` ("Any preference on her age or how much experience
    she should have?") still has no auxiliary anywhere and still re-asks,
    which is the case the rule was written for.
    """
    text = (question or "").strip()
    if _YES_NO_QUESTION.match(text):
        return True
    return any(_YES_NO_QUESTION.match(part.strip()) for part in text.split(",")[1:])


# Deliberately a BARE yes or no and nothing else. "Yes all" answers the
# extra-duties question completely and must not be re-asked; "Yes" alone
# answers nothing.
_BARE_YES_NO = re.compile(
    r"^\W*(?:yes|yeah|yep|yup|ya|sure|ok|okay|no|nope|nah)\W*$",
    re.IGNORECASE,
)
# ...but a bare NO to a question asking whether there is ANY of something is a
# whole answer: "Anything else I should note down?" -> "No" means nothing else.
# Live, 2026-10-09 (conversation 26): that "No" was read as not answering a
# question that "was not a yes-or-no one", so the bot asked again for the
# detail, or wrote "if there are no other house rules ... we can leave this
# optional detail out" with no question in it. Measured 3 runs of 4 before.
# A bare YES to the same question still says nothing and is still followed up.
_BARE_NO = re.compile(r"^\W*(?:no|nope|nah|none|nothing)\W*$", re.IGNORECASE)
_ASKS_FOR_ANY = re.compile(r"^\W*(?:any(?:thing|one)?|(?:is|are)\s+there)\b", re.IGNORECASE)
# "Which of these ... or none?" (the extra-duties wording, 2026-10-15): a bare
# no IS "none", so it closes the question like a no to an "any...?" one.
_OFFERS_NONE = re.compile(r"\bor\s+none\b", re.IGNORECASE)


# Phase 3 Step 5 Batch C item 6 (2026-10-14): a collection-turn reply asks the
# question it was meant to ask. Seen: transfer_employer's "I'll ask a few
# details" that asked nothing, and the e2e direct hire whose opening asked
# "Is she already in Singapore?" instead of the client's name. A reply with
# no question gets the agency's written question; a reply whose questions are
# all about something else has its last one replaced by it. "About" is a
# shared content word with the field's own question, label, key or options,
# so a reworded question passes. False = the reply as the model wrote it.
REPLY_ASKS_ITS_QUESTION = True
_QUESTION_STOPWORDS = frozenset(
    "what when where which while would could should your yours know there this that "
    "have does will with from about like such other more many much please their they "
    "them then than also just into able tell share kindly thanks thank anything else "
    "someone something before after need needs want wants help shall okay noted sure "
    "great right".split()
)


def _content_stems(text: str) -> set[str]:
    words = re.findall(r"[a-z]+", (text or "").lower().replace("'s", ""))
    return {w[:5] for w in words if len(w) >= 4 and w not in _QUESTION_STOPWORDS}


def with_the_question_asked(reply: str, field: ticket_service.Field) -> str:
    """The reply, with the field's own question if it did not ask it."""
    body = (reply or "").strip()
    question = (field.question or "").strip()
    if not body or not question or body == question:
        return reply
    wanted = _content_stems(" ".join(
        [question, field.label or "", field.key.replace("_", " "), *(field.options or ())]
    ))
    sentences = re.findall(r"[^.!?\n]*\?", body)
    if any(_content_stems(s) & wanted for s in sentences):
        return reply
    if not sentences:
        joiner = "\n\n" if "\n" in body else " "
        logger.info("Collector reply asked nothing - the %s question added", field.key)
        return f"{body}{joiner}{question}"
    last = sentences[-1]
    cut = body.rfind(last)
    logger.info("Collector reply asked about something else (%r) - the %s question put "
                "in its place", last.strip()[:80], field.key)
    return (body[:cut].rstrip() + (" " if body[:cut].strip() else "") + question
            + body[cut + len(last):]).strip()


# Phase 3 Step 5 Batch C item 10 (2026-10-14, section 9.37). "Someone who has
# worked in Singapore before" is an EXPERIENCE preference: she is hired from
# overseas. Filed as "Singapore experience", the new-hire closing briefing read
# it as a transfer and quoted "1 to 2 weeks for a transfer helper" and deferred
# the $1,428 fee (0 of 6 right on that prompt). Now the value is filed as what
# it means, and the briefing is told she is not a transfer unless the client
# chose the transfer option or said she is in Singapore now.
# False = the value as extracted and the briefing note as before.
HIRE_SOURCE_NOT_TRANSFER = True
_TRANSFER_HELPER = re.compile(
    r"(?<!not a )(?<!not )\btransfer\b"
    r"|\b(?:currently|now|already|still)\s+(?:working\s+|based\s+)?in\s+(?:singapore|sg)\b"
    r"|\bin\s+(?:singapore|sg)\s+(?:now|currently|already|right\s+now)\b",
    re.IGNORECASE,
)
_EX_SINGAPORE = re.compile(
    r"\b(?:worked|work\s+experience|experience\w*|ex)[\s-]+(?:\w+\s+){0,3}?(?:singapore|sg)\b"
    r"|\b(?:singapore|sg)[\s-]+(?:experience\w*|exp)\b|\bex-?(?:singapore|sg)\b",
    re.IGNORECASE,
)
EX_SINGAPORE_VALUE = "worked in Singapore before (to be hired from overseas)"
NOT_A_TRANSFER_NOTE = (
    "\n\nShe is NOT a transfer helper: the client did not choose a transfer helper or say "
    "she is in Singapore now, so she will be hired from overseas (\"worked in Singapore "
    "before\" is experience, not a transfer). Give the overseas timeline (from signing) and "
    "the new-hire agency fee. Never give the transfer timeline or a transfer fee as hers."
)


def wants_a_transfer_helper(collected: dict) -> bool:
    """Whether the client chose a transfer helper, or said she is in Singapore now."""
    return bool(_TRANSFER_HELPER.search(str(collected.get("hire_source") or "")))


# Phase 3 Step 5 Batch C item 8 (2026-10-14): a client who wants her to start
# sooner than the new-hire timeline is told so in the closing briefing, in one
# sentence, with the note that a transfer helper already in Singapore is
# usually faster - figures from the records only. Sooner = under 4 weeks (the
# overseas span starts at 4), or "as soon as possible". Not when she is a
# transfer already. False = the briefing as before.
TIMELINE_MISMATCH = True
_TIMELINE_MISMATCH_DAYS = 28
_ASAP = re.compile(
    r"\b(?:asap|urgent\w*|immediate\w*|right\s+away|as\s+soon\s+as\s+possible|straight\s+away)\b",
    re.IGNORECASE,
)

# Phase 3 Step 6 part 1 (2026-10-14): added to the collector's instruction
# when a second field is asked with the first (ticket.paired_field). Nothing
# sets Field.ask_with yet, so this is never added until the pairs are approved.
PAIRED_QUESTION_NOTE = (
    "\n\nAsk this together with one closely related detail, in ONE natural "
    "sentence - not two questions one after the other: {label}. For that one: "
    "{guidance} The message has exactly ONE question mark, at the end of that one "
    "sentence (for example \"Would she need to cook, and are there any extra duties "
    "like window cleaning or car washing?\")."
)

# Section 9.44 (2026-10-15): a collector message carries ONE question mark.
# The approved cooking + extra-duties pair went out as "...what type? Also,
# would she need to...?" and the household question as "...apart from your
# two children? Who are the other household members?". Two questions at the
# end are merged into one sentence ("A, and b?"); anything else (three
# questions, a question in the middle) keeps the text before the first
# question and asks only the first field's written question. Not on an
# overview or a numbered list, which may carry their own.
# False = the reply as the model wrote it.
ONE_QUESTION_MARK = True
_LEADING_CONNECTOR = re.compile(
    r"^(?:also|and|plus|additionally|as\s+well)\b[\s,]*", re.IGNORECASE
)


def _merged_questions(first: str, second: str) -> str:
    """Two questions as one sentence, or '' if they do not join cleanly."""
    a = first.strip().rstrip("?").rstrip(" ,;")
    b = _LEADING_CONNECTOR.sub("", second.strip()).strip()
    if not a or not b or b.count("?") != 1:
        return ""
    # Lower-case the opening word only when it is a question word, so a name
    # ("Devi ...") or "I" keeps its capital.
    head = b.split(" ", 1)[0]
    if head.lower() in _QUESTION_OPENERS:
        b = b[0].lower() + b[1:]
    return f"{a}, and {b}"


_QUESTION_OPENERS = frozenset(
    "what when where which who whom whose why how would could should will can do does "
    "did is are was were has have any anything may".split()
)


def one_question_mark(reply: str, fallback: str) -> str:
    """The reply with at most one question mark (section 9.44)."""
    body = (reply or "").strip()
    if not ONE_QUESTION_MARK or body.count("?") <= 1:
        return reply
    if re.search(r"(?m)^\s*\d+[.)]\s", body):
        return reply
    questions = list(re.finditer(r"[^.!?\n]*\?", body))
    if len(questions) == 2 and not body[questions[0].end():questions[1].start()].strip():
        merged = _merged_questions(questions[0].group(), questions[1].group())
        if merged and merged.count("?") == 1:
            start = questions[0].start()
            lead = body[:start]
            tail = body[questions[1].end():]
            out = (lead + (" " if lead and not lead.endswith((" ", "\n")) else "")
                   + merged.strip() + tail).strip()
            logger.info("Collector reply had two questions - merged into one sentence")
            return out
    lead = body[:questions[0].start()].strip() if questions else ""
    logger.info("Collector reply had %d question marks - only the first field asked",
                body.count("?"))
    return (f"{lead} {fallback}".strip() if lead else fallback.strip())


# Phase 3 Step 6c (2026-10-14): the client chooses how the questions come.
# Offered once per conversation, in the same reply that thanks them for their
# name (the first collector turn after Claire has introduced herself and the
# name is known), never before the introduction, never on a bare greeting
# (the collector does not run there), and never on a complaint, a safety
# report or a missing-helper report. "All at once" sends every remaining
# question as one numbered message (pairs on one line, options named) and
# then only what is still missing or unclear; "one by one", no answer or an
# unclear one is the normal flow. The choice is state.question_style and
# lasts the whole conversation. Fixed English wording, so it is not offered
# in a conversation that is not in English.
# QUESTION_STYLE_OFFER = False: never offered, the normal flow everywhere.
# QUESTION_STYLE_OFFER_SHORT = False: not offered on the short services.
QUESTION_STYLE_OFFER = True
QUESTION_STYLE_OFFER_SHORT = True
_STYLE_SERVICES = frozenset({
    "new_hiring", "direct_hiring", "replacement", ticket_service.TRANSFER_EMPLOYER,
    "home_leave", "insurance", ticket_service.CANDIDATE_HIRING, "transfer",
})
_STYLE_SHORT_SERVICES = frozenset({"renewal", "passport_renewal"})
QUESTION_STYLE_OFFER_TEXT = (
    "I can ask you one question at a time, or send all the questions at once so you "
    "can answer in one reply. Which would you prefer?"
)

# Thomas's review, 15 Nov 2026 (change 1). The reply that thanks them for their
# name no longer asks how they want the questions: Claire says who she is, that
# she will go one at a time, and that they can ask for them all at once - then
# the next question, in the same message. One at a time is the default; asking
# for the list at any point still switches (switches_to_all). Same turn and same
# conditions the offer had, so no other step moves. A name from our records
# (not typed on this turn) opens "Hi <name>, I'm Claire..." instead of "Thanks".
# False = the old offer, exactly.
INTRO_V2_ENABLED = settings.intro_v2_enabled
INTRO_V2_LINE = (
    "{opener} I'll ask a few quick questions so we can {purpose}. I'll go one at a time, "
    "but just tell me if you'd prefer to answer them all in one go."
)
# new_hiring is Thomas's approved wording. EVERY OTHER PURPOSE IS PENDING THOMAS
# APPROVAL: only the purpose clause differs from his line.
INTRO_V2_PURPOSE = {
    "new_hiring": "match you with the right helper",
    ticket_service.CANDIDATE_HIRING: "match you with the right employer",  # PENDING THOMAS APPROVAL
    "transfer": "match you with the right employer",  # PENDING THOMAS APPROVAL
    "direct_hiring": "process your direct hire",  # PENDING THOMAS APPROVAL
    "replacement": "find the right replacement helper",  # PENDING THOMAS APPROVAL
    ticket_service.TRANSFER_EMPLOYER: "arrange the transfer",  # PENDING THOMAS APPROVAL
    "home_leave": "arrange the home leave",  # PENDING THOMAS APPROVAL
    "insurance": "arrange the insurance",  # PENDING THOMAS APPROVAL
    "renewal": "renew the Work Permit",  # PENDING THOMAS APPROVAL
    "passport_renewal": "renew the passport",  # PENDING THOMAS APPROVAL
}


def intro_v2_line(service_type: str, first_name: str, from_records: bool) -> str:
    """Change 1's line: who Claire is, one at a time, all at once on request."""
    opener = (f"Hi {first_name}, I'm Claire, Ming Hwee's AI assistant." if from_records
              else f"Thanks {first_name}. I'm Claire, Ming Hwee's AI assistant.")
    purpose = INTRO_V2_PURPOSE.get(service_type) or INTRO_V2_PURPOSE["new_hiring"]
    return INTRO_V2_LINE.format(opener=opener, purpose=purpose)


# Dec 2026 FIX 7 (INTAKE_MSG_V2_ENABLED): Thomas's intake message, approved.
# New hire: the greeting introduces Claire, then the name, then "Thanks <Name>.
# What would you mainly need help with...", then - after that answer - the
# message below, whose last sentence follows what they need. It replaces the
# intro line and the empathy line for new hire; a one-sentence empathy line is
# kept only when they shared something personal, and never assumes. Other
# services: the same structure with their purpose (PENDING THOMAS APPROVAL).
INTAKE_HELP_QUESTION = (
    "What would you mainly need help with — childcare, eldercare, general housework "
    "and cooking, or a combination?"
)
# 28 Dec 2026 (INTAKE_NO_WRONG_ANSWERS_REMOVED, Ming Hwee's wording, APPROVED):
# "and there are no wrong answers" is gone from the style line of every intake
# message. False = the 19 Nov line, as before.
INTAKE_NO_WRONG_ANSWERS_REMOVED = settings.intake_no_wrong_answers_removed
_STYLE_LINE_OLD = (
    "I'll ask one question at a time, and there are no wrong answers. If you'd rather answer "
    "everything in one go, just let me know and I'll send you the full list of questions."
)
_STYLE_LINE_NEW = (
    "I'll ask one question at a time. If you'd rather answer everything in one go, just let me "
    "know and I'll send you the full list of questions."
)
INTAKE_STYLE_LINE = _STYLE_LINE_NEW if INTAKE_NO_WRONG_ANSWERS_REMOVED else _STYLE_LINE_OLD
INTAKE_MESSAGE = (
    "Thanks for sharing, {name}.{empathy} To match you accurately, I'd like to understand your "
    "household and requirements a little better. This helps us recommend helpers who suit your "
    "family from the start, so you save time later.\n\n"
    + INTAKE_STYLE_LINE + "\n\n"
    "Since you need help with {need}, could you start by telling me {question}?"
)
# PENDING THOMAS APPROVAL: the same structure for the other services.
INTAKE_OTHER_MESSAGE = (
    "Thanks, {name}. To {purpose}, I'd like to ask you a few quick questions.\n\n"
    + INTAKE_STYLE_LINE + "\n\n"
    "{question}"
)
# The first question, said as the end of "could you start by telling me ...?"
_INTAKE_FIRST_QUESTION = {
    "children_detail": "how many children you have and how old they are",
    "elderly_detail": "who needs care, and their age, how mobile they are and any medical conditions",
    "household": "how many people live in your household, and whether they are adults, elderly "
                 "parents and/or children",
}
_PERSONAL_DETAIL = re.compile(
    r"\b(?:my|our)\s+(?:mother|mom|mum|father|dad|parents?|grand\w+|wife|husband|son|daughter|"
    r"kids?|children|baby|twins?|in-?laws?)\b|\b(?:stroke|dementia|alzheimer\w*|bedridden|"
    r"wheelchair|surgery|cancer|sick|ill|illness|passed\s+away|newborn|pregnan\w*|disab\w+|"
    r"hospital\w*|operation|single\s+(?:mum|mom|parent|father|dad))\b",
    re.IGNORECASE,
)


def intake_need(requirement: Any, message: str) -> str:
    """What they need help with, in plain words: 'childcare and housework'."""
    text = f"{requirement or ''} {message or ''}".lower()
    parts = []
    if re.search(r"child|kid|baby|infant|toddler", text):
        parts.append("childcare")
    if re.search(r"elder|parent|grand|old\s+(?:folk|people)|senior", text):
        parts.append("eldercare")
    if re.search(r"house|clean|chore|cook|laundry", text):
        parts.append("housework and cooking" if "cook" in text else "housework")
    if not parts:
        words = " ".join(str(requirement or message or "").split()).strip(" .!")
        return words[:1].lower() + words[1:] if words else "this"
    return parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1]


def intake_first_question(field: ticket_service.Field) -> str:
    said = _INTAKE_FIRST_QUESTION.get(field.key)
    if said:
        return said
    question = (field.question or field.label).strip().rstrip("?").strip()
    question = re.sub(r"^(?:may\s+i\s+know|could\s+you\s+tell\s+me)\s+", "", question, flags=re.I)
    return question[:1].lower() + question[1:]


async def intake_empathy(message: str, first_name: str) -> str:
    """One short sentence reflecting a personal detail they shared, or ''."""
    if not _PERSONAL_DETAIL.search(message or ""):
        return ""
    try:
        line = await complete(
            "You write ONE short, warm sentence (under 20 words) that reflects only what the "
            "client said about their own situation. No question. Never assume anything they "
            "did not say: no divorce, separation, death, illness, spouse or being alone unless "
            "those are their own words. Never write \"I understand\". Reply with the sentence only.",
            f"The client ({first_name}) wrote: {message}",
            temperature=0.3,
            max_tokens=60,
        )
    except Exception:  # noqa: BLE001 - the message stands without it
        logger.exception("Intake empathy line failed - leaving it out")
        return ""
    line = " ".join((line or "").split()).strip().strip('"')
    if (not line or "?" in line or len(line) > 160 or line.count(".") > 1
            or empathy_ack_assumes(line + " So I can", message)):
        return ""
    return line if line.endswith((".", "!")) else line + "."


# Thomas's review, 15 Nov 2026 (change 2). The reply after an employer's answer
# to "What would you mainly need help with" opens "Thanks <name>.", then ONE
# sentence reflecting only what they said, then the next question with a short
# reason clause. Written in the same model call; anything it assumes that they
# did not say (a divorce, a death, an illness, a spouse, being alone) or a
# generic "I understand" sends the fixed fallback instead.
# False = the reply as before.
EMPATHY_ACK_ENABLED = settings.empathy_ack_enabled
_EMPATHY_SERVICES = frozenset({"new_hiring", ticket_service.TRANSFER_EMPLOYER})
EMPATHY_ACK_NOTE = (
    "\n\nTHIS REPLY OPENS WITH A WARM ACKNOWLEDGEMENT of what they just told you they "
    "need. Write it in this order, in one message:\n"
    "1. Exactly \"Thanks {first_name}.\"\n"
    "2. ONE short sentence that reflects only what the client actually said in their "
    "last message, and why good help matters for it. If they said something about their "
    "own situation, reflect that in their terms. If their answer carries no personal "
    "detail, write a plain neutral sentence instead (for example \"That helps us know "
    "what to look for.\").\n"
    "3. The question below, led by a short reason clause that ties it to what they need "
    "(\"So I can match you with someone with the right ... experience, ...\").\n"
    "Never assume anything they did not say: no divorce, separation, death, illness, "
    "spouse or partner, and never that they are alone, unless those are their own words. "
    "Never write \"I understand\". One acknowledgement sentence, no more."
)
EMPATHY_FALLBACK_REASON = "That helps me match you with the right helper."
# What the acknowledgement must not say unless the client said it: the reply's
# pattern, then the client's words that license it.
_EMPATHY_ASSUMES = (
    (re.compile(r"\bdivorc\w*", re.I), re.compile(r"\bdivorc", re.I)),
    (re.compile(r"\bseparat(?:ed|ion)\b", re.I), re.compile(r"\bseparat", re.I)),
    (re.compile(r"\bwidow\w*|\bpassed\s+away\b|\bdied\b|\bdeath\b|\bloss\b|\blate\s+(?:wife|husband)\b",
                re.I),
     re.compile(r"\bwidow|\bpassed\s+away|\bdied|\bdeath|\blate\s+(?:wife|husband)", re.I)),
    (re.compile(r"\bsingle\s+(?:parent|father|mother|dad|mum|mom)\b", re.I),
     re.compile(r"\bsingle\b", re.I)),
    (re.compile(r"\bon\s+your\s+own\b|\bby\s+yourself\b|\balone\b|\bsingle[-\s]handed", re.I),
     re.compile(r"\balone\b|\bon\s+my\s+own\b|\bby\s+myself\b|\bsingle\b"
                r"|\b(?:no|don'?t\s+have|do\s+not\s+have|dont\s+have|without|not\s+have)\s+"
                r"(?:a\s+|my\s+)?(?:wife|husband|spouse|partner)\b", re.I)),
    (re.compile(r"\b(?:wife|husband|spouse|partner)\b", re.I), None),
    (re.compile(r"\bill(?:ness)?\b|\bsick\w*|\bdiagnos\w*|\bdisease\b", re.I),
     re.compile(r"\bill|\bsick|\bdiagnos|\bdisease|\bstroke|\bdementia|\bbedridden", re.I)),
    (re.compile(r"\bI\s+(?:fully\s+)?understand\b", re.I), None),
)


def empathy_ack_assumes(reply: str, message: str) -> bool:
    """The acknowledgement says something the client did not: True means use
    the fallback. Only the text before the question is read, so a question
    about "any medical conditions" is not mistaken for an assumption."""
    body = reply or ""
    cut = body.rfind("So I can")
    if cut < 0:
        marks = [m.start() for m in re.finditer(r"[.!]\s", body)]
        cut = marks[-1] if marks else len(body)
    head = body[:cut]
    for said, licence in _EMPATHY_ASSUMES:
        if not said.search(head):
            continue
        if licence is None:
            # A spouse word is never the acknowledgement's to bring up; "I
            # understand" is never wanted at all.
            return True
        if not licence.search(message or ""):
            return True
    return False


def empathy_fallback(first_name: str, question: str) -> str:
    return f"Thanks, {first_name}. {EMPATHY_FALLBACK_REASON} {(question or '').strip()}"


# Thomas's review, 15 Nov 2026 (change 5). A job seeker finishing her
# registration is asked, in one message just before "Your registration is
# complete... what happens next", to send her documents here. PENDING THOMAS
# APPROVAL. Fixed text (vetted below); translated through the complaint flow's
# translation path when she is not writing English, the English kept if that
# fails. False = the closing message alone, as before.
JOBSEEKER_DOCS_REQUEST_ENABLED = settings.jobseeker_docs_request_enabled
JOBSEEKER_DOCS_REQUEST = (
    "Before I tell you what happens next, it would help a lot if you could send us a few "
    "things here on WhatsApp, now or whenever you are ready:\n"
    "1. Your biodata (your full profile, with a photo if you have one)\n"
    "2. A 1-2 minute video in English: your name, age, nationality, family background, work "
    "experience, and why you want to work in Singapore. Tips: wear a neat, plain top with "
    "sleeves in a soft colour (no bright patterns or shiny jewellery), tie your hair back, and "
    "record in a bright, quiet place facing the light, with the phone at eye level\n"
    "3. 3-5 photos of dishes you have cooked, with the name of each dish, if you have any\n"
    "4. Your passport photo page\n"
    "5. Your highest education certificate (we need at least 8 years of formal education)\n"
    "Helper roles are live-in only, and cleaner roles are open only to certain nationalities "
    "under MOM rules, so our team will confirm your role with you."
)
_LANGUAGE_NAMES = {"id": "Indonesian", "ms": "Malay", "tl": "Tagalog", "zh": "Chinese",
                   "my": "Burmese", "ta": "Tamil", "hi": "Hindi"}
# Sent verbatim, so it is vetted here like the other fixed strings: no figure
# the guard would read (all under 100), no handover promise, no fee.
assert not re.search(r"\$|\bfee\b|\d{3,}", JOBSEEKER_DOCS_REQUEST), "docs request carries a figure"


async def jobseeker_docs_request(state: dict) -> str:
    """The documents message, in her language where she is not writing English."""
    text = JOBSEEKER_DOCS_REQUEST
    lines = [state.get("incoming_text") or ""] + [
        l[len("Client:"):] for l in (state.get("history_text") or "").splitlines()
        if l.startswith("Client:")][-3:]
    code = reply_language(" ".join(lines))
    name = _LANGUAGE_NAMES.get(code)
    if not name:
        return text
    from app.graph.nodes import complaint_triage as _ct  # lazy: no import cycle
    return await _ct._in_her_language(text, name)


# 19 Nov 2026: after the documents request a job seeker sends her files one
# after another (a video, two photos, a PDF, an image), and each one was a turn
# of its own: the handover line twice, "Noted, I've added that for our agent"
# twice, the handover line again, and a ticket note per file after the first.
# Now the first file is answered as before; every further file with no text of
# its own, within 30 minutes of that one, on a conversation whose registration
# ticket is open, gets no reply and no ticket note. After 30 minutes the next
# file is answered again. Under JOBSEEKER_DOCS_REQUEST_ENABLED; media from
# anyone else, or with a caption, is handled exactly as before.
JOBSEEKER_FILE_BURST_MINUTES = 30
_ONLY_ATTACHMENTS = re.compile(r"^(?:\s*\[client sent an? \w+(?::[^\]\n]*)?\]\s*)+$")


def jobseeker_file_burst(state: dict, result: dict) -> dict:
    """The classifier's result, made silent for a job seeker's second and later
    files in a row; the first records when it was answered."""
    if not JOBSEEKER_DOCS_REQUEST_ENABLED or result.get("intent") != "media_received":
        return result
    items = state.get("media_items") or []
    if not items or any((i or {}).get("caption") for i in items):
        return result
    if not _ONLY_ATTACHMENTS.match(state.get("incoming_text") or ""):
        return result
    topics = state.get("blocked_topics") or {}
    if not any(ticket_service.family_for(k) == "candidate" for k in topics):
        return result
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)
    try:
        last = datetime.fromisoformat(str(state.get("jobseeker_media_at") or ""))
    except ValueError:
        last = None
    if last and last.tzinfo and now - last < timedelta(minutes=JOBSEEKER_FILE_BURST_MINUTES):
        logger.info("Conversation %s: another file from a job seeker within %d minutes - "
                    "no reply, no ticket note", state.get("conversation_id"),
                    JOBSEEKER_FILE_BURST_MINUTES)
        return {**result, "suppress_reply": True, "reply": ""}
    return {**result, "jobseeker_media_at": now.isoformat()}


# Change 3's closing line: a special requirement the client gave is named in
# the closing summary. A "no" (or nothing like it) adds nothing.
_NO_SPECIAL = re.compile(
    r"^\s*(?:no|nope|nah|none|nothing|not\s+really|n/?a|no\s+special\b.*|nothing\s+like\s+that\b.*)"
    r"\s*[.!]*\s*$", re.I)


def with_special_requirements_line(reply: str, value: str) -> str:
    """'Special requirements: <value>' in the closing summary, before its last paragraph."""
    value = re.sub(r"\s+", " ", str(value or "")).strip()
    if (not ticket_service.SPECIAL_REQUIREMENTS_Q_ENABLED or not reply or not value
            or value.lower() == UNANSWERED or _NO_SPECIAL.match(value)
            or "special requirements" in reply.lower()):
        return reply
    line = f"Special requirements: {value}"
    parts = reply.rstrip().split("\n\n")
    if len(parts) > 1:
        return "\n\n".join(parts[:-1] + [line, parts[-1]])
    return f"{reply.rstrip()}\n\n{line}"
_STYLE_LIST_FIRST, _STYLE_LIST_AGAIN = guards.QUESTION_LIST_HEADS
_STYLE_LIST_END = (
    "Take your time, and feel free to skip anything that doesn't apply to you."
    if guards.FRIENDLIER_LIST_WORDING else "If something does not apply, just say so."
)
_STYLE_ALL = re.compile(
    r"\bat\s+once\b|\ball\s+(?:together|in\s+one|of\s+them|the\s+questions|questions)\b"
    r"|\bsend\s+(?:me\s+)?(?:them\s+)?all\b|\bin\s+one\s+(?:go|message|reply)\b"
    # Phone test 2026-10-16: "on go" (a typo of "one go") got one by one.
    r"|\b(?:in\s+)?(?:one|on|1)\s+(?:go|shot)\b"
    # Phone test 2026-10-16, 3:10 PM: "all at ones" got one by one. Typos of
    # "once", and asking for all of the questions in other words.
    r"|\bat\s+(?:ones|onece|onse|oncee|onc)\b|\ball\s+at\s+on\w*"
    r"|\b(?:ask|send|give|tell)\s+(?:me\s+)?(?:all|every(?:thing)?)\b"
    # Phone test 2026-10-16, 4:05 PM: "all question" (singular) got one by one.
    r"|\ball\s+(?:the\s+|your\s+)?(?:quest\w*|ques\w*|qs?)\b|\bevery\s+question"
    r"|\b(?:ask|send|give)\s+(?:me\s+)?(?:them\s+)?all\b"
    r"|^\s*(?:all|second|2|the\s+second(?:\s+one)?)\s*[.!]*\s*$"
    # Phone test 2026-10-29 (4443): "in one time, i don't have much time" got
    # one by one. In/at one time, one shot, quickly, no time to spare.
    r"|\b(?:in|at)\s+(?:one|1)\s+time\b|\bone\s*shot\b|\bquick(?:ly)?\b"
    r"|\b(?:don'?t|do\s+not)\s+have\s+(?:much\s+|a\s+lot\s+of\s+|enough\s+)?time\b"
    r"|\bno\s+time\b|\bin\s+a\s+hurry\b",
    re.IGNORECASE,
)

# 2026-10-29: once one by one was chosen the style was never read again, so
# "i mean all question in one time" still got one question. A clear request for
# every question switches to all at once at any point - narrower than the offer
# answer (no bare "all", "all of them", "second" or "quickly", which answer
# ordinary questions). False = the first choice stands for the conversation.
STYLE_SWITCH_ANY_TIME = True
_STYLE_SWITCH = re.compile(
    r"\bat\s+once\b|\b(?:in|at)\s+(?:one|1)\s+(?:time|go|shot|message|reply)\b|\bone\s*shot\b"
    r"|\ball\s+(?:the\s+|your\s+)?quest\w*|\bevery\s+question"
    r"|\b(?:send|ask|give)\s+(?:me\s+)?(?:them\s+)?all\b|\ball\s+(?:together|in\s+one)\b"
    r"|\b(?:don'?t|do\s+not)\s+have\s+(?:much\s+|a\s+lot\s+of\s+|enough\s+)?time\b",
    re.IGNORECASE,
)


def switches_to_all(style: str, message: str) -> bool:
    """A client on one-by-one (or not yet offered) asking for every question now."""
    return (STYLE_SWITCH_ANY_TIME and style in ("", "one")
            and bool(_STYLE_SWITCH.search(message or "")))


def style_offer_services() -> frozenset[str]:
    """The services the question-style choice is offered on (Step 6c)."""
    if not QUESTION_STYLE_OFFER:
        return frozenset()
    return _STYLE_SERVICES | (_STYLE_SHORT_SERVICES if QUESTION_STYLE_OFFER_SHORT else frozenset())


# Item 11 (phone test 2026-10-16, 3:14 PM): "I found a Filipino helper in the
# Philippines" was asked "Is she currently in Singapore...?". Where she is,
# said in the client's own words, answers the direct-hire route question.
HELPER_PLACE_FROM_WORDS = True
_HELPER_OVERSEAS = re.compile(
    r"\b(?:in|at|still\s+in|back\s+in)\s+(?:the\s+)?(philippines|indonesia|myanmar|burma)\b"
    r"(?![^.?!\n]*\bsingapore\b)"
    r"|\b(?:overseas|abroad|in\s+her\s+(?:home\s+)?country|back\s+home|at\s+home\s+in)\b",
    re.IGNORECASE,
)
_SAYS_SINGAPORE = re.compile(r"\bsingapore\b|\bsg\b|\btransfer\b", re.IGNORECASE)


def transfer_case_from_words(state: dict, service_type: str | None,
                             previous: dict, collected: dict) -> str | None:
    """'no - she is in <place>, not in Singapore' when the client's own lines
    for this request put the helper overseas and say nothing of Singapore."""
    if not HELPER_PLACE_FROM_WORDS or service_type != "direct_hiring":
        return None
    if str(collected.get("helper_transfer_case") or previous.get("helper_transfer_case") or "").strip():
        return None
    since = _history_since(state.get("history_text") or "", state.get("collected_since"))
    lines = [l[len("Client:"):].strip() for l in since.splitlines() if l.startswith("Client:")]
    lines.append(str(state.get("incoming_text") or ""))
    words = "\n".join(lines)
    if _SAYS_SINGAPORE.search(words):
        return None
    match = _HELPER_OVERSEAS.search(words)
    if not match:
        return None
    place = match.group(1)
    where = f"in {'the Philippines' if place.lower() == 'philippines' else place.title()}" if place else "overseas"
    return f"no - she is {where}, not in Singapore"


# Dec 2026 FIX 3: a second ask that came out word for word the same as the
# first is said with a short apology in front. PENDING THOMAS APPROVAL.
_SORRY_UNCLEAR = "Sorry if that wasn't clear."


def _same_question(reply: str, previous: str | None) -> bool:
    def core(text: str | None) -> str:
        found = re.findall(r"[^.!?\n]*\?", text or "")
        return " ".join((found[-1] if found else text or "").lower().split())
    return bool(previous) and core(reply) == core(previous)


# Thomas's testing, 29 Nov - 15 Dec 2026 (app/config.py). False = before.
ALL_AT_ONCE_FIX_ENABLED = settings.all_at_once_fix_enabled
INTAKE_MSG_V2_ENABLED = settings.intake_msg_v2_enabled


# Item 12 (2026-10-16): "Perfect — what email address should we use for
# updates?". The lead-in reads as a form ticking a box; it is taken off.
NO_PERFECT_LEAD_IN = True
_PERFECT_LEAD_IN = re.compile(r"^\s*perfect\s*(?:[,.!:;]|\s[-\u2013\u2014])\s*", re.IGNORECASE)


def without_perfect_lead_in(reply: str) -> str:
    if not NO_PERFECT_LEAD_IN or not reply:
        return reply
    out = _PERFECT_LEAD_IN.sub("", reply, count=1)
    if out == reply or not out.strip():
        return reply
    return out[0].upper() + out[1:]


def chosen_style(message: str) -> str:
    """'all' when the client asked for every question at once, else 'one' -
    one by one, no answer and an unclear answer all keep the normal flow."""
    return "all" if _STYLE_ALL.search(message or "") else "one"


def _question_with_options(field: ticket_service.Field) -> str:
    """The field's written question, with its options named when the question
    offers no choice of its own ("... or ...", or two options named) and the
    options are not a plain yes/no."""
    question = (field.question or field.label).strip()
    options = list(field.options or ())
    named = sum(1 for o in options if o.lower() in question.lower())
    offers_choice = named >= 2 or re.search(r"\bor\b", question, re.IGNORECASE)
    yes_no = all(re.match(r"(?:yes|no)\b", o, re.IGNORECASE) for o in options)
    if len(options) >= 2 and not offers_choice and not yes_no:
        question = f"{question.rstrip()} (for example: {', '.join(options[:5])})"
    return question


def list_line_keys(missing: list[ticket_service.Field],
                   collected: dict[str, Any]) -> list[list[str]]:
    """The field keys on each numbered line of the 'all at once' list."""
    groups, i = [], 0
    # Live, CB-2026-0334: the candidate list merged two questions into item 6
    # ("How would you like your rest days to work? ... What monthly salary are
    # you hoping for?"). Her list has one question per numbered item
    # (ALL_AT_ONCE_FIX_ENABLED); the employer lists keep their pairs.
    candidate = {id(f) for f in ticket_service.fields_for(ticket_service.CANDIDATE_HIRING)}
    while i < len(missing):
        if ALL_AT_ONCE_FIX_ENABLED and id(missing[i]) in candidate:
            groups.append([missing[i].key])
            i += 1
            continue
        partner = ticket_service.paired_field(missing[i], missing[i:], collected)
        groups.append([missing[i].key] + ([partner.key] if partner else []))
        i += 1 + (1 if partner else 0)
    return groups


def all_questions_message(missing: list[ticket_service.Field], collected: dict[str, Any],
                          first: bool, overrides: dict[str, str] | None = None,
                          lead: str = "") -> tuple[str, list[str]]:
    """The numbered message for 'all at once': every remaining question, a
    pair on one line. Returns (message, keys asked). `overrides` replaces a
    field's question (the part of it still unanswered); `lead` goes first."""
    by_key = {field.key: field for field in missing}
    overrides = overrides or {}
    lines, keys = [], []
    for group in list_line_keys(missing, collected):
        keys.extend(group)
        text = " ".join(overrides.get(key) or _question_with_options(by_key[key]) for key in group)
        lines.append(f"{len(lines) + 1}. {text}")
    head = _STYLE_LIST_FIRST if first else _STYLE_LIST_AGAIN
    # The "still missing" head already says they may skip (2026-10-29), so
    # only the full list carries the closing line.
    end = [_STYLE_LIST_END] if first or not guards.FRIENDLIER_LIST_WORDING else []
    if lead:
        # Same line as the head: the list is recognised by its first line.
        head = f"{lead} {head}"
    return "\n".join([head, *lines, *end]), keys


# Phone test 2026-10-16, home leave all at once: the reply "pingpong / she is
# from filipino / ..." had the helper's name on line 1, and Claire listed it as
# still missing - the extractor dropped the bare one-word line. A reply with one
# line per question is read line by line for the NAME questions the extractor
# left empty: a line that reads as a person's name is that name.
# False = the extractor alone.
LIST_LINE_NAMES = True
_LIST_NAME_KEYS = frozenset({"helper_name", "full_name"})
_LINE_NUMBER = re.compile(r"^\s*\d+\s*[.):-]?\s*")


def names_from_list_reply(state: dict, extracted: dict, previous: dict) -> dict[str, str]:
    """Name fields filled from their own line of a reply to the numbered list."""
    asked = state.get("last_question")
    groups = asked.get("lines") if LIST_LINE_NAMES and isinstance(asked, dict) else None
    if not groups:
        return {}
    lines = [line for line in (state.get("incoming_text") or "").splitlines() if line.strip()]
    if len(lines) != len(groups):
        return {}
    found = {}
    for group, line in zip(groups, lines):
        if len(group) != 1 or group[0] not in _LIST_NAME_KEYS:
            continue
        key = group[0]
        if str(extracted.get(key) or "").strip() or str(previous.get(key) or "").strip():
            continue
        name = _NAME_LEAD_IN.sub("", _LINE_NUMBER.sub("", line.strip())).strip(" .!")
        name = re.sub(r"^(?:her|his)\s+name\s+is\s+|^(?:she|he)\s+is\s+", "", name,
                      flags=re.IGNORECASE)
        if _looks_like_a_person(name) and len(name.split()) <= 3:
            if _names.NAME_GUARD_ENABLED:
                tidy = _names.valid_client_name(name)
                if tidy and not (key == "helper_name" and _names.is_helper_descriptor(tidy)):
                    found[key] = tidy[:300]
                continue
            found[key] = name[:300]
    return found

# Phase 3 Step 5 Batch F item 1 (2026-10-14). The extractor filed
# "immediately" as "as soon as possible - within 2 weeks", and replies echoed
# "within 2 weeks". A timing value carrying a timeframe the client's message
# does not state, where the message says ASAP/immediately/urgently, is filed in
# the client's own word. The prompt says the same (templates.
# TIMING_IN_CLIENT_WORDS); this holds whatever the model returns. Only for a
# field whose question asks when. False = the value as extracted.
CLIENT_TIMING_WORDS = True
_TIMEFRAME = re.compile(
    r"\b(?:\d+|one|two|three|four|five|six|a|few)\s*(?:(?:-|to)\s*\d+\s*)?"
    r"(?:days?|weeks?|months?)\b|\bfortnight\b",
    re.IGNORECASE,
)
_CLIENT_ASAP_WORD = (
    (re.compile(r"\bimmediate\w*", re.I), "immediately"),
    (re.compile(r"\burgent\w*", re.I), "urgently"),
    (re.compile(r"\b(?:right|straight)\s+away\b", re.I), "right away"),
    (re.compile(r"\basap\b|\bas\s+soon\s+as\s+possible\b", re.I), "as soon as possible"),
)


def timing_in_client_words(value: str, message: str) -> str:
    """The value, or the client's own ASAP word when the value adds a timeframe."""
    if not _TIMEFRAME.search(value or "") or _TIMEFRAME.search(message or ""):
        return value
    for pattern, word in _CLIENT_ASAP_WORD:
        if pattern.search(message or ""):
            return word
    return value


TIMELINE_MISMATCH_NOTE = (
    "\n\nThey want her to start {when}, sooner than the overseas timeline you are giving. "
    "Say so plainly in ONE sentence right after the timing line, and add that a transfer "
    "helper already in Singapore is usually faster - give the transfer timeline only if the "
    "records above state one, otherwise no figure. Do not promise a date and do not "
    "suggest the timeline can be shortened."
)


def wants_sooner_than_a_new_hire(collected: dict) -> bool:
    """'within 2 weeks', 'next week', 'ASAP' - sooner than 4 weeks."""
    value = str(collected.get("start_timeline") or "")
    if _ASAP.search(value):
        return True
    days = _expiry_in_days(value)
    return days is not None and days < _TIMELINE_MISMATCH_DAYS


# Phase 3 Step 5 Batch E item 5 (2026-10-14). Phone test, direct hire: a
# Myanmar helper still overseas, start "immediately", and nothing said about
# an overseas hire taking weeks. The Batch C item 8 rule, applied to direct
# hire: when she is NOT a transfer case (the overseas route) and they want her
# sooner than 4 weeks or immediately, the closing briefing says so in one
# sentence after the timing line, from the records' timeline only. No
# transfer-helper suggestion here - they have already chosen her. And the
# start date has to be ASKED for this to work: the replay found "no, she is
# still in the Philippines" filed as helper_availability, so an unasked start
# date is now kept only when the client's own message states a time.
# False = the old behaviour on both.
DIRECT_HIRE_TIMELINE_MISMATCH = True
DIRECT_HIRE_TIMELINE_NOTE = (
    "\n\nThey want her to start {when}, but she is overseas and this is the overseas "
    "route. Say so plainly in ONE sentence right after the timing line: she cannot start "
    "that soon, because the timeline you are giving applies. Use only the timeline in the "
    "records above. Do not promise a date and do not suggest the timeline can be "
    "shortened."
)


def overseas_start_too_soon(collected: dict) -> bool:
    """Direct hire, overseas route, and a start sooner than 4 weeks or 'immediately'."""
    if ticket_service._STILL_EMPLOYED.state(collected) != "closed":
        return False
    value = str(collected.get("helper_availability") or "")
    if _ASAP.search(value) or re.search(r"\b(?:now|today|tomorrow)\b", value, re.IGNORECASE):
        return True
    days = _expiry_in_days(value)
    return days is not None and days < _TIMELINE_MISMATCH_DAYS


# 2026-10-30 (direct hire, Filipino helper overseas, "available in 2 weeks"):
# the closing summary said "She cannot start in 5 to 6 weeks because the
# overseas process takes approximately 5 to 6 weeks after MOM approval" (the
# after-MOM-approval guard had swapped the client's "2 weeks" for the span),
# listed the generic documents ungrouped, gave four generic steps, and was
# headed with her full name. The summary is now built here, from the fees
# document: the client's date compared with the real timeline for her route
# (a sentence only when it is too soon), the documents grouped "From you" /
# "From the helper", the steps for her nationality and location, and the
# heading "Here is everything for hiring <first name> directly:". English
# only; a conversation in another language keeps the model-written summary.
# False = the model-written summary, as before.
DIRECT_HIRE_FIXED_SUMMARY = True

# 2026-10-30 (983b006 replay), each False for the earlier behaviour:
# SKIP_IS_AN_ANSWER - "skip" / "don't have" / "not sure" answers an optional
# field we last asked; NATIONALITY_FROM_WORDS - the helper's nationality named
# in the client's own words for this request fills helper_nationality;
# NO_NATIONALITY_WITH_NAME - the helper-name question never asks her
# nationality too.
SKIP_IS_AN_ANSWER = True
NATIONALITY_FROM_WORDS = True
NO_NATIONALITY_WITH_NAME = True
_SKIPS_IT = re.compile(
    r"^(?:skip|pass|nope|no|none|nil|n/?a|na|-|later|not now|not sure|unsure|no idea"
    r"|(?:i\s+)?(?:do\s*n[o']?t|dont)\s+(?:have|know)(?:\s+(?:it|one|her\s+number|any))?"
    r"|(?:i\s+)?(?:have\s+)?no\s+(?:number|idea)|not\s+available|prefer\s+not(?:\s+to\s+say)?)"
    r"[\s.!]*$",
    re.IGNORECASE,
)
_ASKS_NATIONALITY = re.compile(r"\bnationalit|\bwhich\s+country\b|\bwhere\s+is\s+she\s+from\b",
                               re.IGNORECASE)
_DH_SPAN = {  # (text, fewest days) from the fees document
    "PH": ("5 to 6 weeks after MOM approval", 35),
    "ID": ("4 weeks after MOM approval", 28),
    "MM": ("2 to 4 weeks after MOM approval", 14),
    "": ("4 to 6 weeks after MOM approval", 28),
    "SG": ("1 to 2 weeks", 7),
}
_DH_FROM = {"PH": "the Philippines", "ID": "Indonesia", "MM": "Myanmar"}
_DH_EMBASSY = {
    "PH": [
        "Her contract is submitted to the Philippine embassy for verification, and her "
        "Overseas Employment Certificate (OEC) is processed.",
        "She takes her fit-to-fly medical at a Philippine Department of Health "
        "accredited clinic.",
    ],
    "ID": [
        "A job order goes through the Indonesian embassy portal; once it is approved, you "
        "sign three original copies of the contract with the IPA form, and our runner "
        "takes them to the embassy.",
    ],
    "MM": [
        "You sign the IPA form; our partner in Myanmar has her sign it and confirm her "
        "earliest travel date, and we send MOM's security bond form for her immigration "
        "clearance.",
    ],
    "": [
        "She completes the embassy stage for her nationality.",
    ],
}
_DH_WHEN_LEAD = re.compile(
    r"^(?:she\s+(?:is|will\s+be|can\s+(?:start|join)|could\s+start)\s+)?(?:available\s+)?"
    r"(?:to\s+start\s+)?(?:from\s+)?",
    re.IGNORECASE,
)


def _dh_when(value: str) -> str:
    when = _DH_WHEN_LEAD.sub("", value.strip()).strip().rstrip(".")
    return f"in {when}" if re.match(r"\d", when) else when


def direct_hire_summary(collected: dict) -> str:
    """The direct-hire closing summary, from the fees document."""
    in_singapore = ticket_service._STILL_EMPLOYED.state(collected) == "open"
    nat = lead_service.nationality_code(str(collected.get("helper_nationality") or "")) or ""
    nat = nat if nat in _DH_FROM else ""
    span, fewest = _DH_SPAN["SG" if in_singapore else nat]
    where = ("as she is already in Singapore" if in_singapore else
             f"for a helper coming from {_DH_FROM[nat]}" if nat else
             "for a helper coming from overseas")
    name = str(collected.get("helper_name") or "").strip()
    first = name.split()[0] if name and name.lower() != UNANSWERED else ""
    first = guards.tidy_name_case(first) if first else ""
    lines = [f"Here is everything for hiring {first} directly:" if first
             else "Here is everything for your direct hire:", ""]

    value = str(collected.get("helper_availability") or "").strip()
    days = None if value.lower() in ("", UNANSWERED) else (
        0 if _ASAP.search(value) or re.search(r"\b(?:now|today)\b", value, re.IGNORECASE)
        else _expiry_in_days(value))
    if days is not None and days < fewest:
        lines.append(f"She won't be able to start {_dh_when(value)} – {where} it takes "
                     f"about {span}.")
    else:
        lines.append(f"{where[0].upper()}{where[1:]}, it takes about {span}.")
    lines += [
        "",
        "A direct hire costs less than a full recruitment, as there is no sourcing or "
        "matching; our agent will confirm the exact fee based on your requirements. "
        "Government costs are separate: the monthly levy to MOM is $300, or $60 at the "
        "concessionary rate, and a $5,000 security bond is arranged as an insured bond.",
        "",
        "Here is what we will need:",
        "From you:",
        "1. A copy of your NRIC or ID",
        "2. Proof of income (your Income Tax Assessment or a declaration of monthly income)",
        "From the helper:",
        "1. A copy of her passport",
        "2. Her medical report",
        "3. Her school certificate",
    ]
    if in_singapore:
        lines.append("4. Her current Work Permit details")
    if in_singapore:
        steps = [
            "You authorise us through Singpass to deal with MOM for you, and we prepare "
            "your documents for you to sign.",
            "Her release is arranged with her current employer.",
            "We file the work permit application with MOM and arrange the security bond "
            "and insurance.",
            "Once MOM approves, she has her medical examination and we complete her work "
            "permit - there is no embassy step and no travel.",
            "She starts work with you.",
        ]
    else:
        steps = [
            "You authorise us through Singpass to deal with MOM for you, and we prepare "
            "your documents for you to sign.",
            "We file the work permit application with MOM and arrange the security bond "
            "and insurance.",
            "MOM issues the In-Principle Approval (IPA).",
            *_DH_EMBASSY[nat],
            "She travels to Singapore, has her medical examination on arrival, and we "
            "complete her work permit.",
        ]
    lines += ["", "Here is the process from here:"]
    lines += [f"{i}. {s}" for i, s in enumerate(steps, 1)]
    lines += ["", BRIEFING_CLOSING_LINE]
    return "\n".join(lines)


# 2026-10-30 (replacement, current helper with the client 2 years, being sent
# home, "ASAP"): the model-written summary deferred the fee with no rule,
# listed only the client's documents and gave four of the new helper's steps,
# nothing about the helper leaving. Built here instead, from the fees document:
# the package rule (2 replacements within 6 months; $288 inside it, no figure
# outside it, not placed by us, or tenure unknown), one transfer-helper line
# when they want it ASAP, documents "From you" / "About your current helper",
# her exit steps (Work Permit cancelled, flight home, security bond
# discharged) and then the new helper's steps, headed "Here is everything for
# replacing <first name>:". English only. False = the model-written summary.
REPLACEMENT_FIXED_SUMMARY = True
_WANTS_TRANSFER_HELPER = re.compile(r"\btransfer\b|\balready\s+in\s+singapore\b", re.IGNORECASE)
_TRANSFERRING_OUT = re.compile(r"\btransfer", re.IGNORECASE)
_GOING_HOME = re.compile(r"\bhome\b|\bback\b|\brepatriat|\bsend(?:ing)?\s+her\b", re.IGNORECASE)


def replacement_summary(collected: dict) -> str:
    """The replacement closing summary, from the fees document."""
    name = str(collected.get("helper_name") or "").strip()
    first = name.split()[0] if name and name.lower() != UNANSWERED else ""
    first = guards.tidy_name_case(first) if first else ""
    her = first or "your current helper"
    lines = [f"Here is everything for replacing {first}:" if first
             else "Here is everything for your replacement:", ""]

    wants = str(collected.get("replacement_preferences") or "")
    transfer_helper = bool(_WANTS_TRANSFER_HELPER.search(wants)) and "not" not in wants.lower()
    lines.append("It takes about 1 to 2 weeks for a transfer helper already in Singapore."
                 if transfer_helper else
                 "It takes about 4 to 6 weeks for a replacement helper from overseas.")
    when = str(collected.get("timeline") or "")
    if not transfer_helper and (_ASAP.search(when) or re.search(r"\burgent", when, re.IGNORECASE)):
        lines.append("If you need someone sooner, a transfer helper already in Singapore can "
                     "usually start in 1–2 weeks.")

    months = months_with_us(collected.get("helper_tenure"))
    from_us = str(collected.get("helper_from_us") or "")
    rule = "A replacement under a Ming Hwee package is covered for 2 replacements within 6 months"
    if months is not None and months >= _REPLACEMENT_PERIOD_MONTHS:
        fee = (f"{rule}. As {her} has been with you for more than 6 months, that replacement "
               "period has passed, so our agent will confirm the fee.")
    elif from_us and not placed_by_us(from_us):
        fee = (f"{rule} of a helper we placed. As {her} was not placed by us, it does not "
               "apply, so our agent will confirm the fee.")
    elif months is not None and placed_by_us(from_us):
        fee = (f"{rule}, and {her} was placed by us less than 6 months ago, so this "
               "replacement falls under her package. The replacement and documentation fee "
               "is $288; insurance and third-party processing fees are charged again.")
    else:
        fee = f"{rule} of placement; our agent will confirm the fee for your replacement."
    lines += ["", fee, "",
              "Here is what we will need:",
              "From you:",
              "1. A copy of your NRIC",
              "2. Proof of income (your Income Tax Assessment or a declaration of monthly income)",
              "About your current helper:",
              "1. A copy of her passport",
              "2. Her Work Permit details"]

    exit_ = str(collected.get("current_helper_exit") or "")
    if _TRANSFERRING_OUT.search(exit_):
        steps = [f"We arrange {her}'s transfer to her new employer; her Work Permit is "
                 "cancelled once the transfer goes through, and her security bond is discharged."]
    elif _GOING_HOME.search(exit_):
        steps = [f"We cancel {her}'s Work Permit with MOM.",
                 "We book her flight home.",
                 "Her security bond is discharged once she has left Singapore."]
    else:
        steps = [f"We cancel {her}'s Work Permit, arrange her flight home or her transfer, "
                 "and her security bond is discharged."]
    steps += [
        "We go through your revised requirements, shortlist matching candidates and arrange "
        "a video interview.",
        "Once you confirm the one you want, you sign the Replacement form, authorise us "
        "through Singpass and sign the rest of the set electronically.",
        "We send the Job Offer Form to her agency, and the new helper's documents (passport "
        "copy, medical report, school certificate, signed Job Offer Form) are collected "
        "through our partner.",
        "We submit the application to MOM; once the In-Principle Approval (IPA) is issued, "
        "you both sign it.",
        "We arrange her insurance and security bond and agree when you are free to collect her.",
        "She arrives, has her medical and her Settling-In Programme, and we hand over to you.",
    ]
    lines += ["", "Here is the process from here:"]
    lines += [f"{i}. {s}" for i, s in enumerate(steps, 1)]
    lines += ["", BRIEFING_CLOSING_LINE]
    return "\n".join(lines)


def states_a_time(text: str) -> bool:
    """A date, a span, or 'immediately' / ASAP."""
    return states_a_date(text) or bool(_ASAP.search(text or ""))


# Phase 3 Step 5 Batch C item 7 (2026-10-14): asked about rest days, a client
# who wants none, or fewer than one a week with nothing said about paying for
# them, is acknowledged, told the MOM rule in one sentence, and the intake
# carries on - never refused, never lectured. The rule is quoted ONLY from the
# knowledge base row that holds it ("Does my helper have to get a day off
# every week?", fetched by its own search); if that row cannot be found the
# turn goes ahead as before and nothing is said. False = no rule sentence.
REST_DAY_RULE = True
REST_DAY_RULE_QUERY = "Does my helper have to get a day off every week?"
_NO_REST_DAY = re.compile(
    r"\b(?:no|zero|without)\s+(?:rest|off)\s*days?\b|\bno\s+days?\s+off\b|\bno\s+off\b"
    r"|\b(?:none|never|nil)\b|\bwork\w*\s+every\s*day\b|\bevery\s*day\b"
    r"|\b(?:7|seven)\s+days\s+a\s+week\b|\bdo(?:es)?\s*n[o']?t\s+need\s+(?:a\s+|any\s+)?(?:rest|off|day)",
    re.IGNORECASE,
)
_FEW_REST_DAYS = re.compile(
    r"\b(?:once|one|1|twice|two|2)\s+(?:(?:rest|off)\s+days?\s+|days?\s+off\s+|days?\s+)?"
    r"(?:a|per|each|every)\s+month\b|\bonce\s+monthly\b",
    re.IGNORECASE,
)
_PAID_FOR = re.compile(r"\b(?:compensat\w*|pay|paid|extra|in\s+lieu)\b", re.IGNORECASE)
REST_DAY_RULE_NOTE = (
    "\n\nThey have said she would have no rest day, or fewer than one a week. "
    "Acknowledge their answer, then state the MOM rest-day rule in ONE short sentence, "
    "taken only from this record and adding nothing to it: \"{rule}\" Do not refuse, do "
    "not lecture, do not tell them what they must do beyond that one sentence, and do "
    "not ask about it again - then ask your next question."
)


# Phase 3 Step 5 Batch E item 9 (2026-10-14). Phone test: after "no rest day"
# got the one-line MOM rule, "but I don't want to give any rest day" got "How
# did you hear about Ming Hwee?" - ignored - and "what?? I am telling you I
# don't give her any rest days" got the rule explained and no next question.
# Reproduced 2 of 2 (one pushback ignored in each run). The C item 7 rule only
# fires when THIS turn extracts rest_day, and a pushback does not re-answer it.
# Now a pushback - rest days already filed as none or too few, and this message
# refuses again - is acknowledged once with the rule in one sentence from the
# KB row, then the pending question; a later pushback is acknowledged without
# the rule and the question still asked. Never ignored, never a lecture.
# False = the C item 7 behaviour alone.
REST_DAY_PUSHBACK = True
_REST_DAY_WORDS = re.compile(r"\brest\s*days?\b|\bdays?\s+off\b|\boff\s*days?\b", re.IGNORECASE)
_REFUSES = re.compile(
    r"\b(?:don'?t|dont|do\s+not|won'?t|wont|will\s+not|not\s+going\s+to|no|never|refuse\w*"
    r"|can'?t|cannot|without)\b",
    re.IGNORECASE,
)
REST_DAY_PUSHBACK_NOTE = (
    "\n\nThey are pushing back on the rest-day rule. In ONE short sentence acknowledge "
    "that you have noted their preference and restate the MOM rule, taken only from this "
    "record and adding nothing to it: \"{rule}\" Our agent will go through it with them. "
    "Do not argue, do not lecture, do not refuse them and do not ask about rest days "
    "again - then ask your next question."
)
REST_DAY_PUSHBACK_AGAIN_NOTE = (
    "\n\nThey are pushing back on the rest-day rule again. You have already told them "
    "the rule: do NOT repeat it. In one short clause say you have noted it and our agent "
    "will go through it with them, then ask your next question."
)


def pushes_back_on_rest_day(text: str, collected: dict) -> bool:
    """Rest days already filed as none or too few, and this message refuses again."""
    filed = str((collected or {}).get("rest_day") or "")
    if not filed or filed.lower() == UNANSWERED or not too_few_rest_days(filed):
        return False
    message = text or ""
    return bool(
        too_few_rest_days(message)
        or (_REST_DAY_WORDS.search(message) and _REFUSES.search(message))
    )


def too_few_rest_days(text: str) -> bool:
    """'no rest day', 'she works every day', 'one day off a month'."""
    t = text or ""
    if _NO_REST_DAY.search(t):
        return True
    return bool(_FEW_REST_DAYS.search(t) and not _PAID_FOR.search(t))


async def rest_day_rule_record() -> str:
    """The knowledge base row that states the MOM rest-day rule, or ''."""
    from app.services import rag  # local: rag pulls in the embeddings client

    try:
        rows = await rag.search(REST_DAY_RULE_QUERY, match_count=3)
    except Exception:  # noqa: BLE001 - no rule sentence is the safe outcome
        logger.exception("Rest-day rule search failed - saying nothing about it")
        return ""
    for row in rows or []:
        # The row carries "a week ." with a space before the stop; it is copied.
        text = re.sub(r"\s+([.,;])", r"\1", str(row.get("answer") or row.get("content") or "")).strip()
        if (float(row.get("similarity") or 0.0) >= settings.rag_soft_floor
                and re.search(r"\brest day\b", text, re.I) and re.search(r"\bweek\b", text, re.I)):
            return text
    return ""


# Step 5 Batch B2 item 7: the fields that hold a phone number, and what the
# question says when the number given did not look like one. The number is
# never read back - it may be somebody's real number with a digit wrong.
PHONE_FIELDS = ("employer_contact", "helper_contact")
PHONE_RECHECK_NOTE = (
    "\n\nThe phone number they just gave does not look like a phone number (a "
    "digit may be missing, or there are + signs in the middle of it), so it has "
    "NOT been recorded. Ask for it once more and say why, in one short sentence. "
    "Do NOT repeat back the number they wrote, and do not guess at it."
)


# An address that parses but is almost certainly mistyped. Live, same round:
# "Vd@gmail.con" went onto the lead exactly as written. Email is the only
# channel the office has for sending helper profiles, so a wrong one does not
# fail loudly — it fails silently, forever, and nobody finds out.
_EMAIL_SHAPE = re.compile(r"^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$")
_TYPO_DOMAINS = re.compile(
    r"@(?:gmial|gmai|gmal|gnail|hotmial|hotmai|homail|yahooo|yaho|outlok|outllok)\.|"
    r"\.(?:con|cmo|ocm|xom|vom|c0m|comm|cim|cpm|om)$",
    re.IGNORECASE,
)


def _unfinished(
    service_type: str, collected: dict[str, Any], asked: dict[str, int]
) -> tuple[list[ticket_service.Field], dict[str, str]]:
    """Fields holding a value that does not actually answer them.

    missing_fields() asks one question — is the key set? That is the right test
    for most answers and the wrong one for two shapes that have both now gone
    out to a client: an answer that says something exists without saying what
    it is, and a contact address that is plainly mistyped.

    The value is KEPT either way. It is real and it belongs on the ticket; it
    is simply not finished, so the field goes back to the front of the queue
    and is asked once more for the part that is missing. The ask counters still
    apply, so this adds at most one more question and can never loop.
    """
    fields: list[ticket_service.Field] = []
    notes: dict[str, str] = {}
    for field in ticket_service.fields_for(service_type):
        value = str(collected.get(field.key) or "").strip()
        if not value or value.lower() == UNANSWERED:
            continue
        note = ""
        if field.key == "email":
            # email is max_asks=1, so the ordinary limit would rule out ever
            # querying a typo. Exactly one confirmation is allowed instead.
            if asked.get(field.key, 0) <= field.max_asks and (
                not _EMAIL_SHAPE.match(value) or _TYPO_DOMAINS.search(value)
            ):
                note = (
                    f'\n\nThey gave their email as "{value}", which looks like it may '
                    "have a typo in it. Read it back to them exactly as they wrote it "
                    "and ask if that is right. Do NOT correct it yourself and do NOT "
                    "say what you think it should be — just check."
                )
        # `<=`, not `<`, and for the same reason the email branch uses it:
        # helper_profile and additional_notes are both max_asks=1, so the
        # ordinary limit would rule out ever querying a bare "Yes" on exactly
        # the two fields this was written for. One extra ask, never more.
        elif (
            asked.get(field.key, 0) <= min(field.max_asks, MAX_ASKS_PER_FIELD)
            and _BARE_YES_NO.match(value)
            and (not _yes_no_question(field.question)
                 # 15 Nov change 3: "Are there any special needs or routines...?"
                 # reads as yes/no, but a bare yes still says nothing about them.
                 or (ticket_service.SPECIAL_REQUIREMENTS_Q_ENABLED
                     and field.key == "special_requirements" and not _BARE_NO.match(value)))
            and not (_BARE_NO.match(value) and (_ASKS_FOR_ANY.match(field.question)
                                                or _OFFERS_NONE.search(field.question)))
        ):
            note = (
                f'\n\nThey answered "{value}", which does not tell you anything '
                "about it. Your question was not a yes-or-no one. Acknowledge "
                "them and ask warmly for the actual detail, in your own words - "
                "do not repeat the question back word for word."
            )
        elif asked.get(field.key, 0) < min(
            field.max_asks, MAX_ASKS_PER_FIELD
        ) and _ASSERTS_WITHOUT_DETAIL.search(value):
            note = (
                f'\n\nThey have told you "{value}" — that something is there, but not '
                "what it is, and what it is, is the part that matters. Ask them for it "
                "directly, warmly, now. Do not thank them and change the subject: "
                "skipping past the one thing a client has just raised is what makes "
                "them feel unheard."
            )
        if note:
            fields.append(field)
            notes[field.key] = note
    return fields, notes


def _states_a_care_type(text: str) -> bool:
    """Whether a requirement value says anything beyond 'I want a helper'.

    Deliberately a subtractive test rather than a list of care types: the
    agency's own vocabulary keeps growing, and a whitelist would silently drop
    'post-natal' or 'stroke recovery' the first time someone said it.
    """
    remainder = _CARE_TYPE_FILLER.sub(" ", text or "")
    return bool(re.sub(r"[^a-z0-9]+", "", remainder.lower()))


# Whether the client's message mentions care or housework AT ALL.
#
# ADDITIVE, and deliberately the opposite shape to _states_a_care_type above,
# which is subtractive. The two are asking different questions and the test that
# was here asked the wrong one.
#
# `_states_a_care_type` is right for the VALUE: "does this value name work
# rather than restate the enquiry" is a question about content, and a
# subtractive test cannot go stale as the agency's vocabulary grows.
#
# Applied to the client's MESSAGE it answers "did they write any word that is
# not hiring filler", which is true of almost every sentence anyone sends.
# Measured 2026-09-16 against a real transcript, it returned True for **every
# one of the client's eighteen messages**, including "10", "HDB", "600" and
# "google" - a bare digit is not filler, so it survives the subtraction and
# reads as a stated care type.
#
# The live cost, ticket-visible: the opening message was "hey i want to hire a
# helper" and `requirement` came back "general housework" - never said. The
# field therefore looked answered and was NEVER ASKED, so the collection opened
# on "how many people live in your household?", `children_detail` and
# `elderly_detail` closed with it, and seventeen questions later the client
# wrote "one thing to flag i didnt mention what type of service i need then how
# you move forward". Told "You're looking for general housework", they replied
# "how you will pretend it is general housework". That is the 2026-09-07 defect
# this guard was written for, reaching a client again.
#
# And it survived because of ONE WORD. "i want to hire a helper" subtracts to
# "" and is correctly blocked - the exact sentence of the 2026-09-07 incident.
# "hey i want to hire a helper" subtracts to "hey", which is not filler, so it
# passes. Same one-word gap as "what is THE cost" (2026-09-08), "what is the
# FURTHER process" and the plural "fees" (2026-09-10).
#
# A whitelist is the right shape HERE and not on the value, because the two
# failures cost different amounts. Missing a care type the client volunteered
# costs one question - the field stays open and we ask it, which we were going
# to do anyway. Accepting one nobody gave costs a helper matched against an
# invented requirement and a ticket that says so. CLAUDE.md's own words:
# "Matching a helper against a requirement nobody gave is worse than having no
# requirement at all." So this fails towards asking.
_CARE_MENTION = re.compile(
    # Who the help is for.
    r"child|kid|baby|babies|newborn|new\s*born|infant|toddler|son|daughter|twin"
    r"|elder|senior|grandmother|grandfather|grandma|grandpa|granny|grandparent"
    r"|\bmum\b|\bmom\b|mother|\bdad\b|father|parent|in-?law|husband|wife"
    # Their condition, which is how most people say it.
    r"|bed\s*ridden|bedridden|stroke|dementia|alzheimer|wheel\s*chair"
    r"|disabled|disabilit|special\s+needs|patient|nursing|post-?natal"
    r"|confinement|pregnan|recovery|medical\s+condition|mobility"
    # The work itself.
    r"|care|caring|caregiv|look(?:ing)?\s+after|take\s+care|attend\s+to"
    r"|house\s*work|house\s*hold|chore|cleaning|\bclean\b|cook|laundry"
    r"|iron(?:ing)?|marketing|groceries|errand",
    re.IGNORECASE,
)


def _mentions_care(text: str) -> bool:
    """Whether the client's own words name care or housework at all.

    The gate on INFERRING a care type from a message that was answering some
    other question. Once the field has actually been asked, this is not
    consulted: their answer is their answer, whatever words it uses.
    """
    return bool(_CARE_MENTION.search(text or ""))


# Why we are asking, for the questions where a client would reasonably wonder.
#
# Thomas, 2026-09-09: "Right now Claire fires off questions back-to-back with no
# context ... Customers are more likely to answer fully and feel at ease if she
# briefly explains why she's asking." He named the four - pets, house rules,
# budget, rest days - and was equally clear about the rest: "We don't need this
# on every single question ... Keep the simpler ones (number of children, home
# type) short and direct as they are now." A reason attached to "how many
# bedrooms" is padding, and padding on every turn is its own kind of robotic.
#
# The REASON is supplied and the wording is not, the same rule
# _COLLECTION_PURPOSE follows: a fixed lead-in repeated at four points in one
# conversation is exactly the formula strip_repeated_opener exists to stop.
#
# Keyed on the field key, so the ones shared with transfer_employer through
# _hiring_field get it in both flows without a second copy (§9.8).
# Step 5 Batch E item 11: the religion question as one plain question with a
# short reason. False = the 2026-09-22 reason and the read-out invitation.
SHORT_RELIGION_QUESTION = True

_WHY_WE_ASK: dict[str, str] = {
    # Added 2026-09-17 with the field. Religion is the most personal thing
    # either side is asked for, and a question like that arriving bare is the
    # 2026-09-09 complaint that created this table. Both entries are the SAME
    # reason said to two different listeners, and both survive being asked
    # "why?" - which is the test the 2026-09-17 purpose-note defect set.
    # The tail was "rather than becoming something either of you has to work
    # around later" until 2026-09-22 - the same "rather than X later" shape
    # that `additional_notes` was compressed into "so there are no surprises
    # later". Nobody reported this one; the sweep below found it, which is the
    # point of deriving the rule over the table rather than fixing the field
    # that was reported. It now ends the way the helper's own half does.
    # Batch E item 11 (2026-10-14): the phone test read "To ensure her faith and
    # your household practices are compatible from the start, and any dietary or
    # handling considerations are agreed beforehand, would you prefer Muslim,
    # Christian, ... or more than one option, including another religion?" -
    # too long. One short reason now; the old one is kept for the switch.
    "helper_religion": (
        "so we can match her to your household"
        if SHORT_RELIGION_QUESTION
        else "so her faith and your household's practices fit together from day "
        "one, and anything she does not eat or handle is agreed before she starts"
    ),
    "religion": "so we place you with a household whose practices you are "
                "comfortable with, and so anything you do not eat or handle is "
                "agreed before you accept the job",
    # Reworded 2026-09-29. The old reason ("so we only put forward helpers who
    # are genuinely comfortable around animals") came out live as "To match her
    # with someone comfortable in your home", which the agency said "sounds
    # wrong, preferably change it to 'match her with a suitable house'". The
    # reason is now written the way they asked for it to be said.
    "pets": "so we can match her with a suitable house - one with animals she "
            "is comfortable around, since every helper is asked about pets",
    "rest_day": "so we can set the expectation with the helper before she "
                "accepts, which is where most rest-day disagreements start",
    # Reworded 2026-09-22. The agency, on reading it live: "the phrase 'no
    # surprises' sounds weird, can rephrase it better as it sounds too casual
    # ... e.g. so we can set the expectations for the helper / so we can lay
    # out clear ground rules". The old reason ended "rather than discovered
    # later", and the model compressed that into "so there are no surprises
    # later" - a throwaway line in a conversation that ends in a Service
    # Agreement. It now names what we DO with the answer, which is the register
    # `rest_day` above already had, and the register rule in _field_guidance
    # forbids the compression outright.
    "additional_notes": "so your house rules are set out clearly with the "
                        "helper and agreed before she starts",
}


# --- Is this more than one helper can do? ------------------------------------
#
# See the 2026-09-17 change log. Both halves must hold, and the thresholds are
# deliberately high: the cost of firing wrongly is telling a client their job
# is too big when it is not, which talks them out of a placement.
_CARE_KINDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("childcare", ("childcare", "child care", "children", "kids", "baby",
                   "infant", "toddler", "newborn")),
    ("eldercare", ("eldercare", "elder care", "elderly", "grandmother",
                   "grandfather", "senior", "bedridden", "dementia")),
    ("housework", ("housework", "house work", "cleaning", "clean", "cooking",
                   "cook", "chores", "laundry", "ironing")),
)

# An answer that covers the lot without naming the parts.
_WHOLE_SCOPE = re.compile(
    r"\ball of the above\b|\ball of these\b|\beverything\b|\bcombination\b"
    r"|\bboth\b|\beverything else\b",
    re.IGNORECASE,
)

_FIRST_COUNT = re.compile(r"\d+")

# A household of five, or a home with five bedrooms. Below this it is an
# ordinary placement whatever the scope.
_LARGE_HOUSEHOLD = 5


def _scope_breadth(requirement: Any) -> int:
    """How many different kinds of work they have asked for."""
    text = str(requirement or "").lower()
    if _WHOLE_SCOPE.search(text):
        return len(_CARE_KINDS)
    return sum(1 for _, words in _CARE_KINDS if any(w in text for w in words))


def _leading_count(value: Any) -> int:
    """The first number in an answer - "6", "12 bedrooms and 10 toilets"."""
    found = _FIRST_COUNT.search(str(value or ""))
    return int(found.group(0)) if found else 0


def _heavy_workload(collected: dict[str, Any]) -> bool:
    """Whether what they have described is more than one helper can carry.

    Both halves required. The scope must cover more than one kind of work AND
    the household must be large - by headcount or by the size of the home, so a
    twelve-bedroom house counts even when only four people live in it.
    """
    if _scope_breadth(collected.get("requirement")) < 2:
        return False
    return (
        _leading_count(collected.get("household")) >= _LARGE_HOUSEHOLD
        or _leading_count(collected.get("home_size")) >= _LARGE_HOUSEHOLD
    )


# BUDGET IS DELIBERATELY ABSENT from _WHY_WE_ASK, and Thomas named it. Measured four times on
# 2026-09-09, twice with no retrieval and twice through the real path with the
# salary rows in context: told to explain WHY it wants a budget, the model
# supplies a helpful salary range out of its own knowledge - "$500 to $700" -
# ungrounded_figures bins the entire reply, and the client receives the bare
# "Do you have a monthly salary budget in mind?" with no reason attached at all.
# That is strictly worse than not explaining, and it costs an extra LLM call to
# get there. Rewording the reason to contain no money word did not help; the
# question is about salary, so the model completes it with one.
#
# The way to close this is data, not prompt: with a grounded salary band in the
# knowledge base for the nationality and experience in hand, the figure would
# survive ungrounded_figures and the explanation with it. That is Ming Hwee's to
# supply. Until then the budget question stays short and direct, which is what
# it did before.


# Services a client can ask to hear about before going ahead - every employer
# intake. Not the candidate flows (she is registering, not buying), not the
# money enquiries (a price question is answered on its own), and not the
# complaint, disputes or a missing helper (nobody asks for a brochure there).
_OVERVIEW_ON_REQUEST = frozenset(
    {
        "new_hiring",
        "direct_hiring",
        "replacement",
        ticket_service.TRANSFER_EMPLOYER,
        "renewal",
        "home_leave",
        "passport_renewal",
        "insurance",
    }
)

# Asking to be told about it, as opposed to asking for it. Measured against the
# two live openings on conversation 26 - "find out more about direct hire
# process and costs" and "know more about hiring transfer helpers and the costs
# involved" - which asks_for_process catches one of and asks_about_price the
# other, and neither of which is a question.
_WANTS_TO_KNOW = re.compile(
    r"\b(?:find\s+out|know|learn|hear|understand)\s+(?:more\s+)?(?:about|on)\b"
    r"|\btell\s+me\s+(?:more\s+)?about\b"
    r"|\bmore\s+(?:info(?:rmation)?|details?)\s+(?:on|about|regarding)\b"
    r"|\bhow\s+does\s+(?:it|this|a|the)\b[^.?!]{0,30}\bwork\b",
    re.IGNORECASE,
)


# The closing question of a long answer, split onto a line of its own. Asked
# for in ENQUIRY_OVERVIEW_NOTE and, measured 2026-10-07, ignored 2 runs of 2:
# "...before anything is signed. May I know your name?" - the one line the
# client has to answer, buried at the end of a paragraph about contract terms.
_TRAILING_QUESTION = re.compile(r"([.!])[ \t]+([^.!?\n]*\?)\s*$")


def _question_on_its_own_line(reply: str) -> str:
    """Move a closing question that shares a line with other text onto its own."""
    return _TRAILING_QUESTION.sub(r"\1\n\n\2", (reply or "").rstrip())


def enquiry_overview_due(state: ConversationState) -> bool:
    """Whether this turn answers "tell me about this service" before collecting.

    True on the turn a client opens an employer service by asking how it works,
    what it involves or to know more about it - and only before its collection
    has started, and never on a topic a human already owns. Read by three
    callers that must agree: the router (send it to the collector, even when the
    classifier called it a fee question), the retriever (search for the whole
    service, not the cost alone) and the collector (answer it in full, then ask).
    See templates.ENQUIRY_OVERVIEW_NOTE for the conversation that made it.
    """
    message = state.get("incoming_text") or ""
    # A specific question about hiring (intent_classifier.HIRE_IS_NEW_HIRE) is
    # answered on its own, not with the whole overview (2026-10-28).
    if state.get("answer_only"):
        return False
    how_to = client_facts.KB_GAP_NOT_FOR_SERVICES and client_facts.asks_how_to(message)
    if not (asks_for_process(message) or _WANTS_TO_KNOW.search(message) or how_to):
        return False
    contact = effective_contact_type(state)
    service = ticket_service.resolve_service(state.get("service_type"), contact)
    if service not in _OVERVIEW_ON_REQUEST:
        return False
    topic = ticket_service.topic_key_for(service, contact, state.get("intent"))
    if topic and topic in (state.get("blocked_topics") or {}):
        return False
    if state.get("collected_service") == service and any(
        (state.get("asked_field_counts") or {}).values()
    ):
        # 29 Dec 2026: "how do I go about it, able to guide me?" with a question
        # or two already asked still gets the process, once per conversation.
        return bool(
            how_to and client_facts.service_request(message)
            and f"overview:{service}" not in (state.get("flagged_once") or [])
            and not _confirm.pending(state, service)
            and ticket_service.missing_fields(service, state.get("collected_info") or {})
        )
    return True


def briefs_on_this_turn(service_type: str | None, asked: dict | None) -> bool:
    """Whether this is the turn a small-ticket service explains itself.

    Exactly one turn per collection — the one after the first question, so the
    briefing never shares a message with the introduction (see the note at the
    call site for the 2026-09-04 reason).

    This is a function, and asserted by scripts/selfcheck_flows.py across a
    whole turn sequence, because the condition it replaces COULD NOT EVER BE
    TRUE and nobody noticed for five days:

        brief_on_turn = 1 if _is_first_contact(state) else 0
        if service_type in _SMALL_TICKET_SERVICES
           and sum(asked.values()) == brief_on_turn:

    `_is_first_contact` is only true while the history is empty, which is only
    true while nothing has been asked. So brief_on_turn was 1 exactly when
    sum(asked) was 0, and 0 exactly when sum(asked) was 1 or more — the two
    sides could never meet. Introduced 2026-09-04 in the commit that made the
    briefing "wait a turn"; found 2026-09-09 by walking both small-ticket
    services end to end and noticing that neither of them ever explained
    itself.

    It is the same failure signature as the budget guard: a feature that
    silently does nothing looks exactly like a feature working quietly, because
    what the client gets is a perfectly reasonable question either way.
    """
    if service_type not in _OVERVIEW_AT_START:
        return False

    # A service that briefs at the END does not also brief at the start.
    #
    # passport_renewal is the only one, and letting it do both was a straight
    # regression: measured 2026-09-09 the moment the dead condition above was
    # fixed, the opening overview came back as "We handle the passport renewal
    # from the embassy appointment through to the renewed passport being
    # returned to you" — the embassy and the appointment, which the 2026-09-09
    # meeting removed from this flow by name, arriving before the client has
    # even given the helper's name. The overview query retrieves the process
    # rows, and those rows describe OUR processing.
    #
    # It also has nothing to add: BRIEFING_AFTER gives that flow a full closing
    # briefing with the timeline, the cost, the documents and the client's own
    # next steps, which is what the agency asked for and what they now get.
    if service_type in ticket_service.BRIEFING_AFTER:
        return False

    return sum((asked or {}).values()) == 1


# What a client whose name is already on their file is greeted with, once, at
# the top of a collection. A module constant rather than an inline string so
# selfcheck_flows.py can assert it greets AND forbids re-asking. See the note
# at the call site for the live conversation that produced it.
# The ending every closing briefing must carry, and the test for whether the
# model already wrote one. The test is deliberately loose - any of the three
# ways the sanctioned line is phrased counts - because the point is not to make
# every briefing end in the same words, it is that none of them ends without
# telling the client their enquiry is with a person now.
_ANNOUNCES_HANDOVER = re.compile(
    r"\bpassed\s+(?:this|it|everything|them)\b"
    r"|\blive\s+agent\b"
    r"|\b(?:consultant|agent)\s+will\s+(?:be\s+in\s+touch|contact|connect|reach)\b"
    r"|\bour\s+team\s+will\s+(?:be\s+in\s+touch|contact|connect|reach)\b",
    re.IGNORECASE,
)

BRIEFING_CLOSING_LINE = (
    "I've passed everything to our team, and a live agent will connect with "
    "you shortly. In the meantime, is there anything else I can help you with?"
)


RECORD_NAME_NOTE = (
    "\n\nUse their name in THIS message: {name}. Open with a short greeting or "
    "acknowledgement that CARRIES the name - \"Thanks, {name}\", \"Hi {name}\", "
    "\"Good to meet you, {name}\" - and then ask your question.\n\n"
    "NOT the bare name with a comma after it. \"{name}, how many people live in "
    "your household?\" is a form calling out a row, not a person saying hello.\n\n"
    "If they gave a full name, use their FIRST NAME ONLY - that is the address "
    "a colleague would use, and reading both names back reads like a record "
    "being checked. \"Thanks, amir khan\" went out live on 2026-09-18 where "
    "\"Thanks, Amir\" was wanted. Never change the SPELLING of what they wrote, "
    "never expand it, and never invent a fuller version.\n\n"
    "This is the first message since we learned their name, and it is the one "
    "place it belongs - do not go on using it in every later message. And never "
    "ask for a name we are already holding."
)


# What a returning client is told, once, at the top of a collection. A module
# constant rather than an inline string so selfcheck_flows.py can assert its
# two halves: that it DOES refer to the last enquiry, and that it does not
# read their file back at them. See the note at the call site.
RETURNING_HIRED_NOTE = (
    "\n\nOur own records show they have hired a helper through us before, so "
    "that is already established and you must never ask it."
)
RETURNING_NOTE = (
    "\n\nThis client has dealt with us before and is back after a break. Open "
    "by welcoming them back, by name if you know it - before anything else, "
    "including your question.\n\n"
    "If their message already says what they want, go straight to it after "
    "the welcome - do not ask whether it is a follow-up. Only if it does not, "
    "and the notes above show a previous enquiry, refer to that enquiry in the "
    "same breath — what it was about, in a few words — and ask whether this is "
    "a follow-up on that or something new. It is the difference between being "
    "remembered and being processed, and they have told us so.\n\n"
    "ONE enquiry, the most recent, and only what it was about. Do not give "
    "them dates, do not tell them how many times they have hired, and do not "
    "list their history back at them — that is reading out their file, which "
    "is a different and much worse thing. If the notes show no previous "
    "enquiry, just welcome them back and ask your question; never invent one."
)


# The minimum basic salary we can place a helper of this nationality at.
#
# The Philippines only, because the Philippines is the only one the agency has
# given us (2026-09-17): "Fresh Filipino helper: minimum basic salary of SGD
# 650/month. Filipino helper with prior experience: basic salary starts from
# SGD 670/month." The knowledge base's own figures for Indonesia and Myanmar
# are the ones that were already there and nobody has confirmed them, so they
# are NOT floors here - this is `FEE_BY_NATIONALITY`'s rule again, one column
# along: what we hold for one nationality is not automatically another's.
#
# 650 and not 670. The floor is what a placement cannot go below, and a fresh
# helper is the cheaper of the two cases; 670 is where an experienced helper
# STARTS, and the agency was explicit that it is not a fixed figure ("with the
# final salary depending on the helper's years of experience and profile"). A
# band anchored on 670 would read as a price for something that is negotiated.
#
# 2026-09-24: the floor now lives in cb_kb_rules (salary_floor), read through
# kb_rules.salary_floor(). Code default: {"PH": 650, "ID": 550, "MM": 500}
# since the fees document of 2026-10-15 (decision C: bands never below the
# basic salary for that nationality).

_BAND_DIGITS = re.compile(r"(\d{3,4})")


def _band_bounds(option: str) -> tuple[int | None, int | None]:
    """The low and high end of a salary band option, in dollars.

    "SGD 500-600" -> (500, 600). "below SGD 500" -> (None, 500). "above SGD
    800" -> (800, None). "not sure yet" -> (None, None), which is not a band at
    all and is therefore never filtered out.
    """
    found = [int(d) for d in _BAND_DIGITS.findall(option)]
    if not found:
        return (None, None)
    low = option.lower()
    if len(found) == 1:
        if "below" in low or "under" in low or "less" in low:
            return (None, found[0])
        if "above" in low or "over" in low or "more" in low:
            return (found[0], None)
        return (found[0], found[0])
    return (min(found), max(found))


def _effective_options(
    field: ticket_service.Field, collected: dict[str, Any]
) -> tuple[str, ...]:
    """The options this question should actually offer, given what we know.

    ONE definition, because the options are read in two places that must agree:
    `_field_guidance` puts them into the question the model is told to ask, and
    `grounded_options` tells `ungrounded_figures` which figures the reply is
    allowed to contain. If those two disagree the bot is instructed to say a
    number and then punished for saying it, which is exactly the defect
    `grounded_options` was added for on 2026-09-09 (D).

    Only `budget` is filtered, and only by the salary floor.

    Live 2026-09-17, circled in the agency's own screenshot: a client who had
    said they wanted a FILIPINO helper was asked "Do you have a monthly salary
    budget in mind, such as SGD 500-600 or SGD 600-700?" Both of those sit at
    or below the S$650 a Filipino helper cannot be placed below, so the
    question invited a budget no placement could be made at - and the client
    would have found that out from a consultant later, having already been
    asked to think in the wrong numbers.

    A band wholly below the floor is dropped. A band that STRADDLES it is
    rewritten to start at the floor rather than dropped, because dropping it
    would leave the cheapest option a long way above the minimum and overstate
    what the client has to spend. "not sure yet" carries no figure and always
    survives.
    """
    options = field.options or ()
    if field.key != "budget" or not options:
        return options

    code = lead_service.nationality_code(
        str(collected.get("nationality") or "")
    ) or lead_service.nationality_code(str(collected.get("preferred_nationality") or ""))
    floor = kb_rules.salary_floor(code)
    if not floor:
        return options

    kept: list[str] = []
    for option in options:
        low, high = _band_bounds(option)
        if low is None and high is None:
            kept.append(option)          # "not sure yet"
        elif high is not None and high <= floor:
            continue                     # wholly below the floor
        elif low is not None and low < floor < (high or floor + 1):
            kept.append(f"SGD {floor}-{high}" if high else option)
        else:
            kept.append(option)
    return tuple(kept)


# Whether the client has already said she must be experienced.
#
# `helper_profile` asks about age and experience; `hire_source` then asks
# whether they are open to a FIRST-TIMER. Asked back to back those two
# contradict each other, and live 2026-09-19 the ticket carried both: "4+
# years experienced" and "first-timer", which a consultant has to ring the
# client to resolve.
#
# Narrow on purpose. "No preference", "any age" and an age-only answer say
# nothing about experience and leave the question exactly as it is - the
# where-she-worked half of it is a real question that nothing else asks.
_STATES_EXPERIENCE = re.compile(
    # "...years OLD" is the other half of the same question and says nothing
    # about experience - without the lookahead, "around 30 to 40 years old"
    # reads as forty years of it and the where-she-worked question disappears.
    r"\b\d+\s*\+?\s*(?:year|yr)s?\b(?!\s*old\b)"
    r"|\bexperienced?\b"
    r"|\bnot\s+a\s+(?:first[\s-]?timer|fresher|fresh)\b"
    r"|\bno\s+(?:first[\s-]?timer|fresher|freshie)\b",
    re.IGNORECASE,
)


def _already_wants_experience(collected: dict[str, Any]) -> bool:
    """Has the client already said the helper must have experience?"""
    value = str((collected or {}).get("helper_profile") or "").strip()
    if not value or value.lower() == ticket_service.UNANSWERED:
        return False
    if _NO_PREFERENCE.match(value):
        return False
    return bool(_STATES_EXPERIENCE.search(value))


def _care_details_already_told(
    service_type: str, collected: dict[str, Any]
) -> list[str]:
    """What the client has already said about who is at home, for `household`.

    Derived from the fields gated on `requirement` - children_detail,
    elderly_detail - rather than from a list of two keys, so a third care
    detail added tomorrow is covered by the same note.
    """
    told = []
    for field in ticket_service.fields_for(service_type):
        if not field.gate or field.gate.field != "requirement":
            continue
        value = str((collected or {}).get(field.key) or "").strip()
        if value and value.lower() != ticket_service.UNANSWERED:
            told.append(f"{field.label}: {value}")
    return told


def _field_guidance(
    service_type: str, collected: dict[str, Any], field: ticket_service.Field
) -> str:
    """What to tell the model about the specific detail it is asking for.

    Two things the field label alone cannot carry: the answers the office
    actually works with, and whether this question changes the subject.

    The options are given as examples to steer the question, never as a list to
    read out. A client asked "1-2, 3-4, 5-6 or 7 or more?" is filling in a form;
    a client asked "how many of you are there at home?" is having a
    conversation, and both produce the same value.
    """
    parts: list[str] = []

    previous_group = ticket_service.preceding_group(service_type, collected, field)
    if field.group and previous_group and field.group != previous_group:
        parts.append(
            f"\n\nYou have finished with {previous_group} and are moving on to "
            f"{field.group}. A handful of words to mark the turn is fine "
            '("got it — and about the home itself,") but it is not required, and it '
            "must never become a formula you use at every change of subject."
        )
    elif field.group and not previous_group:
        parts.append(f"\n\nThis is the first thing you are asking about {field.group}.")

    # The office's own wording for this field. Without it the model sees only
    # the LABEL — "the elderly family member" — and asks the thinnest question
    # that fits it. Live, 2026-09-02 19:00: a field whose written question is
    # "their age, how mobile they are, and any medical conditions" went out as
    # "May I know who the care is for?". "For my grandmother" filled it, the
    # flow moved on, and the medical condition was never asked about at all —
    # which is the complaint the client spent the next four messages making.
    # The label says WHICH field; only the question says what it has to get.
    parts.append(
        f'\n\nThe office asks this as: "{field.question}" Put it in your own words, '
        "but ask for everything that question asks for — if it names three things, a "
        "question that gets one of them is not this question. Never read it out "
        "verbatim like a form."
    )
    # Thomas, 2026-10-15: these are asked as WHICH / WHAT, because a bare "yes"
    # tells us nothing. The e2e replay right after the rewording still came
    # back "Would she need to do any extra duties such as ...?" - the model
    # turning the new question back into the old one - so it is said outright.
    if field.key in ticket_service.NOT_YES_NO_KEYS:
        parts.append(
            "\n\nKeep it a WHICH / WHAT question, as the office wrote it. Do NOT turn "
            "it into a yes-or-no question ('Would she need...?', 'Do you have...?', "
            "'Are you willing...?'): a bare yes tells us nothing."
        )

    # The household question overlaps the two care-detail questions, and a
    # client who has just answered one of those reads it as being asked again.
    # Live, 2026-09-18: "i have 4 childrens and all are under 15" -> "How many
    # people live in your household, and who are they, such as adults, elderly
    # parents or children?" -> "i have 12 peoples in my family 8 are adults and
    # 4 are childrens AS I TOLD THEN WHY ASKED ME AGAIN".
    #
    # They are genuinely different questions - twelve people is not four
    # children, and the count is what sizes the job - so the question stays and
    # only what it asks FOR narrows. It came from the 2026-09-17 fix that added
    # "and who are they": before that it was a bare headcount and could not
    # collide with anything.
    #
    # Derived from the fields that are gated on `requirement`, not from a list
    # of two keys, so a third care detail added tomorrow is covered by the same
    # note instead of reopening the complaint.
    if field.key == "household" and _care_details_already_told(service_type, collected):
        parts.append(
            "\n\nThey have ALREADY told you this much about who is at home - "
            + "; ".join(_care_details_already_told(service_type, collected))
            + ". Do not ask for any of it a second time. Ask only for what is "
            "still missing: how many people live there in total, and who the "
            "OTHERS are. Say in the question itself that you have their earlier "
            "answer, so it reads as building on it rather than starting again - "
            "and do not apologise, because nothing has gone wrong. This OVERRIDES "
            "the instruction above to ask for everything the written question "
            "asks for - the half they have already given is not still to be "
            "asked, and a general rule beating a specific one is how the "
            "languages question kept hiding four of its options (2026-09-07)."
        )

    # ...and the same shape one question along. `helper_profile` asks about her
    # age and experience; `hire_source` then asks whether they are open to a
    # FIRST-TIMER. Live 2026-09-19: "she should be 4+ year experienced" ->
    # "Are you open to a first-timer, or would you prefer someone who has
    # worked in Singapore, worked abroad, or is already here as a transfer
    # helper?" -> "yes i am open for first timer". Both went on the ticket, and
    # a consultant now has to ring the client to find out which they meant.
    #
    # The question is NOT dropped: where her experience was got is a real
    # question and nothing else asks it. Only the half they have already
    # answered goes.
    if field.key == "hire_source" and _already_wants_experience(collected):
        parts.append(
            "\n\nThey have already told you she should be experienced - "
            + str(collected.get("helper_profile") or "").strip()
            + ". Do NOT offer them a first-timer, and do not ask whether they "
            "are open to one: they have just said they are not, and asking "
            "invites an answer that contradicts the one you already hold. Ask "
            "only the half that is still open - WHERE that experience should "
            "have been got: in Singapore, abroad, or as a transfer helper "
            "already here. This OVERRIDES the instruction above to ask for "
            "everything the written question asks for."
        )

    why = _WHY_WE_ASK.get(field.key)
    if why:
        parts.append(
            f"\n\nThis is one of the questions a client can reasonably wonder about, "
            f"so say WHY you are asking before you ask it. The reason is: {why}. "
            "Put that in your own words, in a short clause — not a sentence of its "
            "own, and never the same phrasing you used the last time you explained "
            "yourself. Do not do this on the plain questions; it is for this one "
            "because it would otherwise feel intrusive or arbitrary.\n\n"
            "KEEP IT IN THE REGISTER OF THE OFFICE. This conversation ends in "
            "a Service Agreement, so put the reason ABOVE in your own words "
            "and stay inside it - do not reach for a stock clause, and do not "
            "borrow a reason belonging to a different question. Do NOT "
            "compress it into a throwaway line: 'so there are no surprises "
            "later', 'so nothing catches you out' and anything of that shape "
            "read as casual, and the agency objected to that exact phrasing "
            "on 2026-09-22.\n\n"
            "Explaining yourself is NOT an invitation to give examples. Quote no "
            "figure, no range and no salary while you do it. Live, 2026-09-09: the "
            "reason for the budget question ('so we shortlist helpers whose asking "
            "salary is within their range') led straight to an invented "
            "'$500 to $700', ungrounded_figures binned the whole reply, and the "
            "client got the bare question with no reason attached at all — the "
            "exact opposite of what this note is for."
        )

    options = _effective_options(field, collected)
    if options:
        # A field whose own written question already spells the options out is
        # asking for all of them ON PURPOSE, and the "drop two or three in"
        # rule below silently undoes that. Live, 2026-09-07: `languages` was
        # rewritten on 2026-09-04 precisely because the bot was "hiding four of
        # its options", and it STILL went out as "such as English, Mandarin or
        # Malay?" - because this instruction told it to. Two prompts pulling
        # opposite ways, and the more specific one lost. Where the option set is
        # something a client cannot guess at, naming them all IS the question: a
        # Tamil-speaking household shown three Chinese and Malay options can
        # only conclude we do not place Tamil speakers.
        listed = sum(
            1 for opt in options if opt.lower() in (field.question or "").lower()
        )
        if listed >= 3:
            parts.append(
                "\n\nThe answers the office works with here are: "
                + ", ".join(options)
                + ". The written question above names them deliberately, so name them "
                "all - the client cannot choose an option they were never shown. Keep "
                "it one flowing sentence rather than a numbered menu."
            )
            # ...and whether anything outside the list is an answer at all.
            # For `languages` and `requirement` it plainly is, and saying so is
            # the whole reason this branch exists. For a helper's own country
            # it is not: the three are the only ones we recruit from, so
            # inviting a fourth asks a question whose only possible follow-up
            # is a refusal. Live, 2026-09-11: "the Philippines, Indonesia,
            # Myanmar, or another country?" - the bot offering the answer it
            # would then have to turn down.
            if field.options_are_exhaustive:
                parts.append(
                    " That list is the whole of it - do NOT invite anything "
                    "outside it, do not add 'or another country', 'or "
                    "somewhere else' or 'or another option', and do not hint "
                    "that other answers might work."
                    + (" If she names a country we "
                       "do not recruit from, that is dealt with on the next turn "
                       "- it is not for this question to invite it."
                       if field.key == "nationality" else "")
                )
            elif field.multiple_answers and SHORT_RELIGION_QUESTION and field.key == "helper_religion":
                # Batch E item 11: the invitation was read out as two extra
                # options ("or more than one option, including another religion").
                parts.append(
                    " They may give more than one, or something not on the list, and "
                    "that is accepted - but do NOT read either out as an option (no 'or "
                    "more than one option', no 'including another religion'). Ask it as "
                    "ONE plain question: the written question with a short reason."
                )
            elif field.multiple_answers:
                parts.append(
                    " Make clear they may give more than one, or something not "
                    "on the list."
                )
            else:
                # Open answer space, single answer. Only one of these can be
                # true of one person, so inviting "more than one" reads as a
                # question nobody can answer - but something outside the list
                # still has to be sayable.
                parts.append(
                    " Only one of these can be true at once, so do NOT invite "
                    "more than one - but make clear they may give something "
                    "that is not on the list."
                )
        else:
            parts.append(
                "\n\nThe answers the office works with here are: "
                + ", ".join(options)
                + ". Use them to shape the question - dropping two or three in as "
                "examples is how a person asks it. Never read the whole set out, never "
                "number them, and never present them as a menu to choose from. "
                "Whatever the client answers is their answer, listed or not."
            )

    return "".join(parts)


# Phase 3 Step 6b (2026-10-14): when the client is answering our own question,
# the extraction starts beside the classifier instead of after it. The graph's
# classifier step calls start_speculative_extraction(); the collector takes the
# result only if it was made from exactly the inputs it would use itself (the
# same service, message, history, collected answers and ask counts) and
# otherwise discards it and extracts as before - so a turn that switches
# service, restarts a finished request or uncounts an unsent question never
# uses it. False = the extraction always runs after the classifier.
SPECULATIVE_EXTRACTION = True
_SPECULATIVE: dict[Any, tuple[tuple, "asyncio.Task[dict[str, Any]]"]] = {}


def _extraction_fingerprint(service_type: str, extraction_state: dict, asked: dict) -> tuple:
    return (
        service_type,
        extraction_state.get("incoming_text") or "",
        extraction_state.get("history_text") or "",
        json.dumps(extraction_state.get("collected_info") or {}, sort_keys=True, default=str),
        json.dumps({k: v for k, v in (asked or {}).items()}, sort_keys=True, default=str),
    )


def start_speculative_extraction(state: ConversationState) -> bool:
    """Start this turn's extraction now, if the client is answering the
    question our last message asked within a live collection. Never raises."""
    key = state.get("conversation_id")
    stale = _SPECULATIVE.pop(key, None)
    if stale:
        stale[1].cancel()
    if not SPECULATIVE_EXTRACTION:
        return False
    try:
        service = state.get("collected_service")
        if not service or not ticket_service.fields_for(service):
            return False
        if not guards.answering_our_question(state.get("history_text") or "",
                                             state.get("incoming_text") or ""):
            return False
        extraction_state = {
            **dict(state),
            "collected_info": state.get("collected_info") or {},
            "history_text": _history_since(state.get("history_text") or "",
                                           state.get("collected_since")),
        }
        asked = dict(state.get("asked_field_counts") or {})
        fingerprint = _extraction_fingerprint(service, extraction_state, asked)
        task = asyncio.ensure_future(_extract(extraction_state, service, asked))
        _SPECULATIVE[key] = (fingerprint, task)
        return True
    except Exception:  # noqa: BLE001 - a speculation must never cost a turn
        logger.exception("Could not start the speculative extraction")
        return False


async def _extract_using_speculation(
    state: ConversationState, extraction_state: dict, service_type: str, asked: dict[str, int]
) -> dict[str, Any]:
    entry = _SPECULATIVE.pop(state.get("conversation_id"), None)
    if entry:
        fingerprint, task = entry
        if fingerprint == _extraction_fingerprint(service_type, extraction_state, asked):
            try:
                result = await task
                logger.info("Conversation %s: used the extraction started beside the classifier",
                            state.get("conversation_id"))
                return result
            except Exception:  # noqa: BLE001
                logger.exception("Speculative extraction failed - extracting again")
        else:
            task.cancel()
            logger.info("Conversation %s: speculative extraction discarded (inputs changed)",
                        state.get("conversation_id"))
    return await _extract(extraction_state, service_type, asked)


async def _extract(
    state: ConversationState, service_type: str, asked: dict[str, int]
) -> dict[str, Any]:
    # include_undecided: a gate that has not been decided yet still goes to the
    # extractor. The turn the client says "for my mum, she's 82 and bedridden"
    # is the same turn that opens the eldercare gate, and a field left out of
    # this list on that turn is a question asked about something already
    # answered. Gates that are decided and closed stay out — nobody with no
    # children should have children_detail offered to a model at all.
    fields = ticket_service.applicable_fields(
        service_type, state.get("collected_info") or {}, include_undecided=True
    )
    if not fields:
        return {}

    field_lines = "\n".join(f"- {field.key}: {field.label}" for field in fields)
    when_keys = {field.key for field in fields if _ASKS_WHEN.search(field.question)}
    captured = state.get("collected_info") or {}
    captured_lines = (
        "\n".join(f"- {key}: {value}" for key, value in captured.items() if value) or "(nothing yet)"
    )

    # The client's own words per field, for the details list they confirm.
    want_said = (_confirm.CONFIRM_BEFORE_CLOSE_ENABLED
                 and service_type in _confirm.CONFIRM_SERVICES)
    result = await complete_json(
        EXTRACTION_SYSTEM + (EXTRACTION_ALREADY_GIVEN_NOTE if client_facts.ANSWER_ALREADY_GIVEN else "")
        + (EXTRACTION_SAID_NOTE if want_said else ""),
        EXTRACTION_USER.format(
            fields=field_lines,
            captured=captured_lines,
            history=state.get("history_text") or "(no earlier messages)",
            message=state.get("incoming_text", ""),
        ),
        default={},
    )

    said_raw = result.pop("_said", None) if isinstance(result, dict) else None
    allowed = {field.key for field in fields}
    cleaned: dict[str, Any] = {}
    # What the client has said for this request, for the reason and date checks
    # (OPENING_ANSWERS_KEPT): a reason given in the opening message stands.
    request_words = state.get("incoming_text") or ""
    if OPENING_ANSWERS_KEPT:
        since = _history_since(state.get("history_text") or "", state.get("collected_since"))
        request_words = " ".join([line[len("Client:"):] for line in since.splitlines()
                                  if line.startswith("Client:")] + [request_words])
    for key, value in result.items():
        if key not in allowed:
            continue
        text = str(value).strip()
        if not text or text.lower() in {"unknown", "n/a", "na", "none", "not provided", "null"}:
            continue
        # A question is never a field answer. When the client asks us something
        # ("what's the typical salary?"), the extractor sometimes files it as the
        # very field being asked about — the field then looks answered and the
        # question goes unanswered. Drop it: the ANSWER_THEN_ASK path handles the
        # question, and the field stays open to be asked properly.
        if _VALUE_IS_QUESTION.search(text):
            logger.info(
                "Conversation %s: ignoring '%s' for '%s' — it is a question, not an answer",
                state.get("conversation_id"),
                text[:40],
                key,
            )
            continue
        # "No preference" is only an answer if there was a question. Unasked,
        # it is the model filling in the form on the client's behalf.
        if _NO_PREFERENCE.match(text) and not asked.get(key):
            logger.info(
                "Conversation %s: ignoring '%s' for '%s' — that field was never asked",
                state.get("conversation_id"),
                text[:40],
                key,
            )
            continue
        # Home leave is her trip back to her HOME country, so "Singapore" - where
        # she works - is not an answer we can act on. Live (4551, 2026-10-08)
        # "Vidhi Ji is from Singapore" was filed, and the ticket went to the
        # agent with no embassy to work with. Dropped, and asked again with the
        # reason (SINGAPORE_NOT_HOME_NOTE).
        if service_type == "home_leave" and key == "nationality" and _SINGAPORE.search(text):
            logger.info(
                "Conversation %s: ignoring '%s' for a home leave's nationality - "
                "Singapore is where she works, not her home country",
                state.get("conversation_id"),
                text[:40],
            )
            continue
        # ...and asked is not enough either: the message has to SAY it. Live,
        # conversation 4551, 2026-10-08: asked about rest days, the client
        # answered the budget question before it ("You can find someone between
        # 500 and 700") and the extractor filed rest_day "no preference" as
        # well - so the ticket stated a preference nobody gave and the rest-day
        # question, which he had not understood, was never put again.
        if _NO_PREFERENCE.match(text) and not _SAYS_NO_PREFERENCE.search(
            state.get("incoming_text") or ""
        ):
            logger.info(
                "Conversation %s: ignoring '%s' for '%s' - nothing in the message "
                "says they have no preference",
                state.get("conversation_id"),
                text[:40],
                key,
            )
            continue
        # ...and the same trap on any field of any flow: the words the client
        # opened with are not an answer to a question we have not asked.
        # "i want to do direct hire" filled `helper_transfer_case` with
        # "direct hire" - 4 runs of 4 - so the question that decides the route
        # was never put, and with it the timeline and the notice question.
        # See _restates_the_service.
        if not asked.get(key) and _restates_the_service(text, service_type):
            logger.info(
                "Conversation %s: ignoring '%s' for '%s' - it restates the "
                "service they asked for rather than answering the question",
                state.get("conversation_id"),
                text[:40],
                key,
            )
            continue
        # "I want to hire a helper" is the enquiry, not the answer to what kind
        # of care they need. Taken as one, the question is never asked and sales
        # opens a lead whose requirement reads "hire a helper".
        if key in _CARE_TYPE_FIELDS and not _states_a_care_type(text):
            logger.info(
                "Conversation %s: ignoring '%s' for '%s' — it restates the enquiry "
                "rather than naming a care type",
                state.get("conversation_id"),
                text[:40],
                key,
            )
            continue
        # ...and the same test against what the CLIENT actually wrote. The
        # rule above only inspects the VALUE, so it catches a value that
        # restates the enquiry ("hire a helper") and waves through one the
        # extractor invented out of the same words. Live, 2026-09-07: the
        # opening message was "I want to hire a helper" and nothing else, and
        # `requirement` came back "household chores" - plausible, never said.
        # The field was therefore never asked (the collector opened on question
        # six, "how many people live at home"), and the agent was handed
        # "Care type: household chores" as though the client had stated it.
        # Matching a helper against a requirement nobody gave is worse than
        # having no requirement at all.
        #
        # A volunteered care type still lands: the test is on the client's own
        # words, and "I need someone for my mum who is bedridden" passes it
        # while "looking for a maid" does not. Only applied when the field was
        # never put to them - once asked, their answer is their answer.
        if (
            key in _CARE_TYPE_FIELDS
            and not asked.get(key)
            and not _mentions_care(
                request_words if client_facts.ANSWER_ALREADY_GIVEN else state.get("incoming_text") or "")
        ):
            logger.info(
                "Conversation %s: ignoring '%s' for '%s' - the client's message "
                "named no care type, so the value was inferred rather than given",
                state.get("conversation_id"),
                text[:40],
                key,
            )
            continue
        # ...and once a care type has been GIVEN, an answer to a DIFFERENT
        # question does not silently replace it. The two rules above both
        # run only while the field has never been asked, on the principle
        # that once asked "their answer is their answer" - and this is the
        # case neither of them covers: asked, answered, and then overwritten
        # by a turn that was answering something else.
        #
        # Live 2026-09-19. He answered "childcare". Four questions later,
        # asked how many people live in the household and who they are, he
        # wrote "In my family there are 8 peoples ... and 1 is elderly care"
        # - describing WHO IS AT HOME, which is precisely what that question
        # asks for - and `requirement` was rewritten to "childcare,
        # eldercare". `elderly_detail` opened on it, the one-helper workload
        # warning fired on it (measured: it fires on the rewritten value and
        # does NOT fire on the value he gave), and he had to write "no no i
        # dont want elderly care help service you just ask me that how many
        # peoples are there in you household ... by mistake i wrote the
        # elderly care i am writing elderly person".
        #
        # A real correction still wins, because a correction ASKS for
        # something - "I also need someone for my mother", "she should look
        # after my mum too". It fails towards KEEPING what the client
        # actually told us, which is the right way round: the cost of
        # ignoring a volunteered addition is one question, and the cost of
        # accepting an invented one is a helper matched against a job nobody
        # asked for.
        if (
            key in _CARE_TYPE_FIELDS
            and asked.get(key)
            and str(captured.get(key) or "").strip()
            and not _ASKS_FOR_CARE.search(state.get("incoming_text") or "")
        ):
            logger.info(
                "Conversation %s: keeping '%s' for '%s' - this turn answers a "
                "different question and asks for no change",
                state.get("conversation_id"),
                str(captured.get(key))[:40],
                key,
            )
            continue
        # A question about WHEN is not answered by a sentence about WHERE.
        # See _echoes_another_answer for the live turn: "No she is on Myanmar
        # right Now" filled `helper_availability` with "Myanmar right now",
        # so the start date was never asked for and never reached the ticket.
        #
        # The test is an ECHO rather than "does this state a time", because
        # the value genuinely contains one - "right now" - and it is attached
        # to the country, not to her availability. What actually gives it away
        # is that it repeats an answer we already hold.
        #
        # Only when the field was never put to them. Once asked, their answer
        # is their answer: a client who is asked when she can start and says
        # "she is in Myanmar right now, so as soon as the permit clears" has
        # answered it, and `_unfinished` is what handles a vague one. Same
        # reasoning, same shape and the same "fails towards asking" trade as
        # the care-type rule above (2026-09-16): a volunteered date that is
        # dropped costs one question we were going to ask anyway, and a
        # location filed as a start date costs a consultant the field.
        if (
            key in when_keys
            and not asked.get(key)
            and _echoes_another_answer(text, captured, key)
        ):
            logger.info(
                "Conversation %s: ignoring '%s' for '%s' - it repeats an answer "
                "we already hold rather than stating a time",
                state.get("conversation_id"),
                text[:40],
                key,
            )
            continue
        # "replace her" is the request restated, not a description of the
        # helper they want - and a field that already looks answered is never
        # asked. See _PREFERENCE_FIELDS for the ticket this reached.
        # "I want to lodge a complaint" is the request, not the complaint.
        # Filed as complaint_detail it would close the collection on the
        # opening turn and log a ticket with nothing in it.
        if key == "complaint_detail" and not states_a_complaint(text):
            logger.info(
                "Conversation %s: ignoring '%s' for 'complaint_detail' - it says "
                "there is a complaint, not what it is",
                state.get("conversation_id"),
                text[:40],
            )
            continue
        # Batch E item 1: "go back to her home country for leave" is the
        # request, not the reason for it. See names_a_leave_reason.
        if (
            LEAVE_REASON_ASKED
            and key == "leave_reason"
            and not asked.get(key)
            and not names_a_leave_reason(request_words)
        ):
            logger.info(
                "Conversation %s: ignoring '%s' for 'leave_reason' - the client's "
                "message gave no reason, so the value was inferred",
                state.get("conversation_id"),
                text[:40],
            )
            continue
        # Batch E item 5: "still in the Philippines" is where she is, not
        # when she can start. See DIRECT_HIRE_TIMELINE_MISMATCH.
        if (
            DIRECT_HIRE_TIMELINE_MISMATCH
            and key == "helper_availability"
            and not asked.get(key)
            and not states_a_time(
                request_words if client_facts.ANSWER_ALREADY_GIVEN else state.get("incoming_text") or "")
        ):
            logger.info(
                "Conversation %s: ignoring '%s' for 'helper_availability' - the "
                "client's message gave no time, so the value was inferred",
                state.get("conversation_id"),
                text[:40],
            )
            continue
        # Batch E item 3: "urgently" is not a travel date. See states_a_date.
        if (
            LEAVE_DATES_ASKED
            and key == "leave_dates"
            and not asked.get(key)
            and not states_a_date(request_words)
        ):
            logger.info(
                "Conversation %s: ignoring '%s' for 'leave_dates' - the client's "
                "message gave no date, so the value was inferred",
                state.get("conversation_id"),
                text[:40],
            )
            continue
        if key in _PREFERENCE_FIELDS and not _states_a_preference(text):
            logger.info(
                "Conversation %s: ignoring '%s' for '%s' - it restates the request "
                "rather than describing the helper they want",
                state.get("conversation_id"),
                text[:40],
                key,
            )
            continue
        # ...and the other half of the same trap, on the MESSAGE rather than on
        # the value. See _DESCRIBES_A_HELPER: "as soon as possible after she
        # leaves" is an answer to the TIMELINE question, and filing it here
        # completed the collection one question early and built the closing
        # briefing on the wrong records.
        # `replacement_preferences` only, NOT the whole of _PREFERENCE_FIELDS:
        # this half asks whether the message describes the HELPER they want,
        # and a reason for the replacement ("she is not doing the work
        # properly") describes no helper at all.
        if (
            key == "replacement_preferences"
            and not asked.get(key)
            and not _describes_a_helper(
                request_words if client_facts.ANSWER_ALREADY_GIVEN else state.get("incoming_text") or "")
        ):
            logger.info(
                "Conversation %s: ignoring '%s' for '%s' - the client's message "
                "described no helper, so the value was inferred rather than given",
                state.get("conversation_id"),
                text[:40],
                key,
            )
            continue
        # An address with no '@' is not one. The client saying "no email" was
        # being recorded as "no preference", which reads on the ticket as though
        # they gave one. Dropping it lets the max_asks rule record it honestly
        # as 'not provided'.
        if key == "email" and "@" not in text:
            logger.info(
                "Conversation %s: ignoring '%s' for 'email' — not an address",
                state.get("conversation_id"),
                text[:40],
            )
            continue
        # Batch F item 1: "immediately" stays "immediately".
        if CLIENT_TIMING_WORDS and key in when_keys:
            said = timing_in_client_words(text, state.get("incoming_text") or "")
            if said != text:
                logger.info(
                    "Conversation %s: filing '%s' as '%s' for '%s' - the client gave no timeframe",
                    state.get("conversation_id"),
                    text[:40],
                    said,
                    key,
                )
                text = said
        # 16 Dec 2026 (ALL_AT_ONCE_FIX): a bedroom or bathroom count the client
        # never gave is not filed. Live (3766): "HDB 4 room 2 bathrooms" came
        # back "2 bedrooms, 2 bathrooms".
        if ALL_AT_ONCE_FIX_ENABLED and key == "home_size":
            kept = stated_counts_only(text, request_words)
            if kept != text:
                logger.info("Conversation %s: '%s' for 'home_size' kept as '%s' - the client "
                            "gave no such count", state.get("conversation_id"), text[:40], kept[:40])
                if not kept:
                    continue
                text = kept
        cleaned[key] = redact_nric(text, context=f"captured:{key}")[:300]
    if want_said:
        # Only words in THIS message: a quote from an earlier one may describe
        # a value the client has since changed.
        quotes = client_quotes(said_raw, cleaned, state.get("incoming_text") or "")
        if quotes:
            cleaned[SAID_KEY] = quotes
    return cleaned


# 16 Dec 2026 (CONFIRM_BEFORE_CLOSE): the client's own words, field by field,
# carried out of the extraction under this key and stored as said_info.
SAID_KEY = "_said"
# COUNT_PARSE: an answer about the children that can be read two ways, this turn.
_UNCLEAR_CHILDREN: contextvars.ContextVar[str] = contextvars.ContextVar("unclear_children", default="")
_SAID_THIS_TURN: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "said_this_turn", default=None)


def _norm_words(text: str) -> str:
    return re.sub(r"[^\w$]+", " ", (text or "").lower()).strip()


def client_quotes(raw: Any, cleaned: dict[str, Any], client_text: str) -> dict[str, dict[str, str]]:
    """{key: {"value", "said"}} for each field filed this turn whose quote is
    really in the client's own messages. A quote that is not there (rephrased,
    translated, invented) is dropped, and the list then shows the value."""
    if not isinstance(raw, dict):
        return {}
    haystack = f" {_norm_words(client_text)} "
    out: dict[str, dict[str, str]] = {}
    for key, quote in raw.items():
        if key not in cleaned or not isinstance(quote, str):
            continue
        quote = re.sub(r"\s+", " ", quote).strip(" ,.;:")
        norm = _norm_words(quote)
        if not norm or len(quote) > 160 or f" {norm} " not in haystack:
            continue
        out[key] = {"value": str(cleaned[key]), "said": quote}
    return out


_COUNT = r"(\d+|one|two|three|four|five|six|seven|eight|nine|ten)"
_COUNT_NOUNS = {
    "bedroom": r"bed(?:room)?s?|br|bdr|bedrm",
    "bathroom": r"bath(?:room)?s?|toilets?|washrooms?|wc|baths",
}


_NUMBER_WORDS = {w: str(i) for i, w in enumerate(
    "zero one two three four five six seven eight nine ten".split())}


def _digits(text: str) -> str:
    return re.sub(r"\b(" + "|".join(_NUMBER_WORDS) + r")\b",
                  lambda m: _NUMBER_WORDS[m.group(1)], text)


def stated_counts_only(value: str, client_text: str) -> str:
    """The value without any 'N bedrooms' / 'N bathrooms' part the client did
    not state themselves (the number beside that noun, either order)."""
    parts = [p.strip() for p in re.split(r",|;|\band\b|&|/", value) if p.strip()]
    text = _digits((client_text or "").lower())
    kept = []
    for part in parts:
        low = _digits(part.lower())
        bad = False
        for nouns in _COUNT_NOUNS.values():
            m = re.search(rf"\b{_COUNT}\s*(?:{nouns})\b", low)
            if not m:
                continue
            n = re.escape(m.group(1))
            said = re.search(rf"\b{n}\s*-?\s*(?:{nouns})\b|\b(?:{nouns})\s*[:=-]?\s*{n}\b", text)
            if not said:
                bad = True
        if not bad:
            kept.append(part)
    if len(kept) == len(parts):
        return value
    return ", ".join(kept)


async def _open_lead_early(
    state: ConversationState, service_type: str | None, collected: dict[str, Any]
) -> dict[str, Any]:
    """Create the lead as soon as the client has given a usable name.

    Returns the state keys to carry, or {} when there is nothing to open —
    the service raises no lead, we have no name yet, or this number already
    has a row (§1B: one phone, one lead, ever).
    """
    if state.get("created_lead_id") or state.get("matched_lead_id"):
        return {}

    kind = lead_service.kind_for(service_type, effective_contact_type(state))
    if not kind or not lead_service.has_real_name(collected):
        return {}

    # No summary yet — it costs an LLM call and the requirements it would
    # summarise have not been asked for. It is written on the update instead.
    lead = await lead_service.create_if_absent(
        kind=kind,
        name=lead_service.best_name(state.get("customer_name"), collected),
        phone=state.get("phone") or "",
        collected=collected,
        service_type=service_type,
    )
    if not lead:
        return {}

    if lead.get("lead_existed"):
        # Someone else's row, or one from a previous enquiry. §1B says leave it
        # alone, so it is recorded as matched rather than created.
        logger.info(
            "Conversation %s: %s already has lead %s — not opening another",
            state.get("conversation_id"),
            state.get("phone"),
            lead.get("lead_number"),
        )
        return {
            "matched_lead_id": lead.get("id"),
            "matched_lead_number": lead.get("lead_number"),
            "lead_kind": kind,
        }

    logger.info(
        "Conversation %s: opened %s lead %s on the client's name, before the rest "
        "of the questions",
        state.get("conversation_id"),
        kind,
        lead.get("lead_number"),
    )
    return {
        "created_lead_id": lead.get("id"),
        "created_lead_number": lead.get("lead_number"),
        # created_lead_kind, not lead_kind: the webhook rewrites lead_kind from
        # the per-turn matched-lead lookup, which finds nothing on the very
        # conversation that just opened one. See ConversationState.
        "created_lead_kind": kind,
        "lead_kind": kind,
    }


# Services whose `nationality` field is ONE HELPER's nationality - the passport
# being renewed, the embassy she flies home through - not the nationality a
# client is looking for. It stays portable everywhere else (2026-09-02: a hiring
# client who said "Filipino" must not be asked it again for a salary question),
# but never across a switch into or out of one of these, because the next
# request can be about a different helper.
#
# Live, conversation 3766, 2026-10-08: a passport renewal for "thrity degree"
# (Indonesian), then "i want to know about home leave service because my helper
# want to home". `nationality` carried over, so the home leave was quoted on the
# Indonesian route - $250, about 2 weeks, copies only - for a helper named Yoyo
# whose nationality nobody had asked. A Filipino helper's is $420, about 4
# weeks, and her ORIGINAL passport. Asking costs one question; guessing quotes
# the wrong price, the wrong date and the wrong documents.
_HELPER_SPECIFIC_NATIONALITY = frozenset({"passport_renewal", "home_leave"})


# The overview turn replaces the route notes (they forbid quoting a timeline the
# overview must give), so it carries the route rule in its own words. Live,
# conversation 3766, 2026-10-08: with the nationality correctly unknown and
# both the Filipino and Indonesian rows retrieved, the home-leave overview
# still answered "For an Indonesian helper ... $250" - the Indonesian
# passport renewal for ANOTHER helper was a few messages up.
OVERVIEW_ROUTE_NOTE = (
    f"{chr(10)}{chr(10)}This service differs by the helper's nationality - the documents, the "
    "lead time and the fee - and you have not been told THIS helper's "
    "nationality. A nationality mentioned earlier in the conversation may be "
    "about a different helper: do not use it. Give each route the records "
    "describe, each labelled with its nationality, or only what is true for "
    "all of them - never one route as though it were hers. Then ask which "
    "country she is from."
)


# Services about a helper the client ALREADY employs, where a helper we know
# them to have is offered for confirmation instead of asking her name. Agency,
# 2026-10-08: "it should firstly check that the employer have the helper
# before, then bot should confirm by asking by name - you want home leave
# service for this employee or someone else". Not direct_hiring (her name
# there is a NEW helper they have chosen) and not new_hiring or a candidate
# flow (no existing helper at all).
HELPER_CONFIRM_SERVICES = frozenset(
    {"home_leave", "passport_renewal", "renewal", "replacement", "insurance", "transfer_employer"}
)

# "Welcome back" after a real break only (agency's choice, 2026-10-08): ten
# minutes into a conversation it reads as though we lost track of them.
WELCOME_BACK_AFTER_HOURS = 6

_AFFIRMS_HELPER = re.compile(
    r"^\W*(?:yes|yeah|yep|yup|ya|yah|correct|right|that'?s\s+right|exactly|same|"
    r"same\s+one|that\s+one|her|for\s+her|it\s+is|it'?s\s+her)\b[\w\s,.!']*$",
    re.IGNORECASE,
)
_DENIES_HELPER = re.compile(
    r"\b(?:no|not|nope|another|other|different|someone\s+else|new)\b", re.IGNORECASE
)


# How the service is named inside the confirmation question ("Is this home
# leave for Yoyo?"). SERVICE_LABELS is written about the client in the third
# person ("home leave for their helper") and reads wrongly said TO them.
_CONFIRM_LABELS = {
    "home_leave": "home leave",
    "passport_renewal": "passport renewal",
    "renewal": "work permit renewal",
    "replacement": "replacement",
    "insurance": "insurance",
    "transfer_employer": "transfer",
}


# Step 2b (2026-10-13): a helper the client already named in THIS conversation
# is offered for confirmation too, not asked for again. Live, conversation
# 3766: the renewal had collected "devi lal singh growwstacks", a new
# home-leave intake started, and its first question was "May I know your
# helper's name?" - a service switch drops helper_name (it is not portable,
# rightly: the new service may be for another helper), and known_helpers was
# empty because the webhook reads ticket helpers only for a known employer.
# Kept in state.helpers_named, never filled in silently. False = only
# known_helpers, as before.
REMEMBER_NAMED_HELPERS = True

# Phase 3 Step 5 item 11 (2026-10-13): the known helper is named once, inside
# the confirmation question, never stated and then asked about. The note says
# so and guards.one_mention_of_known_helper drops any other sentence naming
# her. False = the Step 4b note, unguarded.
ASK_ONCE_ABOUT_KNOWN_HELPER = True

# Step 2c: a briefing that falls due on THIS turn's answers fetches its own
# records, because the retriever searched before those answers were extracted
# (rag_retriever.briefing_records). False = the briefing uses whatever the
# turn retrieved, as before.
BRIEFING_FETCHES_ITS_OWN_RECORDS = True


def known_helpers_for(state: ConversationState, service_type: str | None) -> list[dict[str, Any]]:
    """The helpers to offer on this service, or none."""
    if service_type not in HELPER_CONFIRM_SERVICES:
        return []
    helpers = [h for h in (state.get("known_helpers") or []) if str(h.get("helper_name") or "").strip()]
    # Dec 2026 FIX 2: "Another Helper" filed as a name was offered back as one -
    # "Is this replacement for Another Helper, or for another helper?".
    if _send_back.SEND_BACK_INTENT_ENABLED:
        helpers = [h for h in helpers if not _names.is_helper_descriptor(h.get("helper_name"))]
    if REMEMBER_NAMED_HELPERS:
        held = {h["helper_name"].strip().lower() for h in helpers}
        # helpers_named is written after a turn; on the turn that switches,
        # the name is still in the old collection, so it is read there too.
        for name in [*(state.get("helpers_named") or []), *helpers_named_in(state, {})]:
            if _send_back.SEND_BACK_INTENT_ENABLED and _names.is_helper_descriptor(name):
                continue
            if str(name or "").strip() and name.strip().lower() not in held:
                helpers.append({"helper_name": name.strip()})
                held.add(name.strip().lower())
    return helpers[:3]


def helpers_named_in(state: ConversationState, result: dict[str, Any]) -> list[str]:
    """The helper named in this conversation's collection, before and after
    this turn - never the client's own name (a helper renewing her own
    passport or taking her own home leave fills helper_name from it)."""
    if not REMEMBER_NAMED_HELPERS or effective_contact_type(state) == "candidate":
        return []
    names: list[str] = []
    for collected in (state.get("collected_info") or {}, result.get("collected_info") or {}):
        name = str(collected.get("helper_name") or "").strip()
        own = str(collected.get("full_name") or "").strip()
        if (
            name
            and name.lower() not in {"not provided", ticket_service.UNANSWERED.lower()}
            and name.lower() != own.lower()
            and collected.get("requested_by") != "helper"
            and name not in names
        ):
            names.append(name[:300])
    return names


def confirmed_helper(
    state: ConversationState,
    service_type: str | None,
    previous: dict[str, Any],
    asked: dict[str, int],
    extracted: dict[str, Any],
) -> dict[str, Any] | None:
    """The known helper the client has just confirmed, if they have.

    Only after we offered (helper_name asked once, with helpers to offer).
    A known name written in the reply wins; then the extractor's value if it
    IS a known name; then a bare yes - only when exactly one was offered, or
    "yes" would be a guess between them. Anything with a no/another in it is
    not a confirmation, so "no, another helper" asks her name next.
    """
    helpers = known_helpers_for(state, service_type)
    if not helpers or str(previous.get("helper_name") or "").strip() or not asked.get("helper_name"):
        return None
    text = (state.get("incoming_text") or "").strip()
    lowered = text.lower()
    for helper in helpers:
        name = helper["helper_name"].strip().lower()
        if re.search(rf"(?<!\w){re.escape(name)}(?!\w)", lowered):
            return helper
    value = str(extracted.get("helper_name") or "").strip().lower()
    for helper in helpers:
        if value and value == helper["helper_name"].strip().lower():
            return helper
    # They named somebody we do not know: that is the "another helper" answer,
    # however it is phrased ("it is for maria" must not confirm Yoyo).
    if value and not _BARE_YES_NO.match(value):
        return None
    if len(helpers) == 1 and _AFFIRMS_HELPER.match(text) and not _DENIES_HELPER.search(text):
        return helpers[0]
    return None


def helper_confirm_note(helpers: list[dict[str, Any]], service_label: str) -> str:
    names = [h["helper_name"].strip() for h in helpers]
    listed = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " or " + names[-1]
    return (
        f"\n\nDo NOT ask for the helper's name. We already know this client's helper"
        f"{'' if len(names) == 1 else 's'}: {listed}. Confirm instead - ask whether this "
        f"{service_label} is for {listed}, or for another helper (for example: "
        f'"Is this {service_label} for {names[0]}, or for another helper?"). Write the '
        "name exactly as given. The question MUST end by offering another helper - "
        "never offer only the names we know, because a client asking about a "
        "different or new helper has to be able to say so. If they say it is for "
        "someone else, the next message asks her name."
        + (
            " Name her ONLY inside this one question, and ask it once: do not "
            "mention her anywhere else in the message - no \"we have her details "
            "on record\", no welcome back that names her, nothing about her "
            "before or after the question."
            if ASK_ONCE_ABOUT_KNOWN_HELPER
            else ""
        )
    )


# Batch G (2026-10-15), each False for the Step 6 behaviour:
# G3 - "welcome back" only when the gap is MORE than 6 hours (it was >=).
# Reverted by the client's decision F (fees document, 2026-10-15): a break of
# 6 hours OR MORE. Kept as a switch; True = the Batch G "> 6" reading.
STRICTLY_AFTER_BREAK = False
# G7 - a helper on our candidates file is welcomed back like an employer.
CANDIDATE_WELCOME_BACK = True
# G5 - a helper on our file is asked "Am I speaking with <name>?" instead of
# for her name; a yes files that name, a no asks her name. This updates the
# 2026-09-10 decision to always ask a candidate her name (CLAUDE.md 9.42).
CONFIRM_CANDIDATE_NAME = True
# G6 - once she has confirmed, her country on file is filed, not asked.
CANDIDATE_COUNTRY_ON_FILE = True
# G2 - the welcome back and a known-helper (or candidate-name) confirmation
# come first; the Step 6c question-style offer waits for the following turn,
# and is made there only if 4+ questions are still outstanding.
WELCOME_BEFORE_STYLE_OFFER = True
STYLE_OFFER_AFTER_WELCOME_MIN_MISSING = 4


def existing_client(state: ConversationState) -> bool:
    """Someone we have dealt with before: on our file, placed with, an
    earlier lead, an earlier ticket, or a helper we know they have - or, for a
    helper, her own row on our candidates file."""
    return bool(
        str(state.get("record_name") or "").strip()
        or _prior_hires(state)
        or isinstance(state.get("matched_lead"), dict)
        or state.get("recent_tickets")
        or state.get("known_helpers")
        or (CANDIDATE_WELCOME_BACK and (
            state.get("matched_candidate_id") or candidate_record_name(state)
        ))
    )


def after_a_break(state: ConversationState) -> bool:
    hours = state.get("hours_since_last_message")
    try:
        if hours is None:
            return False
        if STRICTLY_AFTER_BREAK:
            return float(hours) > WELCOME_BACK_AFTER_HOURS
        return float(hours) >= WELCOME_BACK_AFTER_HOURS
    except (TypeError, ValueError):
        return False


def candidate_record_name(state: ConversationState) -> str:
    """Her name on our candidates file, or ''."""
    record = state.get("candidate_record")
    if not isinstance(record, dict):
        return ""
    return str(record.get("full_name") or "").strip()[:300]


def candidate_on_file(state: ConversationState, service_type: str | None) -> dict[str, Any]:
    """The candidates row behind this number, on a candidate flow only."""
    if not CONFIRM_CANDIDATE_NAME or service_type not in lead_service.CANDIDATE_LEAD_SERVICES:
        return {}
    if not candidate_record_name(state):
        return {}
    return dict(state.get("candidate_record") or {})


# "yes", "ya", "iya", "opo", "betul", "that's me", "speaking" - and nothing
# that denies it. A name of her own is not a yes: "no, I am Ana" files Ana.
_AFFIRMS_CANDIDATE = re.compile(
    r"^\W*(?:yes|yeah|yep|yup|ya|yah|yess+|iya|ia|opo|oo|betul|benar|correct|right|"
    r"that'?s\s+(?:me|right|correct)|it'?s\s+me|this\s+is\s+(?:me|her)|me|speaking|"
    r"i\s+am|i'?m\s+her|haan|ha\s+ji|ji|sure)\b[\w\s,.!']*$",
    re.IGNORECASE,
)


def asked_candidate_name(state: ConversationState, record: dict[str, Any],
                         asked: dict[str, int]) -> bool:
    """Our last message asked her to confirm the name on file."""
    name = str(record.get("full_name") or "").strip().lower()
    last = (last_bot_line(state.get("history_text", "")) or "").lower()
    return bool(name and asked.get("full_name") and name in last)


def candidate_confirmed(state: ConversationState, record: dict[str, Any],
                        asked: dict[str, int], previous: dict[str, Any]) -> bool:
    """She has just said yes to "Am I speaking with <name>?"."""
    if str(previous.get("full_name") or "").strip() or not asked_candidate_name(state, record, asked):
        return False
    text = (state.get("incoming_text") or "").strip()
    return bool(_AFFIRMS_CANDIDATE.match(text)) and not _DENIES_HELPER.search(text)


def candidate_name_note(name: str) -> str:
    return (
        f"\n\nDo NOT ask for her name. Our records have a helper on this number named "
        f"{name}. Confirm it instead, once - ask whether you are speaking with her, "
        f'for example: "Am I speaking with {name}?". Write the name exactly as given, '
        "and say nothing else from her file. If she says it is not her, the next "
        "message asks her name."
    )


def _known_from_calls(state: ConversationState, service_type: str | None) -> dict[str, str]:
    """Facts from a phone call this service may use.

    A client-level fact goes anywhere; a fact about one request only into that
    request, so one helper's details never become another's (the same reason
    nationality_carries exists). A helper's own name is not an employer's.
    """
    known: dict[str, str] = {}
    for key, fact in call_context.facts_by_key(state.get("call_context")).items():
        service, value = fact.get("service"), str(fact.get("value") or "").strip()
        same_request = service in (None, service_type) or {service, service_type} <= _HIRING_SIBLINGS
        if key == "full_name" and fact.get("customer_role") == "helper" and not same_request:
            continue
        keys = {key} | call_context.aliases_of(key)
        if keys & {"nationality", "preferred_nationality", "helper_nationality"}:
            if not same_request and not nationality_carries(service, service_type):
                continue
        elif key not in _PORTABLE_ACROSS_SERVICES and not same_request:
            continue
        for name in keys:
            known.setdefault(name, value)
    return known


# False = a reply that answers nothing is asked the same question again.
NO_QUESTION_TWICE = True
# 2026-11-04: False = a job seeker's registration inherits the employer enquiry's answers.
JOB_SEEKER_KEEPS_NAME_ONLY = True
NOT_AN_ANSWER_NOTE = (
    "\n\nTheir message does not answer your last question. Respond to what they actually "
    "said first, in one short sentence. Do not ask your last question again in any form."
)


def nationality_carries(old_service: str | None, new_service: str | None) -> bool:
    """Whether the `nationality` collected under old_service still holds under
    new_service. One rule, read by the collector's switch reset AND by
    rag_retriever, which runs BEFORE the reset: replayed, the home-leave
    overview was still searched and written on the Indonesian route although
    the collector had correctly dropped the nationality a node later."""
    if not old_service or not new_service or old_service == new_service:
        return True
    # "Fees for a Filipino helper" is what an employer's enquiry asked about, and
    # she has said she is looking for work: it is not the country she is from.
    if (
        JOB_SEEKER_KEEPS_NAME_ONLY
        and new_service == ticket_service.CANDIDATE_HIRING
        and old_service != ticket_service.CANDIDATE_REGISTRATION
    ):
        return False
    return not ({old_service, new_service} & _HELPER_SPECIFIC_NATIONALITY)


def _history_since(history: str, marker: str | None) -> str:
    """The transcript from the client's message that started this request on.

    Live, the same conversation: the extractor was handed the whole history on
    the turn after the switch, which still held "my helper name is thrity
    degree" from the passport renewal, and filed THAT as the home-leave helper's
    name when the client answered "yoyo". The switch turn itself was already
    given no history (case_id="Mui Hui", above); this is the same rule for every
    turn after it. A marker not found - redacted, or scrolled out of the
    window - means the old request is out of view anyway, so the whole history
    is returned.
    """
    if not history or not marker:
        return history or ""
    lines = history.splitlines()
    target = f"Client: {marker}".strip()
    for i in range(len(lines) - 1, -1, -1):
        if lines[i].strip() == target:
            return "\n".join(lines[i:])
    return history


def _first_line(text: str | None) -> str:
    return next((ln.strip() for ln in (text or "").splitlines() if ln.strip()), "")


def _was_delivered(question: str, history: str) -> bool:
    """Whether a reply we wrote reached the client: it is in the transcript."""
    first = " ".join(_first_line(question).split())[:60]
    return not first or first in " ".join((history or "").split())


def _undelivered_question(state: ConversationState, switched: bool) -> str | None:
    """The field whose question was asked last turn and never SENT.

    Live, conversation 3766, 2026-10-08: the reason-for-leave question was
    written while the client was still typing ("from indonasia", then "sorry
    from myanmar"). The webhook HOLDS such a reply so the next pass answers
    both messages at once - so it was never sent - but the ask had already
    been counted. leave_reason is asked once, so the next turn filed it as
    "not provided" and closed the request without the client ever seeing the
    question. A question that is not in the transcript was not asked.
    """
    last = state.get("last_question")
    if switched or not isinstance(last, dict):
        return None
    key = str(last.get("key") or "")
    if not key or not (state.get("asked_field_counts") or {}).get(key):
        return None
    if _was_delivered(str(last.get("text") or ""), state.get("history_text") or ""):
        return None
    return key


async def info_collector(state: ConversationState) -> dict[str, Any]:
    overview = client_facts.KB_GAP_NOT_FOR_SERVICES and enquiry_overview_due(state)
    said_token = _SAID_THIS_TURN.set({})
    _UNCLEAR_CHILDREN.set("")
    try:
        result = await _info_collector(state)
        said = _SAID_THIS_TURN.get() or {}
    finally:
        _SAID_THIS_TURN.reset(said_token)
    if said:
        result = {**result, "said_info": said}
    if overview and result.get("collected_service"):
        result = {**result, "flagged_once": [
            *(result.get("flagged_once") or []), f"overview:{result['collected_service']}"]}
    written = result.get("reply")
    if client_facts.COUNT_PARSE and result.get("reply") and not result.get("reply_is_fixed"):
        filed = {**(state.get("collected_info") or {}), **(result.get("collected_info") or {})}
        result["reply"] = client_facts.with_right_child_count(result["reply"], filed.get("children_detail"))
        unclear = _UNCLEAR_CHILDREN.get()
        if unclear and not result.get("info_complete"):
            result["reply"] = f"{client_facts.ambiguous_children_line(unclear)}\n\n{result['reply']}"
    named = helpers_named_in(state, result)
    if named:
        result["helpers_named"] = named
    # Dec 2026 FIX 3: a question asked twice with no answer that fits is not
    # asked a third time - it is offered to the team and the flow moves on.
    pending = (state.get("last_question") or {}).get("key") if isinstance(
        state.get("last_question"), dict) else None
    passed = bool(
        _corrections.CORRECTION_GUARD_ENABLED and pending
        and int((state.get("asked_field_counts") or {}).get(pending, 0) or 0) >= 2
        and (result.get("collected_info") or {}).get(pending) == UNANSWERED
        and not str((state.get("collected_info") or {}).get(pending) or "").strip()
        and not (result.get("collected_info") or {}).get(RESET_KEY)
    )
    # A confirmation turn (CONFIRM_BEFORE_CLOSE) is the details list as written;
    # a question passed to the team goes on its own line above it.
    if isinstance(result.get("last_question"), dict) and result["last_question"].get("confirm"):
        if passed and (result.get("reply") or "").strip():
            result["reply"] = f"{_corrections.PASS_TO_TEAM}\n\n{result['reply']}"
            result["last_question"] = {**result["last_question"], "text": result["reply"]}
        return result
    if passed and (result.get("reply") or "").strip():
        # Live, 16 Dec 2026: the line came in front of the model's whole reply,
        # which went on to explain the question being dropped. Now the line and
        # the next question only; the model's reply where there is no next
        # question (the collection is complete).
        nxt = _next_question_text(state, result)
        result["reply"] = (f"{_corrections.PASS_TO_TEAM} {nxt}" if nxt
                           else f"{_corrections.PASS_TO_TEAM} {result['reply'].lstrip()}")
    # Dec 2026 FIX 2: sending her home - fixed wording, the KB's own process.
    if _send_back.SEND_BACK_INTENT_ENABLED and result.get("collected_service") == _send_back.SEND_BACK:
        result["reply"] = await _send_back_reply(state, result, passed)
    # Dec 2026 FIX 1: the household question goes out in Thomas's words, not
    # the model's paraphrase of them (live: "...your household, including
    # adults, elderly parents and children?"). First ask only - a second ask
    # may rephrase (FIX 3) - and never over the "Besides your..." follow-up.
    result["reply"] = household_in_approved_words(state, result)
    # The delivery check reads last_question.text against the transcript, so
    # it must hold what was actually sent - a rewritten opening otherwise reads
    # as "never sent" next turn and the ask is uncounted (found 2026-12-15: the
    # send-back name question went out three times because of it).
    last = result.get("last_question")
    if (result.get("reply") != written and isinstance(last, dict)
            and (_corrections.CORRECTION_GUARD_ENABLED or _send_back.SEND_BACK_INTENT_ENABLED)):
        result["last_question"] = {**last, "text": result.get("reply") or ""}
    return result


def _next_question_text(state: ConversationState, result: dict[str, Any]) -> str | None:
    """The written question for the field this turn asks next (its pair partner
    joined), or None when nothing is asked next."""
    last = result.get("last_question")
    if not isinstance(last, dict) or not last.get("key") or last.get("lines") or result.get("info_complete"):
        return None
    service = result.get("collected_service") or result.get("service_type") or state.get("service_type")
    fields = {f.key: f for f in ticket_service.fields_for(service)}
    field = fields.get(last["key"])
    if field is None:
        return None
    question = field.question
    if field.key == "household":
        missing = [fields[k] for k in (result.get("missing_field_keys") or []) if k in fields]
        question = household_follow_up(state, missing) or question
    partner = fields.get(last.get("partner") or "")
    return f"{question} {partner.question}" if partner else question


_HOUSEHOLD_ASK = re.compile(r"[^.?!\n]*\bhousehold\b[^.?!\n]*\?")


def household_in_approved_words(state: ConversationState, result: dict[str, Any]) -> str:
    """The reply with its household question in the approved wording."""
    reply = result.get("reply") or ""
    last = result.get("last_question") if isinstance(result.get("last_question"), dict) else {}
    if (not ticket_service.HOUSEHOLD_Q_V2_ENABLED or last.get("key") != "household"
            or last.get("lines") or not reply or ticket_service.HOUSEHOLD_QUESTION in reply
            or re.search(r"\bbesides\b", reply, re.I)
            or int((state.get("asked_field_counts") or {}).get("household", 0) or 0) >= 1):
        return reply
    matches = list(_HOUSEHOLD_ASK.finditer(reply))
    if not matches:
        return reply
    m = matches[-1]
    return (reply[:m.start()].rstrip() + " " + ticket_service.HOUSEHOLD_QUESTION + reply[m.end():]).strip()


async def _send_back_reply(state: ConversationState, result: dict[str, Any], passed: Any) -> str:
    """The reply on a send-back turn: acknowledged and the knowledge base's
    process on the first, then the essentials one at a time, then one
    closing line (the reference is added after it by handover_executor)."""
    if result.get("info_complete"):
        return _send_back.CLOSING
    key = (result.get("last_question") or {}).get("key") if isinstance(
        result.get("last_question"), dict) else None
    field = next((f for f in ticket_service.fields_for(_send_back.SEND_BACK) if f.key == key), None)
    question = field.question if field else (result.get("reply") or "")
    # The same question again, unanswered: in other words (live, 16 Dec 2026).
    if (field and not passed and key == (state.get("last_question") or {}).get("key")
            and int((state.get("asked_field_counts") or {}).get(key, 0) or 0) >= 1):
        question = _send_back.REASK.get(key, question)
    collected = {**(state.get("collected_info") or {}), **(result.get("collected_info") or {})}
    who = _send_back.who(collected.get("helper_name"))
    first_turn = state.get("collected_service") != _send_back.SEND_BACK
    lead = ""
    if passed:
        lead = _corrections.PASS_TO_TEAM
    elif first_turn:
        lead = _send_back.OPENING.format(who=who)
        # Her first message in the conversation introduces her (live, 16 Dec
        # 2026: the send-back opening went out without it).
        if not claire_has_spoken(state.get("history_text") or ""):
            lead = f"{_send_back.INTRO} {lead}"
        process = await _send_back.process_record()
        if process:
            # The process as a numbered list under its own heading, the
            # question alone on the last line (16 Dec 2026).
            lead += f"\n\n{_send_back.process_block(process)}"
    elif _send_back.request_kind(state.get("incoming_text") or "") in {"send_back", "no_new"}:
        restated = _send_back.RESTATED.format(who=who)
        # Said once already in our last line: not the same sentence twice.
        lead = "Understood." if restated in (last_bot_line(state.get("history_text") or "") or "") else restated
    else:
        lead = "Got it."
    return f"{lead}\n\n{question}" if lead and len(lead) > 12 else f"{lead} {question}".strip()


BIODATA_LINE = "Our team will share suitable helper biodatas with you."


def with_biodata_line(reply: str) -> str:
    """The biodata sentence before the handover line, else at the end."""
    m = _ANNOUNCES_HANDOVER.search(reply or "")
    if not m:
        return (reply or "").rstrip() + "\n\n" + BIODATA_LINE
    start = max(reply.rfind("\n", 0, m.start()) + 1,
                reply.rfind(". ", 0, m.start()) + 2 if reply.rfind(". ", 0, m.start()) >= 0 else 0)
    return reply[:start] + BIODATA_LINE + " " + reply[start:]


def kb_gap_offer_for(state: ConversationState, result: dict[str, Any]) -> dict[str, Any] | None:
    """28 Dec 2026 (KB_GAP_OFFER_HANDOVER): a side question the collector could
    only promise to come back on becomes the offer to connect the client with
    our team; the pending question is kept for the reply after theirs."""
    reply = str(result.get("reply") or "")
    last_q = result.get("last_question")
    if (not _kb_gap.KB_GAP_OFFER_HANDOVER or not reply or result.get("info_complete")
            or result.get("confirmation") or not isinstance(last_q, dict) or not last_q.get("key")
            or not _ASKS_SOMETHING.search(state.get("incoming_text") or "")
            or not _kb_gap.PROMISES_TO_COME_BACK.search(reply)
            or float(state.get("rag_best_score") or 0.0) >= settings.rag_soft_floor):
        return None
    fields = {f.key: f for f in ticket_service.fields_for(result.get("collected_service")
                                                           or state.get("service_type") or "")}
    field = fields.get(last_q.get("key") or "")
    pending = field.question if field else str(last_q.get("text") or "").strip()
    return {"question": (state.get("incoming_text") or "").strip()[:500], "pending": pending}


async def _info_collector(state: ConversationState) -> dict[str, Any]:
    """Records where a new request began, uncounts a question that was never
    sent, then collects (`_collect`)."""
    contact_type = effective_contact_type(state)
    service_type = ticket_service.resolve_service(state.get("service_type"), contact_type)
    switched = bool(service_type) and bool(state.get("collected_service")) and state["collected_service"] != service_type
    # A finished request asked for again starts clean, exactly like a switch.
    restart_key = finished_collection(state)
    switched = switched or bool(restart_key)
    unsent = _undelivered_question(state, switched)
    if unsent:
        logger.info(
            "Conversation %s: the question for '%s' was never sent (held while the "
            "client was typing) - not counting it as asked",
            state.get("conversation_id"),
            unsent,
        )
        asked = dict(state.get("asked_field_counts") or {})
        asked[unsent] = max(0, int(asked.get(unsent) or 0) - 1)
        state = {**state, "asked_field_counts": asked}
    result = await _collect(state)
    if unsent:
        # asked_field_counts is SUMMED by its reducer, so the correction is
        # persisted as a -1 alongside whatever this turn counts.
        counts = dict(result.get("asked_field_counts") or {})
        if not counts.get(RESET_KEY):
            counts[unsent] = int(counts.get(unsent) or 0) - 1
            result = {**result, "asked_field_counts": counts}
    if "last_question" not in result:
        result = {**result, "last_question": None}
    gap = kb_gap_offer_for(state, result)
    if gap:
        logger.info("Conversation %s: the records do not answer the side question - offering our team",
                    state.get("conversation_id"))
        result = {**result, "reply": _kb_gap.OFFER, "kb_gap_offer": gap,
                  "kb_gaps": [_kb_gap.gap_note(gap["question"])]}
    # Step 6c: the answer to the style offer is remembered whichever path
    # this turn took (a question, a completed collection, the next field).
    if state.get("question_style") == "offered" and "question_style" not in result:
        result = {**result, "question_style": chosen_style(state.get("incoming_text") or "")}
    elif "question_style" not in result and switches_to_all(
        state.get("question_style") or "", state.get("incoming_text") or ""
    ):
        result = {**result, "question_style": "all"}
    if switched and result.get("collected_service") == service_type:
        result = {**result, "collected_since": _first_line(state.get("incoming_text"))}
    # A summary shown for the request the client has just left is not waiting
    # on them any more (CONFIRM_BEFORE_CLOSE).
    if switched and state.get("confirmation") and "confirmation" not in result:
        result = {**result, "confirmation": None}
    if restart_key:
        done = (state.get("completed_topics") or {}).get(restart_key) or {}
        result = {
            **result,
            "restarted_topics": {
                **(state.get("restarted_topics") or {}),
                restart_key: done.get("ticket_number"),
            },
        }
    return result


def _children_from_words(state: ConversationState, extracted: dict[str, Any],
                         previous: dict[str, Any]) -> dict[str, Any]:
    """How many children and how old, read off the client's words (COUNT_PARSE)."""
    message = (state.get("incoming_text") or "").strip()
    last = state.get("last_question") if isinstance(state.get("last_question"), dict) else {}
    held = str(previous.get("children_detail") or "").strip()
    asked_now = not last.get("lines") and "children_detail" in (last.get("key"), last.get("partner"))
    if asked_now and not held:
        answer = next((ln.strip() for ln in message.splitlines() if re.search(r"\d|\b(?:one|two|three|four|five)\b", ln, re.I)), "")
        parsed = client_facts.parse_children(answer) if answer and len(answer.split()) <= 14 else None
        if parsed and parsed["sure"]:
            return {**extracted, "children_detail": client_facts.children_value(parsed)}
        if parsed:
            _UNCLEAR_CHILDREN.set(answer[:80])
            return {**extracted, "children_detail": answer[:300]}
        return extracted
    # Already answered: only a message that talks about the children changes it.
    if (held and extracted.get("children_detail")
            and not re.search(client_facts._CHILD, message, re.I)
            and not _confirm.pending(state, state.get("collected_service"))):
        return {k: v for k, v in extracted.items() if k != "children_detail"}
    return extracted


async def _collect(state: ConversationState) -> dict[str, Any]:
    # §3 and the routing rule: a helper looking for work produces intent
    # new_hiring exactly as an employer does, and must not be asked an
    # employer's questions.
    contact_type = effective_contact_type(state)
    service_type = ticket_service.resolve_service(state.get("service_type"), contact_type)
    if service_type != state.get("service_type"):
        logger.info(
            "Conversation %s: %s routed to the %s flow for a %s",
            state.get("conversation_id"),
            state.get("service_type"),
            service_type,
            contact_type,
        )

    if not service_type:
        # Nothing to collect — let the responder handle it as a general question.
        return {"info_complete": True, "missing_field_keys": []}

    # A client who switches service starts clean. Their answers about hiring a
    # helper are not answers about renewing a work permit, and keeping them both
    # fills the new service's fields with the old service's values and files a
    # ticket full of irrelevant detail.
    switched = bool(state.get("collected_service")) and state["collected_service"] != service_type
    # The same service asked for again after our team finished the last one
    # (finished_collection): those answers became a ticket that is done, and
    # kept they would be filed again unseen - CB-2026-0028 and 0030, live. So
    # it starts clean like a switch, and a helper-specific nationality goes
    # with it, since the new request may be for another helper.
    restart = bool(finished_collection(state))
    if restart:
        logger.info(
            "Conversation %s: %s asked for again after its last ticket was "
            "completed - starting a new collection",
            state.get("conversation_id"),
            service_type,
        )
    switched = switched or restart
    everything = state.get("collected_info") or {}
    # On a switch, keep the facts that are about the client rather than about the
    # old service, so the new flow never re-asks something they already told us.
    carried_over = (
        {
            key: value
            for key, value in everything.items()
            if key in _PORTABLE_ACROSS_SERVICES and str(value or "").strip()
            and not (
                key == "nationality"
                and (
                    not nationality_carries(state.get("collected_service"), service_type)
                    or (restart and service_type in _HELPER_SPECIFIC_NATIONALITY)
                )
            )
        }
        if switched
        else {}
    )
    # 2026-10-30 (3766): a switch between new hiring and an employer transfer
    # cleared six answers the client had just given in the all-at-once list.
    # The two flows ask the same questions (ticket._hiring_field), so every
    # answer the new flow also asks is kept, with its ask count. Answers are
    # only ever added or updated. False = only the portable keys carry.
    # 29 Dec 2026 (FRESH_ENQUIRY_RESET): the last enquiry is already with our
    # team, so this is a new one - only the client's name comes with them.
    closed = bool(
        client_facts.FRESH_ENQUIRY_RESET and switched and client_facts.enquiry_closed(
            dict(state), state.get("blocked_topics"), state.get("completed_topics"),
            ticket_service.topic_key_for(
                state.get("collected_service"), contact_type, state.get("collected_service"))))
    if closed:
        carried_over = {k: v for k, v in carried_over.items() if k == "full_name"}
    sibling_switch = (
        SIBLING_SWITCH_KEEPS_ANSWERS and switched and not restart and not closed
        and {state.get("collected_service"), service_type} <= _HIRING_SIBLINGS
    )
    kept_counts: dict[str, int] = {}
    if sibling_switch:
        shared = {f.key for f in ticket_service.fields_for(service_type)}
        old_counts = dict(state.get("asked_field_counts") or {})
        for key, value in everything.items():
            if key in shared and str(value or "").strip():
                carried_over[key] = value
                if key in old_counts:
                    kept_counts[key] = old_counts[key]
    # 4 Nov 2026 (PM's test): what an employer's enquiry collected (care type,
    # household, budget) is not about the job seeker it turned out to be. Her name stays.
    if (
        JOB_SEEKER_KEEPS_NAME_ONLY and switched and not restart
        and service_type == ticket_service.CANDIDATE_HIRING
        and state.get("collected_service") != ticket_service.CANDIDATE_REGISTRATION
    ):
        carried_over = {k: v for k, v in carried_over.items() if k == "full_name"}
    previous = carried_over if switched else everything
    asked = dict(kept_counts) if switched else dict(state.get("asked_field_counts") or {})
    if switched:
        logger.info(
            "Conversation %s switched from %s to %s — cleared the old service's "
            "answers, carried over %s",
            state.get("conversation_id"),
            state.get("collected_service"),
            service_type,
            ", ".join(sorted(carried_over)) or "nothing",
        )

    extraction_state = {**dict(state), "collected_info": previous}
    if switched:
        # The pre-switch history is entirely about the abandoned service — on
        # the turn that switches, it is the only thing in state.history_text,
        # and the extractor has nothing relevant to find, so it grabs the
        # nearest plausible-looking short answer instead: a real case, this
        # produced case_id="Mui Hui" (the client's own name, given three turns
        # earlier while hiring a helper — a completely different enquiry).
        # No history for the new service exists yet, so none is given, exactly
        # as a brand-new conversation gets EXTRACTION_USER's own
        # "(no earlier messages)" fallback.
        extraction_state["history_text"] = ""
    elif state.get("fresh_enquiry"):
        extraction_state["history_text"] = client_facts.fresh_lines(state.get("history_text") or "")
    else:
        extraction_state["history_text"] = _history_since(
            state.get("history_text") or "", state.get("collected_since")
        )
    extracted = await _extract_using_speculation(state, extraction_state, service_type, asked)
    if SAID_KEY in extracted:
        extracted = dict(extracted)
        quotes = extracted.pop(SAID_KEY) or {}
        bucket = _SAID_THIS_TURN.get()
        if bucket is not None and isinstance(quotes, dict):
            bucket.update(quotes)

    # Anything we already know goes in before the gap analysis, so it is never
    # asked for and still reaches the ticket.
    allowed_keys = {field.key for field in ticket_service.fields_for(service_type)}
    known = {
        key: value
        for key, value in _known_fields(state, service_type).items()
        if key in allowed_keys and not str(previous.get(key) or "").strip()
    }
    # What they told our team on a phone call is not asked for again.
    if settings.call_context_enabled:
        for key, value in _known_from_calls(state, service_type).items():
            if key in allowed_keys and not str(previous.get(key) or "").strip():
                known.setdefault(key, value)
    # The client has just confirmed a helper we offered: her name, and what we
    # hold about her, go in - the name OVER the extractor's value (which may be
    # "yes"), the rest UNDER the client's own words like any other known fact.
    confirmed = confirmed_helper(state, service_type, previous, asked, extracted)
    if confirmed:
        placed = state.get("placed_helper")
        if isinstance(placed, dict) and str(placed.get("helper_name") or "").strip().lower() == confirmed["helper_name"].strip().lower():
            confirmed = {**placed, **confirmed}
        for key, value in confirmed.items():
            if key not in allowed_keys or str(previous.get(key) or "").strip():
                continue
            text = str(value or "").strip()
            if key == "nationality":
                text = _NATIONALITY_NAMES.get(text, text)
            if key == "helper_name":
                extracted = {**extracted, key: text}
            else:
                known.setdefault(key, text)
        logger.info(
            "Conversation %s: client confirmed their helper %s for %s",
            state.get("conversation_id"),
            confirmed["helper_name"],
            service_type,
        )
    # Batch G G5/G6: she has said yes to "Am I speaking with <name>?" - the
    # name on file goes in OVER the extractor's value (which may be "yes"),
    # and her country on file goes in UNDER her own words.
    on_file = candidate_on_file(state, service_type)
    if on_file and candidate_confirmed(state, on_file, asked, previous):
        extracted = {**extracted, "full_name": candidate_record_name(state)}
        country = str(on_file.get("nationality") or "").strip()
        if (CANDIDATE_COUNTRY_ON_FILE and country and "nationality" in allowed_keys
                and not str(previous.get("nationality") or "").strip()):
            known.setdefault("nationality", _NATIONALITY_NAMES.get(country, country))
        logger.info("Conversation %s: candidate confirmed the name on file",
                    state.get("conversation_id"))
    elif (on_file and asked_candidate_name(state, on_file, asked)
          and str(extracted.get("full_name") or "").strip().lower()
          == candidate_record_name(state).lower()):
        # "no" - the extractor may still echo the name we offered; it is not hers.
        extracted = {k: v for k, v in extracted.items() if k != "full_name"}

    # The name they just typed, when the extractor missed it or kept the
    # lead-in ("my vd growwstacks", 2026-10-16).
    typed_name = name_in_reply(state) if "full_name" in allowed_keys else None
    if typed_name and not str(previous.get("full_name") or "").strip():
        raw = str(extracted.get("full_name") or "").strip()
        if not raw or _NAME_LEAD_IN.sub("", raw).strip(" .!").lower() == typed_name.lower():
            extracted = {**extracted, "full_name": typed_name[:300]}
    from_lines = names_from_list_reply(state, extracted, previous)
    if from_lines:
        extracted = {**extracted, **{k: v for k, v in from_lines.items() if k in allowed_keys}}

    if known:
        logger.info(
            "Conversation %s: filling %s from the conversation instead of asking",
            state.get("conversation_id"),
            ", ".join(sorted(known)),
        )

    # Dec 2026 FIX 6: what the extractor filed as the client's name must be a
    # name ("Thanks, elderly." / "Thanks about." from "about my refund").
    if _names.NAME_GUARD_ENABLED:
        given = str(extracted.get("full_name") or "").strip()
        if given and given != UNANSWERED:
            tidy = _names.valid_client_name(given)
            if tidy is None:
                logger.info("Conversation %s: %r is not a name - not filed as one",
                            state.get("conversation_id"), given[:40])
                extracted = {k: v for k, v in extracted.items() if k != "full_name"}
            elif tidy != given:
                extracted = {**extracted, "full_name": tidy}
    # Dec 2026 FIX 2: "another helper" is not a helper's name.
    if _send_back.SEND_BACK_INTENT_ENABLED and _names.is_helper_descriptor(extracted.get("helper_name")):
        extracted = {k: v for k, v in extracted.items() if k != "helper_name"}

    extracted = {**known, **extracted}
    if client_facts.COUNT_PARSE and "children_detail" in allowed_keys:
        extracted = _children_from_words(state, extracted, previous)
    found: dict[str, str] = {}
    if client_facts.ANSWER_ALREADY_GIVEN:
        open_keys = {
            f.key for f in ticket_service.applicable_fields(
                service_type, {**previous, **extracted}, include_undecided=True)
            if not str({**previous, **extracted}.get(f.key) or "").strip() and not asked.get(f.key)
        }
        words = client_facts.this_enquiry(dict(state), switched=switched)
        found = client_facts.given_answers(words, open_keys)
        if found:
            logger.info("Conversation %s: %s already given in the chat - not asked",
                        state.get("conversation_id"), ", ".join(sorted(found)))
            extracted = {**found, **extracted}
    # A value a call replaced is still in the chat history, and the extractor would
    # read it straight back. Only this message can change it now.
    if settings.call_context_enabled:
        for key, value in call_context.held_from_calls(state).items():
            said = str(extracted.get(key) or "").lower()
            if said and said != str(value).lower() and said not in (state.get("incoming_text") or "").lower():
                extracted = {**extracted, key: value}
    collected = {**previous, **extracted}

    # ...and an employer who said which kind of transfer they meant is not
    # asked which kind of transfer they meant. Applied AFTER the extraction
    # rather than inside `_known_fields`, because the value it has to beat is
    # the extractor's own: `known` goes in UNDER the extraction by design
    # (2026-09-17), so a fill placed there would lose to the bare word
    # "transfer" every time - which is section 9.12, and is the defect.
    direction = _settled_transfer_direction(
        state, service_type, previous, collected
    )
    # 28 Dec 2026 (TRANSFER_HELPER_IN_MIND): a helper named earlier answers
    # "do you already have a helper in mind?"; a no files the recommendations
    # note and opens the take-on questions (nationality and the rest).
    if (ticket_service.TRANSFER_HELPER_IN_MIND and service_type == ticket_service.TRANSFER_EMPLOYER
            and "helper_in_mind" in allowed_keys):
        mind = str(collected.get("helper_in_mind") or "").strip()
        if not mind and str(collected.get("helper_name") or "").strip() not in ("", UNANSWERED):
            extracted = {**extracted, "helper_in_mind": "yes - named"}
            collected = {**collected, "helper_in_mind": "yes - named"}
        elif mind and ticket_service.helper_in_mind_is_no(mind):
            fill = {"helper_in_mind": ticket_service.RECOMMENDATIONS_VALUE}
            if not ticket_service._TAKING_ON_TRANSFER.state(collected) == "open":
                fill["transfer_direction"] = "taking on a transfer helper"
                direction = None
                logger.info("Conversation %s: no helper in mind - collecting preferences for a transfer helper",
                            state.get("conversation_id"))
            extracted = {**extracted, **fill}
            collected = {**collected, **fill}
    place = transfer_case_from_words(state, service_type, previous, collected)
    if place and "helper_transfer_case" in allowed_keys:
        logger.info("Conversation %s: direct-hire route read from their words: %s",
                    state.get("conversation_id"), place)
        extracted = {**extracted, "helper_transfer_case": place}
        collected = {**collected, "helper_transfer_case": place}

    # 29 Dec 2026: "a Myanmar transfer helper already in Singapore" is what they
    # are looking for, not a helper they have in mind - someone taking a helper on
    # is asked neither question (the extractor filled it on the opening turn,
    # before the direction had closed the gate, and her name was asked for).
    if (client_facts.ANSWER_ALREADY_GIVEN and service_type == ticket_service.TRANSFER_EMPLOYER
            and not asked.get("helper_in_mind") and collected.get("helper_in_mind")
            and not str(collected.get("helper_name") or "").strip()
            and collected.get("helper_in_mind") != ticket_service.RECOMMENDATIONS_VALUE
            and ticket_service._TAKING_ON_TRANSFER.state(
                {**collected, **({"transfer_direction": direction} if direction else {})}) == "open"):
        extracted = {k: v for k, v in extracted.items() if k != "helper_in_mind"}
        collected = {k: v for k, v in collected.items() if k != "helper_in_mind"}

    if direction:
        logger.info(
            "Conversation %s: transfer direction settled as %s without "
            "asking",
            state.get("conversation_id"),
            direction,
        )
        extracted = {**extracted, "transfer_direction": direction}
        collected = {**collected, "transfer_direction": direction}

    # 2026-10-30: a bare yes/no to an either/or question means its first or
    # second option (EITHER_OR_YES_NO).
    if EITHER_OR_YES_NO:
        for key, (on_yes, on_no) in _EITHER_OR_MEANING.items():
            value = str(extracted.get(key) or "").strip()
            if value and _BARE_YES_NO.match(value):
                meant = on_no if _BARE_NO.match(value) else on_yes
                extracted = {**extracted, key: meant}
                collected = {**collected, key: meant}

    # 2026-10-30: experience stated answers where it was got from
    # (EXPERIENCE_ANSWERS_HIRE_SOURCE).
    if (EXPERIENCE_ANSWERS_HIRE_SOURCE and "hire_source" in allowed_keys
            and not str(collected.get("hire_source") or "").strip()
            and _already_wants_experience(collected)):
        stated = f"experienced helper ({collected.get('helper_profile')})"[:300]
        extracted = {**extracted, "hire_source": stated}
        collected = {**collected, "hire_source": stated}

    # 2026-10-30 (direct hire replay): "skip" to the helper's number was asked
    # again ("could you share another number?"). A skip / don't have / not sure
    # to an optional field we last asked is its answer (SKIP_IS_AN_ANSWER).
    last_key = (state.get("last_question") or {}).get("key") if isinstance(
        state.get("last_question"), dict) else None
    if (SKIP_IS_AN_ANSWER and last_key and last_key in allowed_keys
            and not str(extracted.get(last_key) or "").strip()
            and _SKIPS_IT.match(str(state.get("incoming_text") or "").strip())
            and any(f.key == last_key and f.optional
                    for f in ticket_service.fields_for(service_type))):
        extracted = {**extracted, last_key: UNANSWERED}
        collected = {**collected, last_key: UNANSWERED}

    # ...and the helper's nationality named anywhere in the client's own words
    # for this request is not asked again (NATIONALITY_FROM_WORDS).
    if (NATIONALITY_FROM_WORDS and "helper_nationality" in allowed_keys
            and not str(collected.get("helper_nationality") or "").strip()):
        since = _history_since(state.get("history_text") or "", state.get("collected_since"))
        words = " ".join([l[len("Client:"):] for l in since.splitlines()
                          if l.startswith("Client:")] + [str(state.get("incoming_text") or "")])
        code = lead_service.nationality_named_in(words)
        if code:
            named = {"PH": "Filipino", "ID": "Indonesian", "MM": "Myanmar"}[code]
            extracted = {**extracted, "helper_nationality": named}
            collected = {**collected, "helper_nationality": named}

    # Step 5 Batch B2 item 4: "DEVI" or "devi" is filed, and read back, as
    # "Devi". A mixed-case name ("McDonald", "de Silva") is left as typed.
    if guards.TIDY_HELPER_NAME_CASE and extracted.get("helper_name"):
        tidy = guards.tidy_name_case(str(extracted["helper_name"]))
        extracted = {**extracted, "helper_name": tidy}
        collected = {**collected, "helper_name": tidy}

    # Batch C item 10: "worked in Singapore before" is filed as what it means.
    if (HIRE_SOURCE_NOT_TRANSFER and extracted.get("hire_source")
            and _EX_SINGAPORE.search(str(extracted["hire_source"]))
            and not _TRANSFER_HELPER.search(str(extracted["hire_source"]))):
        extracted = {**extracted, "hire_source": EX_SINGAPORE_VALUE}
        collected = {**collected, "hire_source": EX_SINGAPORE_VALUE}

    # A field the client has been asked about repeatedly and still not answered
    # is recorded as unanswered rather than asked again. Sales sees the gap
    # honestly, which is more use than a value invented to close it — the live
    # loop ended up filing "case reference: singapore branch".
    # Step 5 Batch B2 item 7: a phone number that does not look like one is not
    # kept, and the question is asked again with the reason. Live: the
    # employer's number "+9612+654+941" was accepted and read back in the
    # closing message. Never stored, so it can never be repeated back; the ask
    # count still bounds it, so a client who gives two bad numbers is let go
    # as "not provided" by the line below.
    bad_phone_keys: list[str] = []
    if guards.VALIDATE_PHONE_NUMBERS:
        for key in PHONE_FIELDS:
            given = extracted.get(key)
            if given and not guards.looks_like_phone_number(str(given)):
                bad_phone_keys.append(key)
                extracted = {k: v for k, v in extracted.items() if k != key}
                collected = {k: v for k, v in collected.items() if k != key}
                if previous.get(key) and guards.looks_like_phone_number(str(previous[key])):
                    collected[key] = previous[key]
        if bad_phone_keys:
            logger.info(
                "Conversation %s: %s does not look like a phone number - asking again",
                state.get("conversation_id"), ", ".join(bad_phone_keys),
            )

    # Batch C item 7: no rest day, or too few - the MOM rule, once, from the KB.
    rest_day_rule = ""
    if REST_DAY_RULE and extracted.get("rest_day") and (
        too_few_rest_days(state.get("incoming_text") or "")
        or too_few_rest_days(str(extracted.get("rest_day")))
    ):
        rest_day_rule = await rest_day_rule_record()
        logger.info(
            "Conversation %s: rest day answer is none or too few - %s",
            state.get("conversation_id"),
            "stating the MOM rule from the KB" if rest_day_rule else "no KB rule found, saying nothing",
        )

    # Batch E item 9: a pushback on the rule is answered, once with the rule.
    rest_day_note = ""
    pushback_flag: list[str] = []
    if (
        REST_DAY_PUSHBACK
        # Filed BEFORE this turn: a pushback that re-extracts rest_day is still
        # a pushback, not a first answer (the C item 7 note would go again).
        and pushes_back_on_rest_day(state.get("incoming_text") or "", previous)
    ):
        if "rest_day_pushback" not in (state.get("flagged_once") or []):
            rest_day_rule = rest_day_rule or await rest_day_rule_record()
            rest_day_note = (
                REST_DAY_PUSHBACK_NOTE.format(rule=rest_day_rule)
                if rest_day_rule
                else REST_DAY_PUSHBACK_AGAIN_NOTE
            )
            pushback_flag = ["rest_day_pushback"]
        else:
            rest_day_note = REST_DAY_PUSHBACK_AGAIN_NOTE
        logger.info(
            "Conversation %s: pushback on the rest-day rule - acknowledging it%s",
            state.get("conversation_id"),
            " with the rule" if pushback_flag and rest_day_rule else " without repeating the rule",
        )

    # A case ID the client does not have has max_asks=1, so it is asked once and
    # then let go (§23.5); email likewise (§2 step 4).
    # Batch E item 4: a question asked INSTEAD of answering the pending field
    # does not use up that field's ask - it is answered and the field asked
    # again. See SIDE_QUESTION_KEEPS_PENDING.
    pending_key = (state.get("last_question") or {}).get("key") if isinstance(
        state.get("last_question"), dict
    ) else None
    side_question = (
        SIDE_QUESTION_KEEPS_PENDING
        and bool(pending_key)
        and bool(_ASKS_SOMETHING.search(state.get("incoming_text") or ""))
        and not str(extracted.get(pending_key) or "").strip()
    )
    # Phone test 2026-10-16 (conversation 3766): "how would you like your rest
    # days to work ... and what monthly salary are you hoping for?" got the rest
    # days only, and the registration closed with the salary filed unanswered -
    # the pair had counted the salary as asked. Half of a combined question
    # left unanswered is asked once more on its own. See REASK_PAIR_PARTNER.
    pair_partner = (
        (state.get("last_question") or {}).get("partner")
        if REASK_PAIR_PARTNER and isinstance(state.get("last_question"), dict) else None
    )
    # 4 Nov 2026 (PM's test): "my cat is sick today" to "What kind of care would this
    # be for?" got the same question back. A reply that answers nothing is responded
    # to, and the next question goes instead; with none left, the collection closes.
    # A question, a short reply (it may be an answer the extractor missed) and our
    # own re-asks keep their paths.
    last_q = state.get("last_question") if isinstance(state.get("last_question"), dict) else {}
    # Dec 2026 FIX 8: "all at once" is not an answer that failed - it is the
    # client asking for the list. The pending question keeps its ask and goes
    # on the list (it was "How many bedrooms and bathrooms...", dropped as
    # asked-out, then missing from the list one turn later).
    switching_to_all = ALL_AT_ONCE_FIX_ENABLED and (
        switches_to_all(state.get("question_style") or "", state.get("incoming_text") or "")
        or (state.get("question_style") == "offered"
            and chosen_style(state.get("incoming_text") or "") == "all")
    )
    not_an_answer = (
        NO_QUESTION_TWICE
        and not switching_to_all
        and not switched
        and bool(pending_key)
        and state.get("question_style") != "all"
        and len((state.get("incoming_text") or "").split()) >= 3
        and not side_question
        and not asks_what_we_meant(state.get("incoming_text") or "")
        and not _ASKS_SOMETHING.search(state.get("incoming_text") or "")
        and not any(
            str(v or "").strip() and str(previous.get(k) or "") != str(v)
            for k, v in extracted.items() if found.get(k) != v
        )
        and pending_key in {f.key for f in ticket_service.missing_fields(service_type, collected)}
        and _first_line(last_q.get("text")).strip() in last_bot_line(state.get("history_text") or "")
        # Live, 16 Dec 2026: on a send-back, "i do not need her anymore" in
        # reply to the name question moved on to the helper's name, and the
        # client's name was asked a turn later - out of order. The unanswered
        # question is asked again (rephrased) first; the never-three-times
        # rule still ends it (SEND_BACK_INTENT_ENABLED).
        and not (_send_back.SEND_BACK_INTENT_ENABLED and service_type == _send_back.SEND_BACK)
    )
    nothing_else_to_ask = not_an_answer and not [
        f for f in ticket_service.missing_fields(service_type, collected) if f.key != pending_key
    ]
    exhausted = ({pending_key: UNANSWERED} if nothing_else_to_ask else {}) | {
        field.key: UNANSWERED
        for field in ticket_service.missing_fields(service_type, collected)
        if asked.get(field.key, 0) >= min(field.max_asks, MAX_ASKS_PER_FIELD)
        # Once only: one extra ask per field, so a client who keeps asking
        # questions instead is not asked the same thing forever.
        and not (
            side_question
            and field.key == pending_key
            and asked.get(field.key, 0) <= min(field.max_asks, MAX_ASKS_PER_FIELD)
        )
        and not (
            field.key == pair_partner
            and asked.get(field.key, 0) <= min(field.max_asks, MAX_ASKS_PER_FIELD)
        )
        and not (
            switching_to_all
            and field.key in (pending_key, pair_partner)
            and asked.get(field.key, 0) <= min(field.max_asks, MAX_ASKS_PER_FIELD)
        )
    }
    # Dec 2026 FIX 3: never the same question three times. Asked twice and
    # still not answered, it goes to the team instead of a third ask.
    third_ask = {
        field.key: UNANSWERED
        for field in ticket_service.missing_fields(service_type, collected)
        if _corrections.CORRECTION_GUARD_ENABLED
        and field.key == pending_key
        and int(asked.get(field.key, 0) or 0) >= 2
        and field.key not in exhausted
        and not switching_to_all
    }
    if third_ask:
        logger.info("Conversation %s: '%s' asked twice already - passing it to the team, "
                    "not asking a third time", state.get("conversation_id"), pending_key)
        exhausted = {**exhausted, **third_ask}
    if side_question and pending_key in {
        f.key for f in ticket_service.missing_fields(service_type, collected)
    }:
        logger.info(
            "Conversation %s: the client asked a question instead of answering "
            "'%s' - answering it and asking again rather than filing it unanswered",
            state.get("conversation_id"),
            pending_key,
        )
    if exhausted:
        logger.info(
            "Conversation %s: giving up on %s — recording as unanswered",
            state.get("conversation_id"),
            ", ".join(sorted(exhausted)),
        )
        collected = {**collected, **exhausted}
        extracted = {**extracted, **exhausted}

    # Whose passport is this? Decided HERE rather than at the branch below,
    # because the answer changes which fields are still missing and
    # `missing_fields` runs between the two. A helper renewing her own passport
    # has already given the only name this flow needs - hers is the name on the
    # passport - so `helper_name` is filled from it and the question that
    # started this whole complaint is never put to her.
    #
    # Filled into `extracted` as well as `collected`, so it reaches `carry` and
    # survives the turn. It goes in UNDER nothing: by this point the extraction
    # has already run, and a helper who later names somebody else still wins,
    # because naming a helper releases the branch entirely.
    whose_passport = None
    if service_type in _PASSPORT_SERVICES:
        whose_passport = _whose_passport(state, collected)
        if whose_passport == "sender":
            holder = str(collected.get("full_name") or "").strip()
            if holder and not str(collected.get("helper_name") or "").strip():
                logger.info(
                    "Conversation %s: the passport is the sender's own - "
                    "filling helper_name from her own name rather than asking",
                    state.get("conversation_id"),
                )
                extracted = {**extracted, "helper_name": holder}
                collected = {**collected, "helper_name": holder}

    # The same question for a home leave: is the HELPER asking for her own?
    # Agency's choice, 2026-10-08 (conversation 4551): serve her rather than
    # send her back to her employer. Her own name is the helper's name, the
    # questions are put to her about herself, and her employer's name and
    # number are taken so our agent can arrange it with them (the gated
    # employer_* fields). `requested_by` is written on every home-leave turn so
    # the gate is closed - not undecided - for an employer.
    leave_by_helper = service_type == "home_leave" and _home_leave_for_herself(state)
    if service_type == "home_leave":
        requester = "helper" if leave_by_helper else "employer"
        extracted = {**extracted, "requested_by": requester}
        collected = {**collected, "requested_by": requester}
        holder = str(collected.get("full_name") or "").strip()
        if leave_by_helper and holder and not str(collected.get("helper_name") or "").strip():
            logger.info(
                "Conversation %s: the helper is asking for her own home leave - "
                "filling helper_name from her own name rather than asking",
                state.get("conversation_id"),
            )
            extracted = {**extracted, "helper_name": holder}
            collected = {**collected, "helper_name": holder}

    # Written on EVERY return below, so the answer survives the turn wherever
    # the turn happens to end - the next question, the briefing or the refusal.
    # A flag set on one path and not another is how a settled answer gets
    # re-decided from a later message that no longer says it.
    passport_flags = [_HOLDER_IS_SENDER] if whose_passport == "sender" else []
    if leave_by_helper:
        passport_flags.append("helper_home_leave")

    # §23.5: a client who cannot give a case ID is reassured and the flow
    # continues. Said once, on the turn the question is dropped.
    dropped_note = ""
    if "case_id" in exhausted:
        dropped_note = (
            "\n\nThey could not give a case ID. Open this message by telling them "
            'that is no problem and you will find their case yourself — in your own '
            "words, close to \"No problem, let me find your case for you.\" Then "
            "carry on. Never ask for the case ID again."
        )

    # Said once, on the turn the database answers first_time_hire for us: `known`
    # only carries a field the collected state does not already hold, so this
    # cannot repeat on later turns of the same service. Skipping the question
    # silently would read as us not knowing them at all.
    # We recognised their helper off their own file. Say so out loud, on the one
    # turn it becomes true. Filling the fields silently — which is all this did
    # at first — is indistinguishable from never having asked: the client sees a
    # bot that skipped straight to question three and has no idea we know who
    # they are. Client instruction, 2026-09-04: "recognize the client by their
    # phone number and say something like 'Hi Thomas, I can see that your
    # helper's passport is expiring next May'".
    #
    # `known` holds only what the records filled THIS turn, so this cannot
    # repeat on later turns of the same service — the same say-once mechanism
    # returning_note relies on.
    recognised = {
        key: known[key]
        for key in ("helper_name", "passport_expiry", "permit_expiry")
        if known.get(key)
    }
    recognised_note = ""
    if recognised and isinstance(state.get("placed_helper"), dict):
        facts = "; ".join(f"{key.replace('_', ' ')} {value}" for key, value in recognised.items())
        recognised_note = (
            f"\n\nOur records already answer this, off their own file: {facts}. Open "
            "this message by telling them what we can see — name the helper and the "
            "date plainly — so they know we recognise them, then ask your question. "
            "Keep it to two sentences. State the date as it is and do NOT describe it "
            "as expiring soon, urgent, or coming up unless the date itself says so; "
            "the client can read a year as well as you can. Never ask them for "
            "anything listed here."
        )

    # Suppressed when we are already showing them something off their file —
    # the two notes give opposite instructions about how much to reveal, and
    # the specific one wins.
    # Fired off `first_time_hire` alone until 2026-09-08, and that key only
    # exists in new_hiring's field list - `known` is filtered to the current
    # service's own keys - so a returning client asking about a transfer, a
    # renewal or a passport got no acknowledgement at all that we had met them
    # before. The agency's instruction was explicit: "if user is existing then
    # greet them by name and then ask further questions accordingly."
    #
    # The opening-turn test is the same one purpose_note uses, so this still
    # says it ONCE per collection rather than every turn - which is what the
    # `known` test was doing the work of before.
    # 2026-10-08, the agency: "if user is existing ... it should firstly greet
    # welcome back". Widened from "placed with us" to anyone we have dealt with
    # (existing_client) - `placements` is empty live today, so the old test
    # welcomed nobody back - and narrowed to after a real break, their own
    # choice: mid-conversation it reads as though we lost track of them.
    returning_note = ""
    if (
        existing_client(state)
        and after_a_break(state)
        and not recognised_note
        and not any(asked.values())
    ):
        # Widened 2026-09-09. It used to forbid ALL detail ("no details of who,
        # when or how many, we are not showing them their file") - written to
        # stop the bot reciting somebody's file back at them. Thomas asked for
        # the opposite of the half that matters: "Recognise them by name if
        # known, reference their last enquiry or helper status (e.g. 'Welcome
        # back, Vaidik! Last time we spoke about a childcare helper - are you
        # following up on that, or is this a new request?') ... This alone will
        # make repeat customers feel remembered rather than processed."
        #
        # So ONE enquiry, the most recent, in a clause - and the rest of the
        # ban stands: no counts, no dates, no listing their history. The
        # previous-enquiry block in the system prompt is the only source; there
        # is nothing to reference when it is empty, and inventing one is worse
        # than a plain welcome.
        returning_note = (RETURNING_HIRED_NOTE if _prior_hires(state) else "") + RETURNING_NOTE

    # Their name is on their file, and nothing above is going to use it.
    #
    # Live, conversation 3766 (2026-09-09): a number matching employer
    # "tunaktun" opened with "Hi, I'm Claire, Ming Hwee's AI assistant. May I
    # know your helper's name?" — no name, straight past the client to the
    # helper. The agency reported it in the same words as the 2026-09-08
    # defect: "it still didn't ask name".
    #
    # It had NOT skipped the question by mistake. `full_name` was correctly
    # pre-filled from employers.display_name, which is the rule the agency
    # themselves gave us on 2026-09-08: "ask for the name first if the name is
    # not in the database. If the name is in the database, greet them before
    # moving forward." The skip was right; the greeting half simply never
    # happened, and from the client's side "never asked my name" and "knows my
    # name and won't say it" are the same bot.
    #
    # Why it needs a note at all: `full_name` reaches the prompt inside
    # "Already confirmed by the client (do not ask again)", which is an
    # instruction NOT to ask. Nothing there says to USE it, and prompt rule 1c
    # (use the client's name when you know it) loses to COLLECTOR_INSTRUCTION's
    # "ask for that one detail and nothing else" — exactly how the introduction
    # was being dropped on 2026-09-04, and fixed the same way, in the
    # instruction that actually wins on a collector turn.
    #
    # The two notes above already open the message when they fire — one
    # welcomes them back by name, the other opens on the helper we can see — so
    # this is gated behind both. One opener, never two.
    # Greet them by name on the FIRST turn we know it, however we learned it,
    # and never again.
    #
    # Two live reports, 2026-09-09 and 2026-09-10, and they are the same defect
    # from opposite ends. An EXISTING client got "Hi, I'm Claire ... Welcome
    # back - may I know how many children you have", with the name on their file
    # never used, and asked outright: "You didn't ask me for my name. What is
    # the reason behind it?" A NEW client who had just typed their name got the
    # next question with no greeting at all - "Vaidik Dubey" -> "How many people
    # live in your household?".
    #
    # The agency's rule covers both: "if user is existing then it should greet
    # by name at starting then move forward to our flow; if user is new then ask
    # the user name, then in next message greet the user with our followup
    # question."
    #
    # So it is no longer gated behind returning_note and recognised_note. This
    # is NOT a competing opener - those two decide what the message opens WITH,
    # and this decides that whatever it opens with carries the client's name.
    # Gating it behind them is exactly what silenced it for every returning
    # client, which is most of them.
    #
    # `previous` is what was collected before this turn, so the test is "the
    # name became known on THIS turn" - true on the opening turn for a client
    # whose name is on file, and true on the turn after a new client types it.
    client_name = str(collected.get("full_name") or "").strip()
    already_greeted = bool(str(previous.get("full_name") or "").strip())
    record_name_note = ""
    if client_name and not already_greeted and client_name != UNANSWERED:
        record_name_note = RECORD_NAME_NOTE.format(name=client_name)

    # A small-ticket service, on its opening turn: say what the job involves
    # before asking about it. Gated on nothing having been asked yet, so it
    # happens once and does not turn every turn into a briefing.
    #
    # Strictly grounded — the model is told to use the records or say nothing.
    # There is no agency fee for either service in the knowledge base (checked
    # 2026-09-04), so a "tell them the cost" instruction here would be an
    # instruction to invent one; ungrounded_figures would bin the reply and the
    # client would get the bare question anyway. Load the fee into the KB and
    # this starts quoting it with no code change.
    # NOT on the same turn as the introduction. Live 2026-09-04 19:40, the
    # opening message introduced Claire, promised to bring somebody in
    # whenever needed, and then said passport renewal timing depends on the
    # helper's nationality and embassy before asking her name — three things
    # at once, and the middle one said nothing,
    # because on turn one we do not yet know the nationality it depends on. The
    # briefing waits a turn; by then an answer or two is in and it can be
    # concrete.
    small_ticket_note = ""
    if briefs_on_this_turn(service_type, asked):
        # "a short, well-defined job we handle end to end" is true of a
        # permit renewal and plainly false of a 25-question first-time hire,
        # so the opening clause is per service. The rest of the note - ground
        # it strictly, and say nothing rather than "it depends" - is the same
        # for both and is the half that keeps this safe.
        opening = (
            "This is a short, well-defined job we handle end to end, not "
            "something to hand straight to a colleague."
            if service_type in _SMALL_TICKET_SERVICES
            else "There are a number of questions coming, so the client should "
            "know how this works and roughly how long it takes BEFORE they "
            "answer them rather than after."
        )
        small_ticket_note = (
            f"{chr(10)}{chr(10)}{opening} THIS MESSAGE IS THE ONE "
            "EXCEPTION to \"ask for that one detail and nothing else\" above: open "
            "with a single sentence saying what the job involves and, where the "
            "records state one, how long it takes, and THEN ask your question. Two "
            "sentences, and the first one is "
            "not optional — a client four questions into a form has been told "
            "nothing about what they are buying."
            f"{chr(10)}{chr(10)}The LEAD TIME is the half they cannot guess and the "
            "half the agency asked to be given without being asked for: if the "
            "records above state how long this takes, say so in that sentence. If "
            "they do not, say what the job involves and stop - do not estimate one."
            f"{chr(10)}{chr(10)}A record saying the timing DEPENDS on something is "
            "not a lead time. If the records say there is no single answer, or that "
            "it turns on which helper they choose, or that our agent will confirm "
            "it later, then you have no lead time to give: leave it out entirely and "
            "do not tell them it depends. Saying \"the exact timeline will be "
            "confirmed once we know more\" costs them a sentence and tells them "
            "nothing they did not already assume. Never remark on what our "
            "records do or do not contain either - \"there is no fixed lead "
            "time stated\" describes our filing to a client who cannot see it."
            f"{chr(10)}{chr(10)}Ground that sentence strictly: ONLY what the records "
            "above actually state. If the records say "
            "nothing about it, just ask your question and add nothing. Never "
            "estimate a price, a duration or a document list that is not written "
            "there."
            f"{chr(10)}{chr(10)}And say nothing at all rather than something that "
            "amounts "
            "to \"it depends\". If the records make the answer conditional on "
            "something you have not been told yet — her nationality, where she is "
            "— then you do not have an answer to give: skip the sentence and ask "
            "your question. A client who is told the timing depends on the "
            "nationality, and is then asked for the nationality, has been given "
            "nothing and made to read a sentence for it."
        )
        if service_type in kb_rules.cost_withheld_services():
            # The agency's 2026-09-17 flow puts Cost/Fee immediately after
            # Process & Timeline. On these two services their 2026-09-04
            # instruction forbids it outright - a new hire's price never
            # reaches anyone before a salesperson has spoken to them - and
            # `quotes_hiring_package_cost` enforces that whatever the prompt
            # says. Saying so here means the overview does not spend its one
            # sentence on a figure that is about to be swapped for the
            # deferral line. The two instructions genuinely conflict and that
            # is the agency's to resolve, not this note's.
            small_ticket_note += (
                f"{chr(10)}{chr(10)}Do NOT put a total, a package price or a "
                "service fee in that sentence for this service, however "
                "clearly the records state one. Spend it on what happens and "
                "how long it takes. If they ask what it costs, that is "
                "answered separately and not here."
            )

    # Passport renewal branches on nationality and the branches are not
    # cosmetic: a Myanmar helper holds no embassy contract, so three forms a
    # Filipino employer never sees have to be signed before anything is
    # submitted. With the nationality unknown the retrieval filter is dropped
    # and all three routes compete, so the top row is whichever phrasing
    # happened to score best — the Myanmar one, measured, for a bare "what is
    # the process". Naming the route we have not established is how an employer
    # ends up preparing the wrong paperwork.
    nationality_note = ""
    route = _ROUTE_BY_NATIONALITY.get(service_type or "")
    if (
        route
        and not _known_nationality(state)
        and route[0].search(state.get("incoming_text") or "")
    ):
        nationality_note = (
            f"{chr(10)}{chr(10)}The records above describe MORE THAN ONE route, "
            "because the answer differs by the helper's "
            "nationality — and you have not been told hers yet. Do not pick one. "
            f"Do not name {route[1]}"
            ". Give only what is true for all of them, say plainly that it "
            "depends on her nationality, and ask which country she "
            "is from. Once you know it you can be specific."
        )

    # Same shape as nationality_note above, one service along. The retrieval
    # filter does not separate the two direct-hire routes - both are filed
    # under direct_hiring - so with the location unknown the transfer rows and
    # the overseas rows compete, and the top one is whichever phrasing scored
    # best. Quoting "2 to 3 weeks" to an employer whose helper is still in
    # Manila is a promise we cannot keep.
    location_note = ""
    if (
        service_type == "direct_hiring"
        and not _known_transfer_case(state)
        and _LOCATION_DEPENDENT.search(state.get("incoming_text") or "")
    ):
        location_note = (
            f"{chr(10)}{chr(10)}The records above describe TWO different routes, "
            "because a helper already in Singapore on a valid work permit skips "
            "the embassy and the travel while one coming from overseas does not "
            "- and you have not been told which applies here. Do not pick one. "
            "Do not quote a timeline, an embassy step or a travel arrangement "
            "that belongs to only one of them. Give only what is true for both, "
            "say plainly that it depends on whether she is already here on a "
            "work permit, and ask. Once you know, you can be specific."
        )

    # The turn that stops and explains the whole service. Fires once, on the
    # turn AFTER the field the explanation depends on has been answered - for a
    # passport renewal, her nationality, because every practical answer differs
    # by it and there is nothing honest to say before we know it.
    #
    # Gated on rag_matches, and that is the important half: without records this
    # would be an instruction to improvise a process, a document list and a
    # price, which is the single worst thing this bot can do. With nothing
    # retrieved the turn silently stays an ordinary question.
    # Did the client put a question to us this turn? Read in two places about a
    # hundred lines apart, so it is computed once here rather than derived from
    # `answer_first` below - reading a local before it is assigned is exactly
    # the 2026-09-04 failure that silenced the bot on every single turn, and
    # smoke_nodes.py caught this one the same way.
    # FIX 8: "can you send all the questions at once" asks for the list, not
    # for an answer - the list goes out on this turn, not one question first.
    client_asked = bool(_ASKS_SOMETHING.search(state.get("incoming_text") or "")) and not switching_to_all
    # Batch E item 4: on the turn the collection completes, a question does not
    # cost the client the closing summary - it is answered first, then the
    # briefing (the ticket is raised on this turn, so there is no later one).
    completing_now = not ticket_service.missing_fields(service_type, collected)
    briefing_waits = client_asked and not (SIDE_QUESTION_KEEPS_PENDING and completing_now)
    # 2026-10-29 (4443, CB-2026-0133): the new-hire briefing is keyed on
    # start_timeline, which ended "not provided", and briefing_due treats that
    # as unfilled - so the intake closed on the bare ticket line. The closing
    # summary is now due whenever the collection completes, however its key
    # field ended (unanswered, or gated out). False = keyed on the field alone.
    closing_due_now = (
        CLOSING_SUMMARY_ALWAYS
        and completing_now
        and service_type in ticket_service.BRIEFING_AFTER
        and service_type not in (state.get("briefed_services") or [])
    )

    # The push-name suppression that used to live here moved into
    # `system._contact_block` on 2026-09-17, because it was scoped to this node
    # and to a known service - and a GREETING turn has neither, so a client who
    # opened with "Hello" was greeted "Hi Vaidik" and asked for their name two
    # messages later. The incident note is at the new site. Nothing is needed
    # here any more: the block prints the name from our RECORDS or prints none.

    # The retriever only searches for a briefing when the briefing was already
    # due BEFORE this turn. When the key answer arrives on this turn (all of a
    # renewal in one message, live 2026-10-13), it searched for the client's
    # words and the fee row was never fetched. Fetch the briefing set now.
    if (
        BRIEFING_FETCHES_ITS_OWN_RECORDS
        and not briefing_waits
        and (ticket_service.briefing_due(
            service_type, collected, state.get("briefed_services")
        ) or closing_due_now)
        and not ticket_service.briefing_due(
            service_type, state.get("collected_info"), state.get("briefed_services")
        )
    ):
        # Imported here: rag_retriever imports this module. And by name - the
        # package exports the NODE function as `rag_retriever`, not the module.
        from app.graph.nodes.rag_retriever import briefing_records

        try:
            fetched = await briefing_records(
                {**state, "service_type": service_type, "collected_info": collected}
            )
            if client_asked and fetched.get("rag_matches"):
                # Batch E item 4: the question's own records are kept beside
                # the briefing's, so it can be answered first.
                fetched = {
                    **fetched,
                    "rag_matches": list(state.get("rag_matches") or [])
                    + list(fetched.get("rag_matches") or []),
                    "rag_context": "\n\n".join(
                        part for part in (state.get("rag_context"), fetched.get("rag_context"))
                        if part
                    ),
                }
            state = {**state, **fetched}
        except Exception:  # noqa: BLE001
            logger.exception("Briefing records could not be fetched - using this turn's")

    briefing_note = ""
    # `answer_first` is the collector's own "they asked us something" flag, and
    # it is the same rule the retriever applies one node earlier: a client who
    # asked a question gets it answered, and the briefing waits a turn. Without
    # this the two instructions would both be in the prompt, pulling opposite
    # ways on the same reply.
    briefing_due = (
        (ticket_service.briefing_due(
            service_type, collected, state.get("briefed_services")
        ) or closing_due_now)
        and bool(state.get("rag_matches"))
        and not briefing_waits
    )
    if briefing_due:
        # A job seeker gets her own version. SERVICE_BRIEFING_NOTE is written
        # for somebody buying a service - it REQUIRES a cost section - and
        # pointed at a registration on 2026-09-10 it quoted the passport
        # renewal's $450 as the price of applying for work. See the note above
        # CANDIDATE_BRIEFING_NOTE.
        briefing_note = (
            CANDIDATE_BRIEFING_NOTE
            if service_type in ticket_service.CANDIDATE_SERVICES
            else SERVICE_BRIEFING_NOTE
        )
        # ...and if we have no price for HER nationality, say so rather than
        # reaching for the one sitting beside it in the same record.
        #
        # Never on a candidate flow: that addendum tells the model to say a
        # consultant will confirm "the cost for her embassy", which is a
        # sentence about an employer's service. CANDIDATE_BRIEFING_NOTE already
        # forbids every figure outright, and bolting this on would reintroduce
        # the word cost to the one message that must not contain it.
        # The nationality is read with THIS turn's answers (BRIEFING_FEE_THIS_TURN):
        # 2 Nov, "i am from philipines" answered in the message that completed the
        # intake was not in the state yet, so a $400 fee we hold was deferred.
        if service_type not in ticket_service.CANDIDATE_SERVICES and not (
            briefing_fee_known(state, collected, service_type)
        ):
            # "her embassy" is the right phrase for a passport renewal and
            # a home leave, where the fee IS an embassy's, and nonsense for a
            # hiring package. The rest of the addendum is unchanged and still
            # verified live on those two.
            _whose = (
                "her embassy"
                if service_type in ("passport_renewal", "home_leave")
                else "her nationality"
            )
            briefing_note += (
                "\n\nWe do NOT have a fee on record for a helper of this "
                "nationality. The records name a price for other nationalities; "
                "that price is theirs and not hers. Do not quote it, do not "
                "adapt it, and do not give a range. Say in one short sentence "
                f"that our agent will confirm the cost for {_whose}, and "
                "carry on with the timing and the process. With no figure "
                "there is nothing approximate: never call the cost "
                "approximate (Step 5 item 17)."
            )
        # A replacement inside the package period has a price we hold - the
        # package's replacement and documentation fee. See
        # replacement_package_fee_due; outside it the fee is still deferred.
        if replacement_package_fee_due({**state, "collected_info": collected}):
            briefing_note += REPLACEMENT_PACKAGE_FEE_NOTE.format(
                nationality=_NATIONALITY_NAMES.get(
                    replaced_helper_nationality(state) or "", "not known"
                )
            )
        # Home leave only: book the ticket now and send us a copy, so the agent
        # who picks the case up can submit the embassy paperwork against
        # confirmed dates instead of waiting for them. Agency, 2026-09-17.
        # Appended AFTER the fee addendum deliberately — if we have no price for
        # her nationality that sentence still comes first, and this one is about
        # what the client DOES, which is the end of the message either way.
        # Batch C items 10 and 8: a new hire is not a transfer unless they
        # chose one, and a start sooner than its timeline is said out loud.
        if service_type == "new_hiring" and not wants_a_transfer_helper(collected):
            if HIRE_SOURCE_NOT_TRANSFER:
                briefing_note += NOT_A_TRANSFER_NOTE
            if TIMELINE_MISMATCH and wants_sooner_than_a_new_hire(collected):
                briefing_note += TIMELINE_MISMATCH_NOTE.format(
                    when=str(collected.get("start_timeline")).strip()
                )
        # Batch E item 5: the same for a direct hire whose helper is overseas.
        if (service_type == "direct_hiring" and DIRECT_HIRE_TIMELINE_MISMATCH
                and overseas_start_too_soon(collected)):
            briefing_note += DIRECT_HIRE_TIMELINE_NOTE.format(
                when=str(collected.get("helper_availability")).strip()
            )
        if service_type == "home_leave":
            briefing_note += HOME_LEAVE_TICKET_NOTE
            # Batch E item 3: urgent - flagged once, with no faster promise.
            if LEAVE_DATES_ASKED and urgent_leave(collected):
                briefing_note += URGENT_LEAVE_NOTE
        if leave_by_helper:
            briefing_note += HELPER_HOME_LEAVE_BRIEFING_NOTE

        # ...and if her passport runs out before the renewal could finish, the
        # briefing has to say so rather than print the two numbers one line
        # apart and leave the client to notice. Live 2026-09-17: "in 5 days"
        # answered with "It takes approximately 6 to 8 weeks", twice out of two.
        #
        # Appended LAST, so it lands after the timing line it is about.
        if service_type == "passport_renewal" and _expires_before_we_finish(collected):
            briefing_note += EXPIRING_SOON_NOTE

        # ...and if the passport is HERS, the document list has to be read to
        # the right person. The records say "a copy of your NRIC" meaning the
        # EMPLOYER's, so sent to her unchanged the list asks a Work Permit
        # holder for an NRIC - which is the contradiction the 2026-09-17 entry
        # describes, arriving from the opposite direction. Nothing else about
        # the briefing changes: same timing, same fee, same steps.
        if whose_passport == "sender":
            briefing_note += HELPER_PASSPORT_BRIEFING_NOTE

    # The very first thing this client has ever heard from us. Rule 1 and the
    # stage line in build_system_prompt both call for the introduction, but on a
    # collector turn they compete with COLLECTOR_INSTRUCTION's "ask for that one
    # detail and nothing else", and the introduction is what loses. Live,
    # 2026-09-04 19:39: a first message ("which nationality is the cheapest to
    # hire") was answered with the salary range and the next question, no
    # introduction at all, and the agency flagged that we never declared what we
    # are. Repeating it here, in the instruction that is actually winning, is
    # what makes it stick.
    intro_note = COLLECTOR_INTRO_NOTE if _is_first_contact(state) else ""

    # Opening a qualification: say why, once. Gated on nothing having been asked
    # yet, the same test the small-ticket briefing uses — and the two sets are
    # disjoint, so a flow gets one or the other, never both.
    purpose_note = ""
    purpose = _COLLECTION_PURPOSE.get(service_type or "")
    if purpose and not any(asked.values()):
        purpose_note = (
            f"{chr(10)}{chr(10)}This is the first of several questions, and a client "
            "marched through question after question with no reason given stops "
            "replying — that is the most common way these conversations die. Before "
            "you ask, give them the reason in one short clause: you are asking "
            f"{purpose}. Put it in your own words, not those ones, and say it ONCE "
            "— here, at the top. Never explain yourself again in this conversation, "
            "and never turn it into a preamble you attach to every question."
            + PURPOSE_NOTE_RULES
        )

    # More work than one helper can carry: say so once, then carry on.
    workload_note = ""
    if "workload" not in (state.get("flagged_once") or []) and _heavy_workload(
        collected
    ):
        logger.info(
            "Conversation %s: scope + household size is more than one helper - raising it once",
            state.get("conversation_id"),
        )
        workload_note = (
            f"{chr(10)}{chr(10)}THEY HAVE DESCRIBED MORE WORK THAN ONE HELPER CAN REALISTICALLY "
            "CARRY WELL - a large household together with more than one kind of "
            "work. Say so, plainly and kindly, in a clause or two BEFORE your "
            "next question, and then ask it.\n"
            "- Say the honest thing: one helper covering all of it well is "
            "unlikely, and it is better said now than after she has started.\n"
            "- Ask which way they would rather go: focus her scope on what "
            "matters most to them, or look at more than one helper.\n"
            "- Do NOT refuse them, do not stop collecting, and do not tell them "
            "we cannot help. This is advice, not a rejection.\n"
            "- Quote NO figure of any kind - no salary, no fee, no number of "
            "hours, nothing about what a second helper would cost. A figure "
            "here gets the whole reply thrown away and they lose the advice "
            "with it.\n"
            "- Say it once. Do not raise it again later in this conversation."
        )
        if GENTLE_WORKLOAD_NOTE:
            workload_note = GENTLE_WORKLOAD_INSTRUCTION

    missing_note = (
        MISSING_HELPER_NOTE
        if service_type == ticket_service.MISSING_HELPER and not any(asked.values())
        else ""
    )

    # They stated a requirement rather than answering; say so before asking the
    # next thing. Not conditional on the extractor having found a home for it —
    # the failure this fixes is conversational, and a client whose requirement
    # is silently filed still thinks we ignored them.
    requirement_note = ""
    if _VOLUNTEERED_REQUIREMENT.search(state.get("incoming_text") or ""):
        requirement_note = (
            f"{chr(92)}n{chr(92)}nThe client has just stated a requirement or a house rule of their "
            "own. Acknowledge that one thing in a short clause before your question — "
            "plainly, in your own words, no repeating their sentence back at them and no "
            "promising anything about it — then ask. Do not let it pass without a word, "
            "and do not claim to have read it while responding to something else."
        )

    # An answer that opened no branch is not an answer. Blanked so the
    # disambiguating question is put again rather than the flow collapsing to
    # whatever field happens to be ungated - see _undecidable_gate_keys.
    # Bounded by max_asks through the normal path, so it cannot loop: once the
    # question has been asked its limit it is left alone and the flow moves on.
    for key in _undecidable_gate_keys(service_type, collected):
        field = next(
            (f for f in ticket_service.fields_for(service_type) if f.key == key), None
        )
        if field and asked.get(key, 0) >= field.max_asks:
            continue
        logger.info(
            "Conversation %s: %s=%r opens no branch - asking it again rather than "
            "letting every gated field close",
            state.get("conversation_id"), key, collected.get(key),
        )
        collected.pop(key, None)

    missing = ticket_service.missing_fields(service_type, collected)

    # A field can hold a value and still not be finished — see _unfinished().
    # Put those back at the FRONT: the client raised it a moment ago, and the
    # whole failure being fixed here is asking about something else instead.
    unfinished, follow_up_notes = _unfinished(service_type, collected, asked)
    if unfinished:
        logger.info(
            "Conversation %s: %s answered but not finished — asking again for the "
            "part that is missing",
            state.get("conversation_id"),
            ", ".join(field.key for field in unfinished),
        )
        missing = unfinished + [f for f in missing if f.key not in follow_up_notes]
    # ...and a phone number we just dropped goes to the front, with the reason.
    for key in bad_phone_keys:
        retry = next((f for f in missing if f.key == key), None)
        if retry:
            follow_up_notes[key] = PHONE_RECHECK_NOTE
            missing = [retry] + [f for f in missing if f.key != key]
    # 2 Nov: a helper asking for her own home leave or passport renewal is
    # asked every question as "you" (HELPER_QUESTIONS_SECOND_PERSON).
    if HELPER_QUESTIONS_SECOND_PERSON and (leave_by_helper or whose_passport == "sender"):
        missing = [for_herself(f) for f in missing]
    # CONFIRM_BEFORE_CLOSE: while the details summary waits on the client, a
    # detail a change has just opened ("we have a dog" -> what kind?) is not
    # asked on its own, one by one or in the list - it is in the summary as
    # "Not provided", for them to fill.
    if missing and not switched and _confirm.pending(state, service_type):
        missing = []

    # The lead is opened the moment the client has given a name, not at the end
    # of collection. A client who answers two questions and then stops used to
    # leave nothing behind at all — no lead, no ticket, no record that anyone
    # had enquired. The requirements gathered afterwards are written onto this
    # same row by the ticket node when collection completes.
    lead_fields = await _open_lead_early(state, service_type, collected)

    carry: dict[str, Any] = dict(extracted)
    counts: dict[str, Any] = {}
    if switched:
        # RESET_KEY empties collected_info in the reducer, so the portable facts
        # have to be written back alongside it or they are lost from state even
        # though this turn used them. Anything extracted this turn still wins.
        carry = {**carried_over, **extracted, RESET_KEY: True}
        counts[RESET_KEY] = True

    label = service_label(service_type)
    system_prompt_state = {**dict(state), "collected_info": collected}

    # A complaint's first reply is fixed wording - see app/graph/complaint.py
    # for why, and for the live conversation it replaces. Everything still
    # outstanding is asked for at once, as the agency's own example does,
    # because somebody who is already unhappy should not be walked through a
    # form one question at a time to be heard.
    if service_type == ticket_service.COMPLAINT and missing and not any(asked.values()):
        name = str(collected.get("full_name") or "").strip()
        if name.lower() == UNANSWERED:
            name = ""
        for field in missing:
            counts[field.key] = 1
        logger.info(
            "Conversation %s: complaint opened - asking for %s",
            state.get("conversation_id"),
            ", ".join(field.key for field in missing),
        )
        return {
            **lead_fields,
            "collected_info": carry,
            "service_type": service_type,
            "collected_service": service_type,
            "asked_field_counts": counts,
            "missing_field_keys": [field.key for field in missing],
            "info_complete": False,
            "reply": complaint_opening(
                name, [field.key for field in missing], _is_first_contact(state)
            ),
            "needs_handover": False,
        }

    # She is not from a country we can place her from, and nothing below this
    # point should run: no next question, no completion, no briefing.
    #
    # Agency, 2026-09-11: "The bot should only proceed with the hiring flow if
    # the candidate is from one of these three countries ... If the candidate
    # provides any other country, the bot should clearly respond that we only
    # help candidates from these three countries", and it must then handle her
    # follow-ups - "Why?", "I want a job.", "Can you still help me?"
    #
    # The test runs on EVERY turn rather than once, which is what makes the
    # follow-ups work: `nationality` lives in the checkpoint, so a second and a
    # third message land here too and are answered against the history instead
    # of being met with the refusal again. It also means a correction costs
    # nothing - if she says she is actually Indonesian the extractor updates the
    # field, nationality_state() reads "supported" on the next turn, and the
    # registration carries on with no special case for it anywhere.
    #
    # Deliberately NOT a handover: "we do not recruit from your country" is an
    # answer we hold, and putting it in front of a consultant spends their time
    # to say the thing the bot has already said.
    # Their OWN passport, inside a service that only ever renews a helper's.
    # Answered here rather than collected, for the same reasons the branch
    # below it exists: it is an answer we hold, and a consultant's time spent
    # repeating it is the 2026-09-08 shape of waste.
    #
    # THE RECORDS ARE STRIPPED FROM THIS TURN, and that is the half that is a
    # guard rather than a prompt rule. The retrieved set on a passport-renewal
    # turn contains "approximately $450" and "approximately 3 working days", so
    # `ungrounded_figures` would pass either of them happily - they really are
    # in our records, they are simply the HELPER's embassy fee. With
    # `rag_context` blanked the model is not offered them, and any figure it
    # produces anyway is ungrounded and takes the whole reply with it, leaving
    # the fallback. Grounded is not the same as wanted, which is the
    # FEE_BY_NATIONALITY lesson pointed at a person instead of a country.
    #
    # `history_text` is NOT stripped - the model needs it to answer coherently,
    # and on a conversation where a helper's briefing has already gone out it
    # still carries $450. The note forbids quoting a fee for that reason as
    # well as this one.
    # The refusal, which now fires on EVIDENCE rather than on a guess. It used
    # to mean "you said the passport is yours", and that read a helper out of
    # her own service - the 2026-09-19 defect. It now fires on one of two
    # things: they employ a helper we already hold and are asking about their
    # OWN passport beside hers, or they have told us the passport is theirs and
    # the country it is from is not one of the three embassies we renew
    # through. The second is the only test that tells a Singaporean employer
    # from a Filipino helper, because the two write the same sentence; the
    # first does not need it, because a named helper is the evidence itself.
    #
    # `nationality_code` is the same normalisation the retrieval filter uses,
    # so this refuses exactly where the records could not have answered anyway.
    not_a_helpers_passport = whose_passport == "own"
    if whose_passport == "sender":
        stated = str(collected.get("nationality") or "").strip()
        code = lead_service.nationality_code(stated)
        not_a_helpers_passport = (
            bool(stated)
            and stated.lower() != UNANSWERED
            and (not code or code == "none")
        )
    if service_type in _PASSPORT_SERVICES and (
        not_a_helpers_passport
        # ...and once given, it stays given, so "why not?" lands here rather
        # than being met with the next collection question.
        or (
            "own_passport" in (state.get("flagged_once") or [])
            and _asks_about_own_passport(state, collected)
        )
    ):
        logger.info(
            "Conversation %s: client is asking about their OWN passport, not a "
            "helper's — answering rather than collecting",
            state.get("conversation_id"),
        )
        return {
            **lead_fields,
            "collected_info": carry,
            "service_type": service_type,
            "collected_service": service_type,
            "asked_field_counts": counts,
            "missing_field_keys": [],
            "info_complete": False,
            # Remembered, so "why not?" on the next turn lands here too rather
            # than being met with "May I know your helper's name?".
            "flagged_once": ["own_passport"],
            "reply": await _write(
                {**dict(state), "rag_context": "", "rag_matches": []},
                system_prompt_state,
                OWN_PASSPORT_NOTE,
                fallback=(
                    "The passport renewal we handle is for a domestic helper, "
                    "renewed through her own country's embassy here in "
                    "Singapore - we are not able to renew your own passport. "
                    "Is there anything else I can help you with?"
                ),
                max_sentences=3,
            ),
            "needs_handover": False,
        }

    if service_type in ticket_service.CANDIDATE_SERVICES and (
        ticket_service.nationality_state(collected.get("nationality")) == "unsupported"
    ):
        logger.info(
            "Conversation %s: job seeker's country %r is not one we place from — "
            "explaining rather than collecting",
            state.get("conversation_id"),
            collected.get("nationality"),
        )
        return {
            **lead_fields,
            "collected_info": carry,
            "service_type": service_type,
            "collected_service": service_type,
            "asked_field_counts": counts,
            "missing_field_keys": [],
            "info_complete": False,
            "reply": await _write(
                state,
                system_prompt_state,
                UNPLACEABLE_NATIONALITY_NOTE,
                fallback=(
                    "I'm sorry - we are only able to place helpers from the "
                    "Philippines, Indonesia and Myanmar, so we are not able to "
                    "help you find work here."
                ),
                max_sentences=3,
            ),
            "needs_handover": False,
        }

    # The client asked something while we were collecting. Retrieval now runs
    # before this node on every turn, so the records are in state and the answer
    # can go out with the next question rather than being ignored.
    answer_first = ANSWER_THEN_ASK_INSTRUCTION if client_asked else ""
    if (client_facts.PRICE_DIRECT and client_asked and guards.asks_about_price(state.get("incoming_text") or "")
            and ticket_service.fee_varies_by_nationality(service_type)
            and not lead_service.nationality_in_play(collected, state.get("incoming_text"))):
        answer_first += PRICE_OPTIONS_NOTE
    # Step 5 Batch E item 2: "why this much?" is told what the fee covers.
    if guards.WHY_THE_PRICE_EVERY_PATH and guards.asks_why_the_price(
        state.get("incoming_text") or ""
    ):
        answer_first += guards.PRICE_WHY_NOTE

    # "Tell me about this service" - answered in full before the first
    # question. It REPLACES the short answer and the one-clause overview and
    # purpose notes, which would otherwise each ask for their own opening
    # sentence, and the two route notes, which forbid quoting a timeline that
    # this instruction says to give - labelled, for each route.
    overview = enquiry_overview_due(state)
    if overview:
        nat_known = _known_nationality(state)
        answer_first = ENQUIRY_OVERVIEW_NOTE + FEE_ANSWER_NOTE
        if ticket_service.fee_varies_by_nationality(service_type):
            nat = lead_service.nationality_in_play(
                collected, state.get("incoming_text")
            )
            if not nat:
                # ...a how-to is answered with the process, not a price list.
                answer_first += (PRICE_OPTIONS_NOTE if client_facts.PRICE_DIRECT
                                 and guards.asks_about_price(state.get("incoming_text") or "") else FEE_NEEDS_NATIONALITY_NOTE)
            elif not ticket_service.fee_is_known_for(service_type, nat):
                answer_first += FEE_NOT_HELD_FOR_NATIONALITY_NOTE
        how_to = client_facts.KB_GAP_NOT_FOR_SERVICES and client_facts.asks_how_to(
            state.get("incoming_text") or "")
        if how_to:
            answer_first = answer_first.replace(FEE_NEEDS_NATIONALITY_NOTE, "") + HOW_TO_NOTE
        small_ticket_note = purpose_note = nationality_note = location_note = ""
        if _ROUTE_BY_NATIONALITY.get(service_type or "") and not nat_known:
            answer_first += OVERVIEW_ROUTE_NOTE
        logger.info(
            "Conversation %s: client asked to hear about %s - answering in full "
            "before the first question",
            state.get("conversation_id"),
            service_type,
        )

    # ...but the full step-by-step is the CLOSING message, not this one.
    #
    # Live, 2026-09-11: a job seeker asked "can you please tell me the further
    # process" at the last question and got a compressed, out-of-order version
    # of the briefing with the next question tacked on the end - then got the
    # real briefing one turn later. She was told the process twice and the first
    # telling was the wrong one. The agency: "the bot should not provide this
    # process prematurely".
    #
    # Removing the three trailing fields is what mostly closes this (the
    # briefing now follows the salary question directly); this covers her
    # asking it earlier. A DOCUMENTS question is deliberately excluded - what
    # she has to provide is answerable at any point, and answering it is its own
    # agency instruction from 2026-09-10.
    message = state.get("incoming_text") or ""
    if (
        answer_first
        and service_type in ticket_service.CANDIDATE_SERVICES
        and asks_for_process(message)
        and not asks_for_documents(message)
    ):
        answer_first += CANDIDATE_PROCESS_COMES_LAST_NOTE

    # The greeting and the AI disclosure are two sentences before a single
    # question has been asked, so a two-sentence budget deletes the question
    # itself. Live, 2026-09-02 19:25: "I need a helper" was answered with
    # "Good Evening! I'm Claire, Ming Hwee's AI assistant." and nothing else —
    # the client had to send "I need helper" again to get a question out of us.
    # It is a coin flip on punctuation: written "Good Evening, I'm Claire..."
    # that is one sentence and the question survives; written with an
    # exclamation mark it is two and clamp_reply cuts the question off.
    first_contact = _is_first_contact(state)

    # Every remaining question is about HER, not about somebody she employs.
    # Without this the model does what it did on home leave (2026-09-18): it
    # rewords the employer's questions for whoever is in front of it and the
    # flow never notices whose answers it is collecting.
    helper_passport_note = (
        HELPER_OWN_PASSPORT_NOTE if whose_passport == "sender" else ""
    )
    if leave_by_helper:
        helper_passport_note = HELPER_OWN_LEAVE_NOTE
    if (
        service_type == "home_leave"
        and asked.get("nationality")
        and not str(collected.get("nationality") or "").strip()
        and _SINGAPORE.search(state.get("incoming_text") or "")
    ):
        helper_passport_note += SINGAPORE_NOT_HOME_NOTE

    # Step 6c: how the questions come. Read the answer to the offer first,
    # then either offer it (once), send them all, or carry on one by one.
    style = state.get("question_style") or ""
    style_update: dict[str, Any] = {}
    if style == "offered":
        style = chosen_style(state.get("incoming_text") or "")
        style_update = {"question_style": style}
        logger.info("Conversation %s: question style chosen - %s",
                    state.get("conversation_id"), style)
    elif switches_to_all(style, state.get("incoming_text") or ""):
        style = "all"
        style_update = {"question_style": "all"}
        logger.info("Conversation %s: client switched to all questions at once",
                    state.get("conversation_id"))
    # A gentle workload line no longer stops the list (it leads it instead).
    workload_blocks = bool(workload_note) and not (GENTLE_WORKLOAD_NOTE and style == "all")
    # 2026-10-30: the client asked what our last question meant - that same
    # question goes first again, with its subject (CLARIFY_REASKS_PENDING).
    pending_key = (state.get("last_question") or {}).get("key") if isinstance(
        state.get("last_question"), dict) else None
    if (CLARIFY_REASKS_PENDING and missing and asks_what_we_meant(state.get("incoming_text") or "")):
        by_key = {f.key: f for f in missing}
        pending = by_key.get(pending_key) or missing[0]
        missing = [pending] + [f for f in missing if f.key != pending.key]
        answer_first = (answer_first or ANSWER_THEN_ASK_INSTRUCTION) + CLARIFY_NOTE.format(
            question=pending.question or pending.label)
    if not_an_answer:
        if missing and missing[0].key == pending_key:
            missing = missing[1:] + [missing[0]]
        answer_first = (answer_first or "") + NOT_AN_ANSWER_NOTE
    plain_turn = not (answer_first or overview or workload_blocks or follow_up_notes)
    client_name = str(collected.get("full_name") or "").strip()
    # Change 2 (15 Nov): an employer has just answered the help-type question.
    empathy_due = bool(
        EMPATHY_ACK_ENABLED
        and service_type in _EMPATHY_SERVICES
        and missing
        and plain_turn
        and asked.get("requirement")
        and str(extracted.get("requirement") or "").strip()
        and not str(previous.get("requirement") or "").strip()
        and client_name
        and client_name != UNANSWERED
    )
    # Dec 2026 FIX 7: the new-hire answer to "What would you mainly need help
    # with" gets Thomas's message, then the first question that fits it.
    if (INTAKE_MSG_V2_ENABLED and service_type == "new_hiring" and missing and plain_turn
            and style != "all" and asked.get("requirement")
            and str(extracted.get("requirement") or "").strip() not in ("", UNANSWERED)
            and not str(previous.get("requirement") or "").strip()):
        first_name = (client_name.split()[0] if client_name and client_name != UNANSWERED else "")
        next_field = missing[0]
        empathy = await intake_empathy(state.get("incoming_text") or "", first_name)
        reply = INTAKE_MESSAGE.format(
            name=first_name or "", empathy=f" {empathy}" if empathy else "",
            need=intake_need(collected.get("requirement"), state.get("incoming_text") or ""),
            question=intake_first_question(next_field),
        ).replace("Thanks for sharing, .", "Thanks for sharing.")
        counts[next_field.key] = 1
        logger.info("Conversation %s: the intake message, then '%s'",
                    state.get("conversation_id"), next_field.key)
        return {
            **lead_fields,
            "collected_info": carry,
            "service_type": service_type,
            "collected_service": service_type,
            "asked_field_counts": counts,
            "missing_field_keys": [field.key for field in missing],
            "info_complete": False,
            "reply": reply,
            "last_question": {"key": next_field.key, "text": reply, "partner": None},
            "question_style": style or "one",
            "needs_handover": bool(state.get("needs_handover")),
        }

    # The reply that thanks them for their name: the name became known on this
    # turn (record_name_note) - or, for a name from our records, which is known
    # before Claire has spoken, the turn after her first question.
    name_turn = bool(record_name_note) or (
        bool(str(state.get("record_name") or "").strip())
        and sum(v for v in asked.values() if isinstance(v, int)) == 1
    )
    # Batch G G2: a welcome back or a confirmation due on this turn goes
    # first; the offer is made on the following turn (one ask so far), and
    # only if 4+ questions are still outstanding.
    confirm_first = bool(missing) and (
        (missing[0].key == "helper_name" and bool(known_helpers_for(state, service_type))
         and not asked.get("helper_name"))
        or (missing[0].key == "full_name" and bool(candidate_on_file(state, service_type))
            and not asked.get("full_name"))
    )
    welcome_first = WELCOME_BEFORE_STYLE_OFFER and (bool(returning_note) or confirm_first)
    after_welcome = (
        WELCOME_BEFORE_STYLE_OFFER
        and sum(v for v in asked.values() if isinstance(v, int)) == 1
        and existing_client(state)
    )
    min_missing = STYLE_OFFER_AFTER_WELCOME_MIN_MISSING if after_welcome else 2
    if after_welcome:
        name_turn = True
    if (
        missing
        and not welcome_first
        and not style
        and plain_turn
        and name_turn
        and service_type in style_offer_services()
        and not first_contact
        and client_name
        and client_name != UNANSWERED
        and len(missing) >= min_missing
        and not mainly_non_english(state.get("incoming_text") or "")
    ):
        first_name = client_name.split()[0]
        if INTAKE_MSG_V2_ENABLED:
            # Dec 2026 FIX 7: no intro line. New hire asks what help they need
            # in Thomas's words; the other services get the same structure.
            next_field = missing[0]
            if service_type == "new_hiring" and next_field.key == "requirement":
                reply = f"Thanks {first_name}. {INTAKE_HELP_QUESTION}"
            elif service_type == "new_hiring":
                reply = INTAKE_MESSAGE.format(
                    name=first_name, empathy="",
                    need=intake_need(collected.get("requirement"), state.get("incoming_text") or ""),
                    question=intake_first_question(next_field))
            else:
                if next_field.key == "household":
                    follow = household_follow_up(state, missing)
                    if follow:
                        next_field = dataclasses.replace(next_field, question=follow)
                purpose = INTRO_V2_PURPOSE.get(service_type) or INTRO_V2_PURPOSE["new_hiring"]
                reply = INTAKE_OTHER_MESSAGE.format(name=first_name, purpose=purpose,
                                                    question=next_field.question)
            counts[next_field.key] = 1
            logger.info("Conversation %s: intake line, then '%s' for %s",
                        state.get("conversation_id"), next_field.key, service_type)
            return {
                **lead_fields,
                "collected_info": carry,
                "service_type": service_type,
                "collected_service": service_type,
                "asked_field_counts": counts,
                "missing_field_keys": [field.key for field in missing],
                "info_complete": False,
                "reply": reply,
                "last_question": {"key": next_field.key, "text": reply, "partner": None},
                "question_style": "one",
                "needs_handover": bool(state.get("needs_handover")),
            }
        if INTRO_V2_ENABLED:
            # Change 1: Claire's line, then the next question in the same message.
            # The question as the fallback would ask it (its own written text, a
            # pair joined), so nothing about WHICH question comes next moves.
            next_field = missing[0]
            if next_field.key == "household":
                follow = household_follow_up(state, missing)
                if follow:
                    next_field = dataclasses.replace(next_field, question=follow)
            partner = ticket_service.paired_field(next_field, missing, collected)
            if NO_NATIONALITY_WITH_NAME and next_field.key == "helper_name":
                partner = None  # the name question asks the name only, as below
            question = (f"{next_field.question} {partner.question}" if partner
                        else next_field.question)
            from_records = not record_name_note and bool(str(state.get("record_name") or "").strip())
            reply = f"{intro_v2_line(service_type, first_name, from_records)}\n\n{question}"
            counts[next_field.key] = 1
            if partner:
                counts[partner.key] = 1
            logger.info("Conversation %s: intro line, then '%s' (one at a time) for %s",
                        state.get("conversation_id"), next_field.key, service_type)
            return {
                **lead_fields,
                "collected_info": carry,
                "service_type": service_type,
                "collected_service": service_type,
                "asked_field_counts": counts,
                "missing_field_keys": [field.key for field in missing],
                "info_complete": False,
                "reply": reply,
                "last_question": {"key": next_field.key, "text": reply,
                                  "partner": partner.key if partner else None},
                "question_style": "one",
                "needs_handover": bool(state.get("needs_handover")),
            }
        logger.info("Conversation %s: offering the question style for %s",
                    state.get("conversation_id"), service_type)
        return {
            **lead_fields,
            "collected_info": carry,
            "service_type": service_type,
            "collected_service": service_type,
            "asked_field_counts": counts,
            "missing_field_keys": [field.key for field in missing],
            "info_complete": False,
            "reply": f"Thanks, {first_name}. {QUESTION_STYLE_OFFER_TEXT}",
            "question_style": "offered",
            "needs_handover": bool(state.get("needs_handover")),
        }
    if missing and style == "all" and plain_turn and service_type in style_offer_services():
        first_list = bool(style_update)
        follow = None if first_list else household_follow_up(state, missing)
        lead = WORKLOAD_LINE if workload_note else ""
        reply, keys = all_questions_message(
            missing, collected, first=first_list,
            overrides={"household": follow} if follow else None, lead=lead,
        )
        for key in keys:
            counts[key] = 1
        logger.info("Conversation %s: asking %d question(s) at once for %s",
                    state.get("conversation_id"), len(keys), service_type)
        return {
            **lead_fields,
            "collected_info": carry,
            "service_type": service_type,
            "collected_service": service_type,
            "asked_field_counts": counts,
            "missing_field_keys": [field.key for field in missing],
            "info_complete": False,
            "reply": reply,
            "last_question": {"key": keys[0], "text": reply,
                              "lines": list_line_keys(missing, collected)},
            "needs_handover": bool(state.get("needs_handover")),
            "flagged_once": ["workload"] if lead else [],
            **style_update,
        }

    if missing:
        next_field = missing[0]
        # 2026-10-29: the household half they already told us is not asked again.
        if next_field.key == "household":
            follow = household_follow_up(state, missing)
            if follow:
                import dataclasses
                next_field = dataclasses.replace(next_field, question=follow)
        # Step 6 part 1: a second, closely related field asked in the same
        # sentence - only the next one, only the one next_field names, only
        # when both gates are decided. None while no Field sets ask_with.
        partner = ticket_service.paired_field(next_field, missing, collected)
        previous = last_bot_line(state.get("history_text", ""))
        # The question our last message put is CLOSED when the field we ask now
        # has never been asked: the previous one was answered (or given up on),
        # which is the only way the queue moves on. A re-ask of the SAME field -
        # an unfinished answer, an undecidable gate - has a count already and is
        # deliberately left out.
        #
        # Live, 2026-09-23, conversation 1687: "Are there any other house rules
        # or preferences I should note...?" -> "no using phones after 10pm..."
        # -> "Any other house rules or preferences I should note?". The rule was
        # filed and the collector was asking how they heard about us; the model
        # asked the open-ended question again instead, and the client called it
        # a glitch. 1 run in 26 on the live state - an "anything else?" invites
        # another "anything else?" - so it is said here AND checked in _write.
        previous_answered = bool(previous) and not asked.get(next_field.key)
        closed_note = (
            f'\n\nYour last message asked: "{previous}" The client has answered '
            "it and that question is now CLOSED. Do not ask it again in any "
            'form - not reworded, not shortened, and not as "any other...?" or '
            '"anything else?". Acknowledge their answer briefly if it needs '
            "it, then ask only the question below."
            if previous_answered and not not_an_answer
            else ""
        )
        if partner and closed_note:  # Step 6: the pair is asked, not one question
            closed_note = closed_note.replace(
                "ask only the question below.", "ask only the two details below, together."
            )
        # Dec 2026 FIX 3: asked once already and the answer did not fit - the
        # second ask is put differently (and the third never happens).
        second_ask = bool(
            _corrections.CORRECTION_GUARD_ENABLED
            and next_field.key == pending_key
            and int(asked.get(next_field.key, 0) or 0) == 1
        )
        # A helper we know they have is CONFIRMED, not asked for - on the first
        # ask only. If they say it is someone else, the second ask is the
        # field's own plain question.
        offer = known_helpers_for(state, service_type)
        helper_note = (
            helper_confirm_note(offer, _CONFIRM_LABELS.get(service_type, label))
            if next_field.key == "helper_name" and offer and not asked.get("helper_name")
            else ""
        )
        candidate_note = (
            candidate_name_note(candidate_record_name(state))
            if next_field.key == "full_name" and candidate_on_file(state, service_type)
            and not asked.get("full_name")
            else ""
        )
        instruction = (
            COLLECTOR_INSTRUCTION.format(
                service_label=label,
                field_label=next_field.label,
                field_guidance=_field_guidance(service_type, collected, next_field),
                previous_message=previous or "(this is your first message)",
            )
            + helper_note
            + candidate_note
            + dropped_note
            + intro_note
            + recognised_note
            + small_ticket_note
            + nationality_note
            + location_note
            + helper_passport_note
            + purpose_note
            + missing_note
            + returning_note
            + record_name_note
            + workload_note
            + requirement_note
            + closed_note
            + (_corrections.REPHRASE_NOTE if second_ask else "")
            + follow_up_notes.get(next_field.key, "")
            + (rest_day_note or (
                REST_DAY_RULE_NOTE.format(rule=rest_day_rule) if rest_day_rule else ""
            ))
            + answer_first
            + (COMPLAINT_COLLECT_NOTE if service_type == ticket_service.COMPLAINT else "")
            + (PAIRED_QUESTION_NOTE.format(
                label=partner.label,
                guidance=_field_guidance(service_type, collected, partner),
            ) if partner else "")
            + (EMPATHY_ACK_NOTE.format(first_name=client_name.split()[0]) if empathy_due else "")
        )
        if next_field.optional:
            # §2 step 4 / §23.6: asked once, and a no is taken as an answer.
            instruction += (
                "\n\nThis one is optional. Ask lightly, once. If they say no, do not "
                "have it, or simply move past it, accept that without comment and "
                "never raise it again."
            )
        # If generation degenerates, fall back to the field's own hand-written
        # question from SERVICE_FIELDS — less warm, but always correct.
        async def _reply_once() -> str:
            return await _write(
            # The rule's own row is grounding for this one turn, so its date is
            # not binned as an invented figure (Batch C item 7).
            {**dict(state), "rag_context": (state.get("rag_context") or "") + "\n" + rest_day_rule}
            if rest_day_rule else state,
            system_prompt_state,
            instruction,
            fallback=(f"{next_field.question} {partner.question}" if partner
                      else next_field.question),
            # Answering their question and then asking ours does not fit in two,
            # and neither does introducing yourself before asking anything.
            # Four only where all three are genuinely required: the
            # introduction, the answer to what they asked, and our question.
            # An overview is a lead-in, a timeline, a list of steps, the costs
            # and the question - clamp_reply counts every step as a sentence.
            max_sentences=22
            if overview
            else 4
            if (first_contact and (answer_first or missing_note))
            else 3
            if (answer_first or first_contact or small_ticket_note or purpose_note
                or nationality_note or location_note or record_name_note
                or missing_note or empathy_due)
            else 2,
            withhold_cost=service_type in kb_rules.cost_withheld_services(),
            # The SAME filtered tuple the question was built from. If these
            # two ever disagree the model is told to offer a figure and then
            # binned by ungrounded_figures for offering it (2026-09-09 D).
            grounded_options=_effective_options(next_field, collected) + (
                _effective_options(partner, collected) if partner else ()
            ),
            previous_answered=previous_answered,
            stepped=overview,
        )
        reply = await _reply_once()
        # A how-to answered without its steps ("the timeline depends...") is
        # written once more; the second answer stands.
        if (overview and client_facts.KB_GAP_NOT_FOR_SERVICES and state.get("rag_matches")
                and client_facts.asks_how_to(state.get("incoming_text") or "")
                and not re.search(r"(?m)^\s*2\.\s", reply or "")):
            logger.info("Conversation %s: the how-to answer had no steps - writing it once more",
                        state.get("conversation_id"))
            reply = await _reply_once()
        if overview:
            reply = _question_on_its_own_line(reply)
        if helper_note and ASK_ONCE_ABOUT_KNOWN_HELPER:
            reply = one_mention_of_known_helper(
                reply, [h["helper_name"] for h in offer]
            )
        # Batch C item 6: the reply asks the question it was meant to ask. Not
        # on a turn whose note asks something else on purpose (the workload
        # advice, a route question while her nationality or location is
        # unknown).
        if REPLY_ASKS_ITS_QUESTION and not (workload_note or nationality_note or location_note
                                            or candidate_note):
            reply = with_the_question_asked(reply, next_field)
        # Section 9.44: one question mark. A pair that will not merge falls
        # back to asking only the first field.
        if not overview:
            reply = one_question_mark(reply, next_field.question)
        # "may I know the helper's full name and nationality" - then the
        # nationality asked again. The name question asks the name only.
        if (NO_NATIONALITY_WITH_NAME and next_field.key == "helper_name"
                and _ASKS_NATIONALITY.search(reply or "")):
            reply = next_field.question
        reply = without_perfect_lead_in(reply)
        if second_ask and _same_question(reply, previous) and not (
                overview and client_facts.KB_GAP_NOT_FOR_SERVICES):
            reply = f"{_SORRY_UNCLEAR} {reply}"
        if empathy_due:
            # Change 2: "Thanks <name>." first; the fixed fallback when the
            # model failed, assumed something, or said "I understand".
            first_name = client_name.split()[0]
            fixed_q = (f"{next_field.question} {partner.question}" if partner
                       else next_field.question)
            if (not (reply or "").strip() or (reply or "").strip() == fixed_q.strip()
                    or FALLBACK_QUESTION in reply
                    or empathy_ack_assumes(reply, state.get("incoming_text") or "")):
                logger.info("Conversation %s: acknowledgement fell back to the fixed line",
                            state.get("conversation_id"))
                reply = empathy_fallback(first_name, fixed_q)
            elif not re.match(r"\s*thanks?\b", reply, re.I):
                reply = f"Thanks {first_name}. {reply.lstrip()}"
        if (HOUSEHOLD_NEGATION_FIX_ENABLED and _SPOUSE_IN_REPLY.search(reply or "")
                and denies_a_spouse(_client_words(state))):
            logger.info("Conversation %s: the reply named a spouse the client said they do "
                        "not have - sent the field's question", state.get("conversation_id"))
            reply = (f"{next_field.question} {partner.question}" if partner
                     else next_field.question)
        if overview and (reply or "").strip() == (next_field.question or "").strip():
            logger.error(
                "Conversation %s: the %s overview was discarded by a guard - the "
                "client got the bare question instead",
                state.get("conversation_id"),
                service_type,
            )
        counts[next_field.key] = 1
        if partner:
            counts[partner.key] = 1
            logger.info(
                "Conversation %s asking '%s' together with '%s'",
                state.get("conversation_id"), partner.key, next_field.key,
            )
        logger.info(
            "Conversation %s collecting '%s' for %s (attempt %d, %s field(s) outstanding)",
            state.get("conversation_id"),
            next_field.key,
            service_type,
            asked.get(next_field.key, 0) + 1,
            len(missing),
        )
        return {
            **lead_fields,
            "collected_info": carry,
            # The resolved service, so the ticket and lead use the flow that
            # actually ran rather than the raw classification.
            "service_type": service_type,
            "collected_service": service_type,
            "asked_field_counts": counts,
            "missing_field_keys": [field.key for field in missing],
            "info_complete": False,
            "reply": reply,
            # What was just asked, so the next turn can tell whether it was
            # ever SENT - see _uncount_undelivered_question.
            "last_question": {"key": next_field.key, "text": reply,
                              "partner": partner.key if partner else None},
            "needs_handover": bool(state.get("needs_handover")),
            # Said once - _merge_unique accumulates, _TURN_RESET leaves it
            # alone. Recorded ONLY when the reply is not the bare fallback,
            # for the reason briefing_lost exists (2026-09-08): a note a
            # guard threw away must be tried again, not filed as delivered.
            "flagged_once": passport_flags + pushback_flag + (
                ["workload"]
                if workload_note
                and (reply or "").strip() != (next_field.question or "").strip()
                else []
            ),
        }

    # Dec 2026 FIX 8 (ALL_AT_ONCE_FIX): before the closing summary of an
    # all-at-once collection, every required field. One that went unanswered
    # after being asked only once (a reply to the list that skipped it) is asked
    # once more, all together in one message; then the collection closes either
    # way. Never a third ask: a field asked twice already is left as it is.
    if (ALL_AT_ONCE_FIX_ENABLED and style == "all"
            and "final_check" not in (state.get("flagged_once") or [])
            and not (_confirm.pending(state, service_type) and not switched)):
        lacking = [
            f for f in ticket_service.applicable_fields(service_type, collected)
            if not f.optional and str(collected.get(f.key) or "").strip() == UNANSWERED
            and int(asked.get(f.key, 0) or 0) <= 1
        ]
        if lacking:
            reply = (lacking[0].question if len(lacking) == 1
                     else all_questions_message(lacking, collected, first=False)[0])
            logger.info("Conversation %s: before the summary, asking once more for %s",
                        state.get("conversation_id"), ", ".join(f.key for f in lacking))
            keys = [f.key for f in lacking]
            return {
                **lead_fields,
                "collected_info": {**{k: v for k, v in carry.items() if k not in keys},
                                   CLEAR_KEY: keys},
                "service_type": service_type,
                "collected_service": service_type,
                "asked_field_counts": {**counts, **{k: 1 for k in keys}},
                "missing_field_keys": keys,
                "info_complete": False,
                "reply": reply,
                "last_question": {"key": keys[0], "text": reply,
                                  "lines": [[k] for k in keys] if len(keys) > 1 else None},
                "needs_handover": bool(state.get("needs_handover")),
                "flagged_once": ["final_check"],
            }

    # 16 Dec 2026 (CONFIRM_BEFORE_CLOSE): everything is in, so the client sees
    # what we have and confirms it before the closing message and the ticket.
    # A yes falls through to the closing exactly as before; a change is applied
    # and the list shown again (two rounds at most); on the third change the
    # request closes with a note on the ticket. See app/graph/confirm.py.
    confirmation_update: dict[str, Any] = {}
    if (_confirm.CONFIRM_BEFORE_CLOSE_ENABLED and service_type in _confirm.CONFIRM_SERVICES
            and ticket_service.fields_for(service_type)
            and not _confirm.confirmed(state, service_type)):
        conf = _confirm.pending(state, service_type) if not switched else None
        message = state.get("incoming_text") or ""
        rounds = int((conf or {}).get("changes") or 0)
        confirm_fixed = {"reply_is_fixed": True}

        def _confirm_turn(reply: str, record: dict[str, Any], fixed: bool = True) -> dict[str, Any]:
            return {
                **lead_fields,
                "collected_info": carry,
                "service_type": service_type,
                "collected_service": service_type,
                "asked_field_counts": counts,
                "missing_field_keys": [],
                "info_complete": False,
                "reply": reply,
                "last_question": {"key": "", "confirm": True, "text": reply},
                "needs_handover": bool(state.get("needs_handover")),
                "flagged_once": passport_flags,
                "confirmation": record,
                **(confirm_fixed if fixed else {}),
            }

        changed = _confirm.changed_keys(service_type, previous, collected) if conf else []
        collected, carry = dict(collected), dict(carry)
        said_bucket = _SAID_THIS_TURN.get()
        said = {**(state.get("said_info") or {}), **(said_bucket or {})}

        def _keep_said(updates: dict[str, Any]) -> None:
            if updates:
                said.update(updates)
                if said_bucket is not None:
                    said_bucket.update(updates)

        ask = (conf or {}).get("ask") if isinstance((conf or {}).get("ask"), dict) else None
        if conf is not None and ask and (_confirm.confirms(message) or _confirm.denies(message)):
            # The one question a count correction raised ("Is your household now 7 people?").
            # Anything the extractor read into the yes or no is not a change.
            for key in changed:
                collected[key] = previous.get(key)
                carry.pop(key, None)
            record = {k: v for k, v in conf.items() if k != "ask"}
            if _confirm.confirms(message):
                collected[ask["key"]] = carry[ask["key"]] = ask["value"]
                reply = _confirm.summary_message(service_type, collected, asked,
                                                 lead=_confirm.UPDATED, said=said)
            else:
                reply = _confirm.summary_message(service_type, collected, asked,
                                                 lead=_confirm.LEFT_AS_IT_WAS, said=said)
            return _confirm_turn(reply, record)
        if conf is not None and ask:
            conf = {k: v for k, v in conf.items() if k != "ask"}
        if conf is None:
            # The last answer is in: the list, once. A question asked with it is
            # answered first.
            answer = ""
            if client_asked:
                answer = await _write(state, system_prompt_state, _CONFIRM_ANSWER_INSTRUCTION,
                                      fallback="", max_sentences=2)
            summary = _confirm.summary_message(service_type, collected, asked, said=said)
            logger.info("Conversation %s: %s complete - showing the details to confirm",
                        state.get("conversation_id"), service_type)
            return _confirm_turn(f"{answer.strip()}\n\n{summary}" if answer.strip() else summary,
                                 {"service": service_type, "status": "pending", "changes": 0},
                                 fixed=not answer.strip())
        if _confirm.confirms(message):
            # A bare yes closes with the details exactly as shown: anything the
            # extractor read into "yes" or "ok" is not a change the client made.
            for key in changed:
                collected[key] = previous.get(key)
                carry.pop(key, None)
            confirmation_update = {"confirmation": {**conf, "status": "confirmed"}}
            logger.info("Conversation %s: the client confirmed the %s details - closing",
                        state.get("conversation_id"), service_type)
        elif changed:
            rounds += 1
            # A count correction keeps the details the client did not change and
            # moves the same count in any other detail that states it.
            rec = _confirm.reconcile(service_type, previous, collected, changed, said,
                                     before_said=state.get("said_info") or {})
            for key, value in rec["values"].items():
                collected[key] = carry[key] = value
            _keep_said(rec["said"])
            if rec["values"]:
                logger.info("Conversation %s: count correction carried into %s",
                            state.get("conversation_id"), ", ".join(rec["values"]))
            if rec["ask"] and rounds <= _confirm.MAX_CHANGE_ROUNDS:
                return _confirm_turn(_confirm.ASK_HOUSEHOLD.format(value=rec["ask"]["value"]),
                                     {**conf, "changes": rounds, "ask": rec["ask"]})
            if rounds > _confirm.MAX_CHANGE_ROUNDS:
                carry = {**carry, _confirm.NOTE_KEY: _confirm.LOOP_NOTE}
                collected = {**collected, _confirm.NOTE_KEY: _confirm.LOOP_NOTE}
                confirmation_update = {"confirmation": {**conf, "status": "confirmed",
                                                        "changes": rounds}}
                logger.info("Conversation %s: a third round of changes to %s - applied, "
                            "closing with a note for the team", state.get("conversation_id"),
                            service_type)
            else:
                logger.info("Conversation %s: the client changed %s - showing the list again",
                            state.get("conversation_id"), ", ".join(changed))
                lead = (_confirm.ALSO_UPDATED.format(label=" and ".join(rec["also"]))
                        if rec["also"] else _confirm.UPDATED)
                return _confirm_turn(
                    _confirm.summary_message(service_type, collected, asked, lead=lead, said=said),
                    {**conf, "changes": rounds})
        elif client_asked:
            answer = await _write(state, system_prompt_state, _CONFIRM_ANSWER_INSTRUCTION,
                                  fallback="", max_sentences=2)
            reply = f"{answer.strip()}\n\n{_confirm.QUESTION}" if answer.strip() else _confirm.QUESTION
            return _confirm_turn(reply, conf, fixed=not answer.strip())
        elif _confirm.denies(message):
            return _confirm_turn(_confirm.WHAT_TO_CHANGE, conf)
        else:
            return _confirm_turn(_confirm.QUESTION, conf)

    # A service that asks nothing at all (direct hiring, a supplier offering a
    # helper) has not "got everything it needs" — it never wanted anything. Told
    # otherwise, the model filled the gap by inventing a question and then went
    # silent behind the handover, which is what a job seeker saw: asked for her
    # name and country, then nothing.
    if not ticket_service.fields_for(service_type):
        instruction_template = ACKNOWLEDGE_ONLY_INSTRUCTION
        fallback = FALLBACK_ACKNOWLEDGEMENT
    elif service_type in ENQUIRY_SERVICES:
        instruction_template = FEE_HANDOVER_INSTRUCTION
        fallback = FALLBACK_CLOSING
    else:
        instruction_template = HANDOVER_CLOSER_INSTRUCTION
        fallback = FALLBACK_CLOSING
    instruction = instruction_template.format(
        service_label=label,
        enquiry_label="our fees" if service_type == "fee_enquiry" else "helper salary",
    ) + dropped_note + briefing_note + answer_first
    # A complaint closes on fixed wording with its reference number, which
    # ticket_creator fills in once the ticket exists; this is what goes out if
    # that ticket cannot be created. See app/graph/complaint.py.
    complaint_name = str(collected.get("full_name") or "").strip()
    # Direct hire: the summary is built from the fees document, not written by
    # the model (DIRECT_HIRE_FIXED_SUMMARY, 2026-10-30), in English only.
    # Replacement likewise (REPLACEMENT_FIXED_SUMMARY, 2026-10-30).
    fixed_builder = (
        direct_hire_summary if DIRECT_HIRE_FIXED_SUMMARY and service_type == "direct_hiring"
        else replacement_summary if REPLACEMENT_FIXED_SUMMARY and service_type == "replacement"
        else None
    )
    fixed_summary = (
        fixed_builder(collected)
        if fixed_builder
        and (ticket_service.briefing_due(service_type, collected, state.get("briefed_services"))
             or closing_due_now) and not briefing_waits
        and not mainly_non_english(" ".join(
            [state.get("incoming_text") or ""]
            + [line[len("Client:"):] for line in (state.get("history_text") or "").splitlines()
               if line.startswith("Client:")]))
        else ""
    )
    # 16 Dec 2026 (CANDIDATE_CLOSE_V2): a job seeker's registration closes on
    # two fixed messages - what to send us, then what happens next with her
    # reference (ticket_creator writes it in). English only; a candidate mainly
    # not writing English keeps the documents request and the model's closing.
    if (_candidate_close.CANDIDATE_CLOSE_V2_ENABLED
            and service_type == ticket_service.CANDIDATE_HIRING and not briefing_waits
            and not mainly_non_english(" ".join(
                [state.get("incoming_text") or ""]
                + [line[len("Client:"):] for line in (state.get("history_text") or "").splitlines()
                   if line.startswith("Client:")]))):
        logger.info("Conversation %s finished collection for %s (fixed closing): %s",
                    state.get("conversation_id"), service_type,
                    ticket_service.summarize(service_type, collected))
        return {
            **lead_fields,
            "collected_info": carry,
            "service_type": service_type,
            "collected_service": service_type,
            "asked_field_counts": counts,
            "missing_field_keys": [],
            "info_complete": True,
            "reply": _candidate_close.message_2(None),
            "lead_replies": [_candidate_close.MESSAGE_1],
            "reply_is_fixed": True,
            "flagged_once": passport_flags,
            "briefed_services": [service_type],
            **confirmation_update,
        }
    # It needs no retrieved records, so it is a briefing even when none came back.
    briefing_due = briefing_due or bool(fixed_summary)
    reply = fixed_summary if fixed_summary else complaint_closing(
        "" if complaint_name.lower() == UNANSWERED else complaint_name, None
    ) if service_type == ticket_service.COMPLAINT else await _write(
        state,
        system_prompt_state,
        instruction,
        fallback=fallback,
        # The closing message is three things by design (§8): thank them, say a
        # live agent will connect, offer to help with anything else. At two, the
        # offer was the sentence that got cut — live, 2026-09-02 19:18, the log
        # reads: kept "...a live agent will connect with you shortly.", dropped
        # "In the meantime, is there anything else I can help you with?" — and
        # the client was left at a dead end straight after a handover.
        #
        # ...unless this is the turn that also explains the whole service, which
        # is a heading, a timing, a cost, a lead-in and a document list, a
        # second lead-in and the client's own next steps, and then the handover
        # close. clamp_reply masks the list MARKER's full stop but not the one
        # at the end of a step, so every step still counts as a sentence - two
        # lists of five is ten of the budget before a word of prose.
        max_sentences=20 if briefing_due else 3,
        stepped=briefing_due,
        # Found 2026-09-19 while giving `new_hiring` its closing briefing: this
        # is the ONLY _write call in the collector with no cost guard on it,
        # and it is the one message that talks about price by construction -
        # SERVICE_BRIEFING_NOTE requires a cost section. Four services in
        # COST_WITHHELD_SERVICES now brief at the end, so four closing messages
        # were relying on the prompt alone for the rule the agency gave by name
        # on 2026-09-04. The same "wired into two paths and never the third"
        # shape as `blocked_topic_responder` on 2026-09-10.
        #
        # Lifted for a replacement inside its package period (2026-10-09): that
        # fee is one the agency gave us, and the package wording ("the package
        # includes 2 replacements") is exactly what the guard swaps out.
        withhold_cost=service_type in kb_rules.cost_withheld_services()
        and not replacement_package_fee_due({**state, "collected_info": collected}),
    )

    # A briefing that was generated and then discarded by a guard leaves the
    # bare fallback, and until 2026-09-08 it was still recorded as GIVEN - so it
    # was never tried again and the client simply never got it. Live: after
    # "myanmar" the reply was "When does her current passport expire?", which is
    # that field's hand-written question verbatim, i.e. the fallback. Only mark
    # it given when the reply that actually goes out is not the fallback.
    # A briefing that forgets to say the enquiry has been handed on is a client
    # reading a list of steps with nothing telling them anybody has it. The
    # agency asked for this sentence by name, 2026-09-18: "at last of this
    # message this message should be attached [the handover line]".
    #
    # The note says so twice - as item 5 of the structure and again as its own
    # paragraph - and the model still dropped it in 1 run of 3, which is this
    # repo's standing argument for doing it in code as well. Appended, never
    # substituted: whatever the model wrote is kept, and this only adds the
    # ending when there is none.
    #
    # Skipped when the briefing was lost to a guard, because the fallback is a
    # bare question and bolting a handover onto it would announce a handover
    # for a turn that is about to ask something instead.
    if briefing_due and reply.strip() and reply.strip() != fallback.strip():
        if not _ANNOUNCES_HANDOVER.search(reply):
            logger.info(
                "Conversation %s: the %s briefing had no closing handover line "
                "- appending it",
                state.get("conversation_id"),
                service_type,
            )
            reply = reply.rstrip() + "\n\n" + BRIEFING_CLOSING_LINE

    # ...and a briefing swapped for the cost deferral is LOST in exactly the
    # same way as one swapped for the fallback: the client reads a sentence
    # about the price and nothing about the process, the documents or the
    # timing. Marked given, it would never be tried again - which is the
    # 2026-09-08 defect, in the branch added the same day the guard was.
    # 28 Dec 2026 (TRANSFER_HELPER_IN_MIND): with no helper in mind the closing
    # says our team will share suitable biodatas.
    if (briefing_due and service_type == ticket_service.TRANSFER_EMPLOYER and reply.strip()
            and reply.strip() != fallback.strip() and ticket_service.wants_recommendations(collected)
            and "biodata" not in reply.lower()):
        reply = with_biodata_line(reply)
    # 2 Nov home leave: the ticket is booked once our agent confirms, and a
    # travel date sooner than the usual time is said plainly.
    if briefing_due and service_type == "home_leave":
        reply = ticket_step_after_confirm(reply, leave_by_helper)
        reply = with_leave_timeline_line(reply, leave_timeline_line(collected))
    # Each group of a closing summary is numbered from 1 (NUMBER_EACH_GROUP).
    if briefing_due:
        reply = guards.numbered_from_one_per_group(reply)
    briefing_lost = briefing_due and reply.strip() in (
        fallback.strip(), COST_DEFERRAL_REPLY.strip()
    )
    if briefing_lost:
        logger.error(
            "Conversation %s: the %s briefing was discarded by a guard and the "
            "fallback went out instead - it will be tried again next turn",
            state.get("conversation_id"),
            service_type,
        )
    # Change 3 (15 Nov): a special requirement they gave is in the closing summary.
    if (briefing_due and not briefing_lost
            and service_type in ("new_hiring", ticket_service.TRANSFER_EMPLOYER)):
        reply = with_special_requirements_line(reply, collected.get("special_requirements"))
    # Change 5 (15 Nov): her documents are asked for, just before this message.
    lead_replies: list[str] = []
    if (JOBSEEKER_DOCS_REQUEST_ENABLED and briefing_due and not briefing_lost
            and service_type == ticket_service.CANDIDATE_HIRING):
        lead_replies = [await jobseeker_docs_request(state)]
    logger.info(
        "Conversation %s finished collection for %s: %s",
        state.get("conversation_id"),
        service_type,
        ticket_service.summarize(service_type, collected),
    )
    return {
        **lead_fields,
        "collected_info": carry,
        "service_type": service_type,
        "collected_service": service_type,
        "asked_field_counts": counts,
        "missing_field_keys": [],
        "info_complete": True,
        "reply": reply,
        "flagged_once": passport_flags,
        # Said once - _merge_unique accumulates and _TURN_RESET leaves this
        # alone. Never recorded when the briefing did not survive the guards.
        "briefed_services": [service_type] if (briefing_due and not briefing_lost) else [],
        **({"lead_replies": lead_replies} if lead_replies else {}),
        **confirmation_update,
    }


async def _write(
    state: ConversationState,
    prompt_state: dict[str, Any],
    instruction: str,
    fallback: str = "",
    max_sentences: int = 2,
    withhold_cost: bool = False,
    stepped: bool = False,
    grounded_options: tuple[str, ...] = (),
    previous_answered: bool = False,
) -> str:
    system_prompt = build_system_prompt(
        prompt_state,
        # Retrieval runs ahead of this node now, so a question asked mid-flow can
        # be answered from our own material instead of deferred.
        rag_context=state.get("rag_context", ""),
        extra_instructions=instruction,
    )
    user_prompt = (
        f"Conversation so far:\n{state.get('history_text') or '(this is the first message)'}\n\n"
        f"Client's latest message(s):\n{state.get('incoming_text', '')}\n\n"
        "Your reply:"
    )
    try:
        reply = await complete(
            system_prompt,
            user_prompt,
            temperature=0.45,
            # A four-part briefing does not fit in 140. Same budget the stepped
            # path in response_generator uses; every other turn is unchanged.
            max_tokens=(700 if client_facts.KB_GAP_NOT_FOR_SERVICES else 460) if stepped else 140,
        )
    except Exception:  # noqa: BLE001
        logger.exception("Collector reply generation failed")
        return FALLBACK_QUESTION

    reply = strip_meta_commentary(reply.strip().strip('"'))
    # A numbered list IS the requested format on a briefing turn. Headings,
    # bold and bullets stay banned there as everywhere else - see
    # looks_like_document(allow_steps=).
    if is_degenerate(reply) or looks_like_document(reply, allow_steps=stepped):
        logger.error("Discarded malformed collector reply: %r", reply[:200])
        return fallback or FALLBACK_QUESTION

    # The model reading its own reasoning back at the client instead of asking —
    # e.g. copying the empty-records instruction. Same failure the response
    # generator now guards; the collector answers mid-flow questions too, so it
    # can hit it on the same salary turn.
    if leaks_internal_reasoning(reply):
        logger.error("Collector reply leaked internal reasoning: %r", reply[:200])
        return fallback or FALLBACK_QUESTION

    # Claire IS Ming Hwee. A reply narrating what "the agency" did with the
    # client's details is a different speaker; the field's own question is not.
    if speaks_of_us_as_a_third_party(reply):
        logger.warning(
            "Collector reply spoke of us in the third person (%r) - using the plain question",
            reply[:160],
        )
        return fallback or FALLBACK_QUESTION

    # The bot must never INVENT a price. A figure is allowed when it is echoing
    # what the client said ("Noted, $650 budget") or when it comes out of the
    # retrieved records — it was caught inventing "salaries range from $600 to
    # $800" while asking about budget, and that is what this stops. The records
    # are included now that the collector can answer a fee or salary question
    # from them; without that, every correct answer it gave would be thrown away
    # and replaced with the bare question.
    allowed = " ".join(
        [
            state.get("incoming_text", ""),
            state.get("history_text", ""),
            state.get("rag_context", ""),
            # The options of the field being asked. They are OUR figures,
            # written by hand in SERVICE_FIELDS, and _field_guidance tells the
            # model to offer two or three of them as examples - so a reply
            # carrying them is doing as it was told, not inventing.
            #
            # Live, 2026-09-09: `budget`'s options are "below $500, $500-600,
            # $600-700, $700-800, above $800", the model duly asked "are you
            # thinking $500-600 or $600-700?", and this guard discarded the
            # whole reply as ungrounded and sent the bare question instead.
            # Four runs out of four, on every hiring conversation, and nothing
            # surfaced it because a guard falling back to a correct question
            # looks like nothing going wrong.
            " ".join(grounded_options),
        ]
        + [str(v) for v in (prompt_state.get("collected_info") or {}).values()]
    )
    invented = ungrounded_figures(reply, allowed)
    if invented:
        logger.warning("Collector reply quoted unstated figure(s) %s — using the plain question", invented)
        return fallback or FALLBACK_QUESTION

    # Grounded is not the same as wanted. The knowledge base really does hold
    # "approximately S$14,000-17,500" and the $1,568 service fee off Form A, so
    # ungrounded_figures passes them happily — and the client's instruction
    # (2026-09-04) is that a new hire's cost is never put in front of anyone
    # before a salesperson has. Small-ticket services are the opposite and are
    # not in COST_WITHHELD_SERVICES.
    if withhold_cost and quotes_hiring_package_cost(reply):
        logger.info("Collector reply priced the hire — deferring the cost to a consultant instead")
        return COST_DEFERRAL_REPLY

    # "Our consultant will share the package details" is a handover announcement.
    reply = clamp_reply(strip_handover_talk(reply), max_sentences=max_sentences)
    previous = last_bot_line(state.get("history_text", ""))

    # Asking the same thing twice in identical words makes the client feel
    # unheard; opening seven messages running with "May I know" is the same tell
    # in slower motion. One rewrite attempt, told explicitly what it just said.
    repeated = previous and near_duplicate(reply, previous)
    echoed_opener = previous and same_opening(reply, previous)
    # A cut-down copy of a question that has already been ANSWERED - see
    # guards.reasks_previous. Only where the previous question is closed: on a
    # genuine re-ask of the same field, overlapping it is the point.
    reasked = bool(previous) and previous_answered and reasks_previous(reply, previous)
    if repeated or echoed_opener or reasked:
        logger.info(
            "Collector %s — rewriting once",
            "re-asked a question already answered" if reasked
            else "repeated its previous message" if repeated
            else "reused its opening words",
        )
        # The old wording said the previous message "was NOT answered" in every
        # case, which is false whenever the collector has moved on to a new
        # field - and read literally it instructs the very re-ask above.
        what_happened = (
            "The client has ANSWERED it, so that question is closed. Do not ask "
            "it again in any form. Acknowledge their answer briefly if it needs "
            "it, then ask the question you were given above."
            if previous_answered
            else "It was NOT answered. Acknowledge what the client actually told "
            "you, then ask for the missing detail a different way."
        )
        retry_instruction = (
            f'{instruction}\n\nYou just sent this:\n"{previous}"\n'
            f"Do not send it again. {what_happened}\n"
            "Do not begin with the same words you began that message with — vary how "
            "you open, or open with nothing at all and just ask."
        )
        with timing.purpose("rewrite"):
            retry = await complete(
                build_system_prompt(prompt_state, extra_instructions=retry_instruction),
                user_prompt,
                temperature=0.6,
                max_tokens=140,
            )
        retry = clamp_reply(
            strip_handover_talk(strip_meta_commentary(retry.strip().strip('"'))),
            max_sentences=2,
        )
        if (
            retry
            and not is_degenerate(retry)
            and not near_duplicate(retry, previous)
            and not same_opening(retry, previous)
            and not (previous_answered and reasks_previous(retry, previous))
        ):
            reply = retry
        elif reasked:
            # Both attempts asked the closed question again. The field's own
            # written question is plainer, and it is the right question.
            logger.warning(
                "Collector re-asked an answered question twice - using the plain question"
            )
            return fallback or FALLBACK_QUESTION

    # ...and the client's own name standing alone in front of the question. The
    # prompt forbids it and mostly gets obeyed; this catches the rest. See
    # guards.strip_leading_name for why a prompt rule alone was not enough.
    #
    # AFTER strip_repeated_opener, not before, and that ordering is the whole
    # fix. The model writes "Got it, Amir. Could you share..."; the opener
    # guard drops the repeated "Got it," and EXPOSES the bare name, so a name
    # guard running first sees a reply that does not start with the name and
    # correctly leaves it alone. Measured: 0 of 3 caught before the swap, and
    # the guard was being called with the right name every time.
    reply = strip_leading_name(
        strip_repeated_opener(reply, *recent_bot_lines(state.get("history_text", ""))),
        str((state.get("collected_info") or {}).get("full_name") or ""),
    )

    # Fees document 2026-10-15: "approximately $400 ... our agent will confirm"
    # on a Filipino home leave. A closing briefing fetches its own records
    # (BRIEFING_FETCHES_ITS_OWN_RECORDS), which run_turn's copy of this guard
    # never sees, so the fixed fee is stated plainly here, from those records.
    if (prompt_state.get("service_type") or state.get("service_type")) == "direct_hiring":
        collected_now = prompt_state.get("collected_info") or state.get("collected_info") or {}
        reply = with_after_mom_approval(reply, lead_service.nationality_code(
            str(collected_now.get("helper_nationality") or "")))
    if FIXED_FEE_STATED_PLAINLY:
        reply = state_fixed_fee_plainly(reply, "\n".join(
            [state.get("rag_context") or ""]
            + [str(m.get("answer") or m.get("content") or "")
               for m in (state.get("rag_matches") or []) if isinstance(m, dict)]
        ))

    # Another nationality's fee, or any fee where we hold none for hers
    # (guards.guard_nationality_fee, Phase 3 Step 4). Last, so the rewrite
    # above is covered too; only the cost sentence is replaced.
    reply, cut = guard_nationality_fee(
        reply,
        prompt_state.get("service_type") or state.get("service_type"),
        lead_service.nationality_for_fee(
            prompt_state.get("collected_info"), state.get("incoming_text"),
            state.get("blocked_topics"),
            prompt_state.get("service_type") or state.get("service_type"),
        ),
        state.get("rag_context", ""),
        state.get("history_text", ""),
        matches=state.get("rag_matches") or (),
    )
    if cut:
        logger.warning(
            "Collector reply quoted another nationality's fee (%r) - deferring that sentence",
            cut,
        )
    return reply
