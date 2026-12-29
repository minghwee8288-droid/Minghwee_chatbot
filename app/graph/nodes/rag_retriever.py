"""Node 2 — pull supporting context out of cb_knowledge_base_updated."""

from __future__ import annotations

import logging
import re
from typing import Any

from app.config import settings
from app.graph import client_facts
from app.graph.guards import (
    asks_about_price,
    asks_for_documents,
    asks_for_process,
    confirms_our_question,
    last_bot_line,
    last_client_line,
)
from app.services import kb_rules
from app.graph.nodes.info_collector import (
    briefs_on_this_turn,
    enquiry_overview_due,
    nationality_for_turn,
    replaced_helper_nationality,
    replacement_package_fee_due,
)
from app.graph.state import (
    AGENCY_INFO_INTENT,
    KB_QUESTION_INTENTS,
    ConversationState,
    effective_contact_type,
)
from app.services import contact as contact_service
from app.services import rag
from app.services import ticket as ticket_service
from app.services.lead import EMPLOYER_LEAD_SERVICES, nationality_code, nationality_in_play

logger = logging.getLogger(__name__)

# A message that points back at something said before it - see rag_retriever.
_REFERS_BACK = re.compile(r"\b(?:that|this|those|these|it|them)\b", re.IGNORECASE)

# Flows only an employer runs - see _retrieval_audience.
_EMPLOYER_ONLY_FLOWS = (EMPLOYER_LEAD_SERVICES - {"fee_enquiry", "salary_enquiry"}) | {
    ticket_service.MISSING_HELPER
}


# Below this a message is too short to embed meaningfully on its own: "how
# much?", "and the levy?", "how long ah" carry almost no signal, so every
# similarity comes back near zero and a knowledge base full of the answer looks
# empty. What the client is asking about is in the question we just asked them.
_SHORT_QUERY_WORDS = 6


# Intents whose NAME describes the shape of a question rather than its subject.
# For these the in-flight service is the subject, and without it the query goes
# to the embedder effectively untagged. See the note inside _search_query.
_SUBJECTLESS_INTENTS = {
    "other",
    "process_question",
    "document_question",
    "general_question",
    # Joined 2026-09-08. "fee enquiry" names the shape of the question exactly
    # as "process question" did - what it is a price FOR is the service in
    # flight. `salary_enquiry` deliberately stays OUT: what a helper earns is
    # about the helper, not about the service, and service-tagging it measured
    # WORSE (0.505 -> 0.446 on "what salary should I budget", swapping a direct
    # answer for a general one).
    "fee_enquiry",
}

# A money question whose service is ALSO money is the whole conversation, and
# there is no other subject to tag it with - tagging it "(fee enquiry)" tags it
# with itself, which is the defect this set exists to fix.
_MONEY_SERVICES = {"fee_enquiry", "salary_enquiry"}


# What the knowledge base CALLS a service, where that differs from its key.
# Every other key reads as itself once the underscore is a space - "passport
# renewal", "home leave", "direct hiring". `renewal` is the one that does not:
# it reads as "renewal", of WHAT, while all 20-odd rows it has to match say
# "work permit renewal". Tagging a query "(renewal)" is therefore half a
# subject, and the embedder was being asked to bridge the other half.
#
# Measured 2026-09-18, through the real retriever, under service=renewal:
#   what is the process          0.464 -> 0.661
#   how long does it take        0.509 -> 0.753
#   when should I start          0.567 -> 0.723
#   what do I need to do myself  0.584 -> 0.687
#   what documents are needed    0.625 -> 0.711
# Better on 5 of 5, worse on none, and the top row is the right one in each.
# On the money path it is the difference between answering and not: "i have
# asked for the fees" scores 0.399 as "(cost of renewal)" - four thousandths
# UNDER the soft floor, so `weak_retrieval` discards the reply and hands over
# even though $695 is in the retrieved set - and 0.558 as "(cost of work
# permit renewal)".
#
# Retrieval only, like `_RETRIEVAL_ALIASES` below it: the ticket, the lead, the
# field list and the blocked-topic key all still say `renewal`. This is the
# label we SEARCH with, and nothing else.
_RETRIEVAL_LABELS = {"renewal": "work permit renewal"}


def _readable_service(service_key: str | None) -> str:
    """The subject to tag a query with, in the words the records use."""
    key = service_key or ""
    return _RETRIEVAL_LABELS.get(key, key.replace("_", " "))


def _subject_service(state: ConversationState) -> str:
    """What this turn is really ABOUT, for retrieval only.

    "The whole conversation" is the assumption in the line above, and it holds
    for an opening "how much do you charge?" - there genuinely is no other
    subject. It is false for a price question asked LATER, about a service we
    have already been handling, and that is how a client asked the same
    question twice and was never answered.

    Live, 2026-09-18 12:05. A work permit renewal ran to completion, the ticket
    was raised and the topic parked; the client then wrote "i have asked for
    the fees". That names no service, so `_named_service` cannot help and
    service_type stays `fee_enquiry` - the classifier's money-stickiness rule
    deliberately does NOT glue it back onto a PARKED service, because doing so
    is how a genuinely new question gets swallowed by chase-dedup (2026-09-03).
    So the query went out bare and the filter was dropped, and the search came
    back with three question-less `document_chunk` rows at 0.436 - ABOVE the
    soft floor, and carrying no fee at all. The client got "I'll check the fees
    and come back to you shortly" for the second time, 0 runs out of 4.
    Measured with the subject restored: the top row is "How much does it cost
    to renew my helper's work permit?" and $695 is in the set.

    Retrieval ONLY, exactly like `_RETRIEVAL_ALIASES`: the ticket, the lead,
    the field list and the blocked-topic key all still see `fee_enquiry`, so
    nothing here re-parks the topic or drags the turn back onto it - it decides
    what we SEARCH FOR and nothing else.

    `salary_enquiry` is deliberately not recovered, for the same reason it is
    not in `_SUBJECTLESS_INTENTS`: what a helper earns is about the helper, and
    service-tagging it measured WORSE (0.505 -> 0.446).
    """
    service = state.get("service_type") or ""
    if service and service not in _MONEY_SERVICES:
        return service
    if (state.get("intent") or "") != "fee_enquiry":
        return service
    # The flow that actually ran, then the topic a ticket already parked. Both
    # are services this conversation has genuinely been about; a topic key is
    # `resolve_service(...) or intent`, so `fields_for` is what tells a real
    # service from a ticket raised before one resolved.
    collected = state.get("collected_service") or ""
    if collected and collected not in _MONEY_SERVICES:
        return collected
    for key in state.get("blocked_topics") or {}:
        if key and key not in _MONEY_SERVICES and ticket_service.fields_for(key):
            return key
    return service


# The turn that explains a whole service is not searching for what the client
# just said - they said "Indonesian" - it is searching for everything they are
# about to be told. Measured 2026-09-08 against both nationalities: this exact
# phrasing is the one that brings back all four kinds of row (process,
# documents, cost AND timing); the shorter "the full process, the documents,
# the cost and how long it takes" returned no timing row for either.
# Reworded 2026-09-09 with the flow itself: the client asked for the process
# and the embassy/appointment detail to come OUT of what we tell them, so the
# briefing turn no longer goes looking for it. Asking for "the process" put the
# process rows at the top of the retrieved set, which is the model's strongest
# hint about what to write.
# Reworded again 2026-09-09, the same afternoon: the agency read the first
# briefing that went out and asked for the process back - "after the document,
# tell the user, this is the further process you have to follow". That is not
# the process this query stopped asking for. What came out was OUR processing
# (the appointment, the runner); what they want is THEIRS - confirm, send the
# documents, sign the forms, hear back. So the query asks for what happens next
# from the client's side, and deliberately still never says "process", which is
# the word that pulls the embassy rows to the top of the set.
BRIEFING_QUERY = (
    "how long does it take, how much does it cost, what documents are "
    "needed from me, and what happens next once I confirm"
)

# The same turn for a JOB SEEKER, and it deliberately does not contain the word
# cost. Two reasons, both measured on 2026-09-10. The obvious one: she is not
# buying a service, so a price has no place in her closing message. The one that
# actually bit: "how much does it cost" matches _PRICE_QUESTION, which drops the
# service filter - so the candidate briefing searched the WHOLE knowledge base
# and came back with the passport renewal's $450, which the model then wrote
# into her briefing. ungrounded_figures binned the reply and it was logged as a
# lost briefing, so she got the plain handover line and no explanation at all.
# ...and one service needs its own, for the reason `_RETRIEVAL_LABELS` exists:
# a bare "how long does it take" does not read as "how long does it take TO
# HIRE A HELPER", and `new_hiring` has forty rows about process steps to lose
# it among. Measured 2026-09-19, at BRIEFING_MATCH_COUNT: with the general
# query NO timing row comes back at all, not in the top 10 and not in the top
# 18 - so the closing briefing had no lead time to give and the client asked
# for it separately, which is the complaint this is part of. Naming the clock
# ("from signing to her first day") puts all three timing rows in the set and
# lifts the whole set from 0.42-0.52 to 0.61-0.70.
#
# It also drops "how much does it cost", and that is deliberate rather than
# incidental: that phrase matches _PRICE_QUESTION, which DROPS the service
# filter - the 2026-09-10 defect that put the passport renewal's $450 into a
# job seeker's briefing. `new_hiring` is in COST_WITHHELD_SERVICES, so the
# deferral line goes out whatever is retrieved, and there is nothing for the
# cost clause to buy here.
BRIEFING_QUERY_BY_SERVICE = {
    "new_hiring": (
        "how long does it take to hire a helper from signing to her first "
        "day, what documents are needed from me, and what happens next once "
        "I confirm"
    ),
}


CANDIDATE_BRIEFING_QUERY = (
    "what happens after I register, what documents do you need from me, "
    "what happens at the interview, what happens after an employer chooses "
    "me, and what happens when I arrive in Singapore"
)

# FIVE kinds of answer have to arrive together now, and the nationality-specific
# document row has to survive alongside them. At the ordinary 5 the timing row
# was the one that fell off the end; at 8, once the query started asking what
# happens next as well, the COST row fell off it instead - measured 2026-09-09
# at rank 9 (0.461) for all three nationalities, i.e. the briefing would have
# had to say the price was not in our records, which is the 2026-09-08 defect
# over again. 10 keeps every one of the five for PH, ID and MM.
BRIEFING_MATCH_COUNT = 10

# A client asking to hear about a service before going ahead (see
# enquiry_overview_due). Measured 2026-10-07 under direct_hiring, top 10: the
# process row, both step-by-step rows, all three timeline rows and the cost row
# - where the client's own words, tagged "(cost of direct hiring)" and searched
# with the service filter DROPPED because they said "costs", returned the cost
# row, the intake row, a no-agency comparison and two marketing chunks, and no
# timeline at all.
ENQUIRY_OVERVIEW_QUERY = (
    "what is the process step by step, how long does it take, what does it "
    "cost including government and third-party costs, and who is eligible"
)

# Two more than a briefing: an overview owes the client the process, the
# timeline (one row per route), the costs, who can hire AND the terms.
ENQUIRY_OVERVIEW_MATCH_COUNT = 12

# A question the agency named for one service that the overview query cannot
# reach, searched on its own and its best row added to the set.
#
# "What happens if the helper doesn't pass the medical" is on the agency's
# 2026-10-07 list for a direct hire, and its row ranks 21st under
# ENQUIRY_OVERVIEW_QUERY (0.369) - so the overview never mentioned it. Both
# obvious fixes were measured and rejected on 2026-10-08: no sensible match
# count reaches rank 21 (14 was tried and deployed on a mis-measured "13th",
# and fetched two documents rows instead), and adding the medical to the
# SHARED query re-ranks every service - it dropped the in-Singapore timeline
# from direct hire, the fees from a transfer and the timelines from home leave
# and passport renewal, swapping them for generic medical-examination rows.
# A separate search touches nothing but the service it is written for.
ENQUIRY_OVERVIEW_EXTRA_QUERIES: dict[str, tuple[str, ...]] = {
    "direct_hiring": ("what happens if the helper does not pass her medical",),
}

# The OTHER briefing, and it had the same problem for a different reason.
#
# A small-ticket service is supposed to say what the job involves before it
# collects (CLAUDE.md section 5), on the turn after its first question. That
# turn's incoming message is the answer to the first question - a NAME, most of
# the time - so the query built from it retrieved nothing at all: measured
# 2026-09-09, `renewal` scored **0.000** on turn two, with the client's message
# being "Vaidik Dubey". The note is strictly grounded and correctly said
# nothing, so the briefing was silent even once the dead condition above it was
# fixed.
#
# The fix is the one _briefing_turn already uses: on the turn we plan to explain
# the service, search for the SERVICE rather than for whatever the client just
# typed. Deliberately asks what it involves and what we need, and NOT "what is
# the process" - the same reason BRIEFING_QUERY avoids that word.
OVERVIEW_QUERY = (
    "what does this service involve, what do you need from me, "
    "how long does it take and what does it cost"
)


def _briefing_turn(state: ConversationState) -> bool:
    """Whether THIS turn is the one that lays the whole service out.

    ticket_service.briefing_due() answers "has the service reached the point
    where it can explain itself". Two more things have to be true before we
    replace the client's own words with a briefing query:

    1. The topic is not PARKED. Only the collector gives a briefing, and a
       parked topic goes to blocked_topic_responder instead - which never sets
       briefed_services, so without this test the briefing query would be used
       for every remaining turn of the conversation and every specific question
       ("what is the cost", "do you need the original passport") would be
       answered out of a general briefing set rather than its own rows.
    2. The client did not just ask us something. Their question gets the
       retrieval, and the briefing waits one turn - answering what somebody
       asked comes before telling them what we planned to tell them.
    """
    if not ticket_service.briefing_due(
        state.get("service_type"),
        state.get("collected_info"),
        state.get("briefed_services"),
    ):
        return False
    topic_key = ticket_service.topic_key_for(
        state.get("service_type"),
        effective_contact_type(state),
        state.get("intent"),
    )
    if topic_key and topic_key in (state.get("blocked_topics") or {}):
        return False
    return not _ASKS_US_SOMETHING.search(state.get("incoming_text") or "")


# Narrow on purpose: this only decides whether the briefing waits a turn.
_ASKS_US_SOMETHING = re.compile(
    r"\?|^\s*(?:what|when|where|which|who|why|how|can|could|do|does|is|are)\b",
    re.IGNORECASE,
)


def _briefing_query(state: ConversationState) -> str:
    """The search a closing briefing is built from, for this service."""
    service_key = state.get("service_type") or ""
    service = _readable_service(service_key)
    # A job seeker's closing message asks a different question, and the
    # difference is not cosmetic - see the note on CANDIDATE_BRIEFING_QUERY.
    if service_key in ticket_service.CANDIDATE_SERVICES:
        return f"{CANDIDATE_BRIEFING_QUERY}\n({service})"
    query = BRIEFING_QUERY_BY_SERVICE.get(service_key, BRIEFING_QUERY)
    return f"{query}\n({service})"


def _search_query(state: ConversationState) -> str:
    """Bias the query with the last thing the client said plus the topic."""
    message = (state.get("incoming_text") or "").strip()
    intent = state.get("intent") or ""

    if _briefing_turn(state):
        return _briefing_query(state)

    # The small-ticket overview turn — same trick, different briefing. The
    # predicate is imported from the collector rather than copied, because the
    # two must agree about WHICH turn this is or the records arrive on a turn
    # that is not going to use them (section 9.8 on duplicated constants).
    # rag_retriever runs before info_collector on the same turn and reads the
    # same asked_field_counts, so both see the same answer.
    if enquiry_overview_due(state):
        resolved = ticket_service.resolve_service(
            state.get("service_type"), effective_contact_type(state)
        )
        return f"{ENQUIRY_OVERVIEW_QUERY}\n({_readable_service(_aliased(resolved))})"
    if briefs_on_this_turn(state.get("service_type"), state.get("asked_field_counts")):
        service = _readable_service(state.get("service_type"))
        return f"{OVERVIEW_QUERY}\n({service})"

    # A greeting or a piece of small talk is searched as it stands: it is not a
    # question, and biasing it towards whatever is in flight would go looking
    # for an answer nobody asked for.
    if intent in {"greeting", "smalltalk"}:
        return message

    # An agency_info question is searched as it stands too, and for the opposite
    # reason: it HAS a subject, and the subject is never what is in flight.
    # "Where is your office" during a passport renewal is still about the
    # office, so neither tag available here is right - "(passport renewal)" is
    # the wrong subject and "(agency info)" is the question tagged with itself,
    # which is the 2026-09-07 defect that made "what is the process" score
    # 0.394 and get handed to a human. Measured 2026-09-16, before this: "how
    # can i get there" and "where are you located" tagged "(agency info)" put
    # the office rows OUTSIDE the top 5 entirely, and handed the model five rows
    # answering neither question, topped by clause 6 of the service agreement at
    # 0.425 - above the soft floor, so nothing widened. Searched bare the same
    # two return their own rows. That is also why agency_info is exempt from the
    # weak-retrieval guard: the identity block carries who we are, and the
    # records carry the address and the hours.
    if intent == AGENCY_INFO_INTENT:
        return message

    topic = intent
    if intent in _SUBJECTLESS_INTENTS:
        # `other` is the classifier's shrug — a real question it could not
        # label. It used to mean the query went to the embedder completely
        # bare, and a short question then matched NOTHING: three questions into
        # a passport renewal, "what is the process" scored 0.000 filtered AND
        # 0.000 unfiltered, so even the widening retry had nothing to widen to
        # and the client got the holding line on a question the records answer
        # outright. The same four words tagged "(passport renewal)" score 0.57.
        #
        # The subject was never missing — it just was not in the intent. The
        # collection in flight IS the subject, and `_service_filter` below
        # already trusts `service_type` for exactly this reason. Measured
        # 2026-09-07 against the agency's process table.
        #
        # The same hole was open one level up, and it is why the SAME question
        # was answered in one flow and refused in another on the same
        # afternoon. `other` is not the only label that carries no subject:
        # process_question, document_question and general_question name the
        # SHAPE of the question, never what it is about. Tagging "what is the
        # process" with "(process question)" is tagging it with itself - the
        # embedder gets nothing, the score lands under the soft floor,
        # _answerable() reads False and blocked_topic_responder answers "a live
        # agent is handling this" to a question the records answer outright.
        # Live, 2026-09-07: "What is the process" and "What are the documents
        # needed?" both got the parked line inside direct_hiring and new_hiring
        # (the rows they wanted score 0.661 and 0.473), while the identical
        # words landed on `other` in a passport renewal and were answered in
        # full. fee_enquiry and salary_enquiry stay out of this set - money IS
        # a subject, and _MONEY_TALK below already widens those turns.
        topic = _subject_service(state)
        if topic in _MONEY_SERVICES and intent in _MONEY_SERVICES:
            topic = ""
        if not topic:
            return message

    readable_topic = _readable_service(topic)
    # A price question is tagged with the PRICE of the service, not just the
    # service. The knowledge base phrases these rows "How much does it cost
    # to renew my helper's passport?", and a terse "what is cost" tagged only
    # "(passport renewal)" landed at 0.367 - under the floor, so _answerable()
    # read False and the client got a holding line for a figure we hold.
    # Measured 2026-09-08 across six phrasings and every service: "(cost of
    # passport renewal)" scores 0.503-0.566 against 0.362-0.465, and the right
    # row is top every time. Renewal, transfer, replacement and direct hire all
    # improve too; home leave and replacement move by less than 0.02 and keep
    # the same top row.
    # ...and a price question the classifier labelled with the SERVICE counts
    # too. Live 2026-09-28: "Hi May I know your transfer package and policy?"
    # and "may I know your packages fee?" both classified `transfer`, so they
    # were tagged "(transfer)" alone and retrieval came back with the helper's
    # own "If You Want to Stop Working - Transfer" and "Your Placement Loan"
    # rows - and not the $1,688 / $1,588 / $1,288 row the client was asking
    # about. The bot said it would "confirm the exact transfer package fee with
    # our team", a price we hold.
    if (intent == "fee_enquiry" or asks_about_price(message)) and topic:
        readable_topic = f"cost of {readable_topic}"
    if not message:
        return readable_topic

    parts = [message]
    if len(message.split()) < _SHORT_QUERY_WORDS:
        previous = last_bot_line(state.get("history_text") or "")
        if previous:
            parts.append(previous)
    parts.append(f"({readable_topic})")
    return "\n".join(parts)


# Money words. A message carrying one is asking or talking about figures, and
# those figures are spread across the knowledge base under their own service
# labels (salary_enquiry, fee_enquiry, general) — not under whichever flow the
# client happens to be in the middle of.
#
# Live, 2026-09-02: mid new_hiring the client asked "is there any approximate
# range?" three separate times. Retrieval was filtered to service=new_hiring
# each time, the salary chunks sat under other labels, so the model had nothing
# grounded to quote — it answered "I don't have a specific range to share" twice
# and once tried to invent $500-700, which ungrounded_figures correctly threw
# away. The figures were in the KB the whole time. Dropping the service filter
# on these turns is what makes them reachable; nationality still narrows it.
_MONEY_TALK = re.compile(
    r"\b(salary|salaries|wage|wages|pay|paid|payment|fee|fees|cost|costs|price|"
    r"pricing|charge|charges|package|levy|deposit|budget|range|quotation|quote|"
    r"afford|expensive|cheap)\b",
    re.IGNORECASE,
)


# The fields whose own question is about money. When one of them is next, the
# figures have to be in front of the model BEFORE it writes, not after.
_MONEY_FIELDS = {"budget", "salary_expectation", "salary", "fee"}


# A service the BOT has but the knowledge base has never been labelled with.
#
# `service_type` on cb_knowledge_base_updated is free-form varchar(60) with no
# CHECK constraint, and the rows were labelled by a different pipeline that
# never heard of `transfer_employer`. _labelled_filter does the safe thing with
# a value no row carries - it narrows to 'general' rather than widening, which
# is right (widening once quoted the $1,568 new-hire package as a passport
# renewal fee) and which means this one service is PERMANENTLY restricted to
# the generic bucket. Measured 2026-09-10, as an employer saw it: "how long
# does a transfer take" 0.472, "what are the steps" 0.650, "how much does a
# transfer cost" 0.453 - every one of them ABOVE the 0.40 floor, so
# _answerable() read True and the widening retry never fired. The client was
# told "around 2 to 3 weeks" from a marketing FAQ against the agency's own
# corrected 1 to 2 weeks. A wrong answer that scores well is invisible.
#
# `transfer_employer` cannot simply BE `transfer`: the blocked-topic key is the
# service key, and mapping an employer's transfer onto another service made a
# brand-new request compute a parked topic's key, so the bot answered "a live
# agent will connect with you shortly" indefinitely and collected nothing
# (live, 2026-09-02 - see CLAUDE.md section 8). The key has to stay distinct
# for ESCALATION; only retrieval needs them joined.
#
# What made this safe to do was measuring the bucket rather than assuming it.
# CLAUDE.md section 9.15 held the alias open on the grounds that `transfer`
# also holds helper-facing rows - "You can ask to transfer to a new employer,
# it is your right" - which an employer should not be answered from. Counted
# 2026-09-10, `transfer` is 18 rows: 12 employer, 5 'all', 1 candidate. The one
# helper-facing row is already labelled contact_type='candidate', and
# contact_type narrows a search to this audience plus 'all' - so an employer
# reading `transfer` never sees it. The audience column already does the
# separating that the service key was doing badly.
#
# Retrieval only. Nothing else keys off this map: the ticket, the lead, the
# blocked topic and the field list all still see `transfer_employer`.
_RETRIEVAL_ALIASES = {"transfer_employer": "transfer"}


def _aliased(service: str | None) -> str | None:
    """The label the KNOWLEDGE BASE uses for this service."""
    return _RETRIEVAL_ALIASES.get(service or "", service)


def _retrieval_audience(state: ConversationState) -> str:
    """Who the ROWS should be written for - not necessarily who is on file.

    `effective_contact_type` weighs a master record above anything one message
    says, and it is right to: an employers row is a fact, and a single sentence
    that sounds otherwise must not turn a client into a job seeker (see the note
    on that function).

    For RETRIEVAL that rule has a hole, and it is measured. Live, 2026-09-10, a
    job seeker was collected all the way through `candidate_new_hiring` from a
    number this database already holds an EMPLOYER record for - a tester's
    number, but a helper messaging from the household phone produces exactly the
    same state. `contact_type` narrows a search to that audience plus 'all', so
    every one of the 27 helper-facing rows was invisible to her, and "what is
    the process" came back at **0.397** - four thousandths under the 0.40 floor,
    so `_answerable()` read False and she was handed to a human for something
    the knowledge base answers. As a candidate the same question scores 0.437
    and returns her own journey row.

    So when the flow in hand is one of the CANDIDATE services, the search reads
    the candidate's shelf. The service key is the stronger evidence here: it is
    not one message's tone, it is the questionnaire we have been putting to her
    for the last dozen turns.

    Retrieval only, exactly like `_RETRIEVAL_ALIASES` above. The contact type on
    the conversation, the lead it opens, the ticket and every master record are
    untouched - this decides which ROWS are searched and nothing else.
    """
    contact = effective_contact_type(state)
    # RESOLVED first, exactly as info_collector resolves it, because the
    # classifier hands retrieval the bare `transfer` - which is a candidate
    # service key and which an EMPLOYER's transfer only leaves later, in the
    # collector. Read raw, every employer transfer question searched the
    # HELPER's shelf. Measured 2026-09-29: "How much does Philippines transfer
    # helper cost?" from an employer went out with contact_type='candidate',
    # topped at 0.463 by "What are the steps to transfer..." and the helper's
    # own rows, while the $1,688 row it asks for scores 0.821 on the employer's
    # shelf. That is the whole of CLAUDE.md 9.30 for the two transfer examples,
    # and it is why a take-on client asking "what documents do I need" was
    # told an agent would confirm the list.
    resolved = ticket_service.resolve_service(state.get("service_type"), contact)
    if resolved in ticket_service.CANDIDATE_SERVICES:
        return "candidate"
    # The same argument from the employer's side. A flow only an employer can
    # be in - resolve_service has already decided that - reads the employer's
    # shelf even while the contact type is still unknown. Live 2026-09-28, a
    # new number asking an employer's transfer the price was searched with no
    # audience at all, and the top rows were written TO A HELPER ("If You Want
    # to Stop Working - Transfer", "Your Placement Loan"). The two money
    # enquiries are left out: a helper can ask what she will earn.
    if contact in (None, "", "unknown") and resolved in _EMPLOYER_ONLY_FLOWS:
        return "employer"
    return contact


def _service_filter(state: ConversationState) -> str | None:
    """Which service to narrow retrieval to — None means search everything."""
    # An overview is about THIS service, whatever money words it contains -
    # "process and costs" dropped the filter and reached a no-agency
    # comparison row that told a direct-hire client to file their own permit.
    if enquiry_overview_due(state):
        return _aliased(
            ticket_service.resolve_service(
                state.get("service_type"), effective_contact_type(state)
            )
        )
    # Widening a money question is right when the figures live somewhere else
    # (see below) and wrong when THIS service states its own price: the widened
    # search then hands back another service's fee, which is not a vague answer
    # but a false one. Measured 2026-09-08, "how much does it cost" inside a
    # passport renewal returned the WORK PERMIT renewal row - $695 to a client
    # whose answer is $450 - and the same on "what is the fee" and "how much do
    # you charge". None of these flows collects a money field, so the two rules
    # below cannot want the filter dropped here either.
    # `_subject_service` rather than `service_type`, so a price question asked
    # about a service we have already handled is narrowed to that service
    # instead of searching everything. Without it the fee question that opened
    # the conversation is filtered correctly and the SAME question repeated
    # after the handover is not - which is what produced an answer in one
    # session and a holding line in the next.
    if _subject_service(state) in kb_rules.fee_stated_services():
        return _aliased(_subject_service(state))
    # A replacement keeps its own shelf on a money question too. Dropped, the
    # search reached the NEW HIRE and TRANSFER packages' replacement-fee rows,
    # and conversation 26 (2026-10-09) was told "$288" for a replacement before
    # we knew whether we placed the helper or when - the fee applies only to a
    # helper we placed less than 6 months ago (replacement_package_fee_due,
    # which fetches those rows itself on the closing briefing).
    if _subject_service(state) == "replacement":
        return "replacement"

    if _MONEY_TALK.search(state.get("incoming_text") or ""):
        return None

    # The client's own words are not the only money turn. Retrieval runs before
    # the collector, so the field we are ABOUT to ask sits in last turn's
    # outstanding list — the first entry is whatever was just asked, the second
    # is what comes next. Live, 2026-09-02 19:13: the turn that asked "do you
    # have a monthly salary budget in mind?" retrieved under service=new_hiring,
    # the model reached for a $500-$700 range from nowhere, and
    # ungrounded_figures correctly binned the whole reply and sent the bare
    # question instead ("quoted unstated figure(s) ['700', '500', '600']"). The
    # figures it needed were in the knowledge base the whole time, filed under
    # salary_enquiry. Only the first two are checked: budget is outstanding from
    # the first turn of a hiring flow, and testing the whole list would switch
    # the service filter off for the entire conversation.
    if any(key in _MONEY_FIELDS for key in (state.get("missing_field_keys") or [])[:2]):
        return None

    # And our own last line counts: "what's your monthly budget?" -> "around 600"
    # is a money exchange in which the client's words carry no money word at all.
    if _MONEY_TALK.search(last_bot_line(state.get("history_text") or "")):
        return None

    return _aliased(state.get("service_type"))


# _PRICE_QUESTION moved to guards on 2026-09-22 - response_generator needs the
# same test, and the two must agree (section 9.8).


def _nationality(state: ConversationState) -> str | None:
    """The PH/ID/MM code this conversation is about, if we know it.

    Both the client's own nationality (a helper) and their preference (an
    employer) narrow the same way. 'none' is what nationality_code() returns
    for "no preference", which is not a filter — it is the absence of one.
    """
    # This node runs BEFORE the collector's switch reset, so on the turn a
    # client moves to another helper's request the old helper's nationality is
    # still in collected_info. One reader for both nodes.
    return nationality_for_turn(state)


async def _with_overview_extras(
    matches: list[dict], service: str | None, contact: str | None, nationality: str | None
) -> list[dict]:
    """The overview set plus the best row for each ENQUIRY_OVERVIEW_EXTRA_QUERIES
    entry of this service, same filters, never a duplicate."""
    seen = {m.get("id") or m.get("question") for m in matches}
    out = list(matches)
    for extra in ENQUIRY_OVERVIEW_EXTRA_QUERIES.get(service or "", ()):
        found = await rag.search(
            extra, service_type=service, contact_type=contact,
            nationality=nationality, match_count=1,
        )
        for row in found[:1]:
            key = row.get("id") or row.get("question")
            if key not in seen:
                seen.add(key)
                out.append(row)
    return out


# 2026-10-28, conversation 3766 (6:31 PM SGT). "What documents do I need to
# hire a Filipino helper?" was answered with the MWO contract-verification row:
# a watcher entry filed general/all/all, which outranked the new-hire rows
# (0.729 / 0.738 against 0.704 / 0.723) because general rows are in every
# service's search. On a SERVICE question - documents, fees, timeline, process
# - the service's own rows come first; on a documents question with two or more
# of them, they are the whole set. False = similarity order, as before.
SERVICE_ROWS_FIRST = True
_TIMING_QUESTION = re.compile(
    r"\b(?:how\s+long|timeline|time\s*frame|how\s+many\s+(?:days|weeks|months))\b", re.IGNORECASE
)

# The three rows that together answer "what documents do I need to hire a
# helper": from the client, from the helper, and what we prepare. Each is
# fetched by its own search so all three reach the answer, in that order.
HIRING_DOCUMENT_QUERIES = (
    "What documents do I need to provide to hire a helper?",
    "What documents are needed from the helper herself?",
    "What documents does Ming Hwee prepare for me to sign?",
)


def service_question(text: str) -> bool:
    """Documents, fees, timeline or process - asked of a service."""
    return bool(asks_for_process(text) or asks_about_price(text) or _TIMING_QUESTION.search(text or ""))


def service_rows_first(matches: list[dict], service: str | None, documents: bool) -> list[dict]:
    """The service's own rows ahead of general ones (the order the model reads)."""
    if not service:
        return matches
    own = [m for m in matches if (m.get("service_type") or "") == service]
    if not own:
        return matches
    if documents and len(own) >= 2:
        return own
    return own + [m for m in matches if (m.get("service_type") or "") != service]


async def _with_hiring_document_rows(
    matches: list[dict], service: str, contact: str | None, nationality: str | None
) -> list[dict]:
    seen: set = set()
    found_rows: list[dict] = []
    for query in HIRING_DOCUMENT_QUERIES:
        for row in (await rag.search(query, service_type=service, contact_type=contact,
                                     nationality=nationality, match_count=1))[:1]:
            key = row.get("id") or row.get("question")
            if key not in seen and (row.get("service_type") or "") == service:
                seen.add(key)
                found_rows.append(row)
    rest = [m for m in matches if (m.get("id") or m.get("question")) not in seen]
    return found_rows + rest


# The closing briefing's cost line needs the service's own fee row, and the
# shared briefing query does not reliably reach it. Live, conversation 3766,
# 2026-10-08: a work permit renewal's ten retrieved rows were all process,
# documents and timing (0.58-0.66) and the $695 row was not among them, so the
# briefing said "the exact fee will be confirmed by our agent" for a fee we
# state. Section 9.27 is the same thing on a new hire. A separate one-row
# search, the ENQUIRY_OVERVIEW_EXTRA_QUERIES pattern, touches nothing else.
BRIEFING_COST_QUERY = "how much does it cost"


# A replacement's price is the package's replacement and documentation fee,
# and those rows are filed under new_hiring and transfer - never reachable
# from the replacement shelf. Searched there, one query each.
REPLACEMENT_FEE_QUERIES = (
    ("new_hiring", "What is the replacement fee for a new hire?"),
    ("transfer", "What is the replacement fee for a transfer helper?"),
)


async def _with_replacement_fees(
    matches: list[dict], state: ConversationState, contact: str | None
) -> list[dict]:
    """The briefing set plus the package replacement-fee rows, filtered to the
    replaced helper's nationality when our records give it, else all three."""
    nationality = replaced_helper_nationality(state)
    seen = {m.get("id") or m.get("question") for m in matches}
    out = list(matches)
    for service, query in REPLACEMENT_FEE_QUERIES:
        found = await rag.search(
            query, service_type=service, contact_type=contact,
            nationality=nationality,
            match_count=1 if nationality or service == "transfer" else 3,
        )
        for row in found:
            key = row.get("id") or row.get("question")
            if key not in seen and "replacement" in (row.get("question") or "").lower():
                seen.add(key)
                out.append(row)
    return out


# 29 Dec 2026 (PRICE_DIRECT): "how much do you charge?" with no service named is
# answered with every agency fee we state, so all of them have to be retrieved.
PRICE_OPTION_QUERIES = (
    ("new_hiring", "How much is the agency fee for a new hire helper?"),
    ("transfer", "How much is the agency fee for a transfer helper?"),
)


# 29 Dec 2026 (KB_GAP_NOT_FOR_SERVICES): "how do I go about it, able to guide me?"
# is answered with the steps and the time it takes, so those rows come first -
# a new hire's nine fee rows otherwise fill the overview set.
HOW_TO_QUERIES = ("What is the process for {service}?", "What happens after I confirm, step by step ({service})",
                  "How long does it take for {service}?")


async def _with_how_to_rows(
    matches: list[dict], service: str | None, contact: str | None, nationality: str | None
) -> list[dict]:
    readable = _readable_service(service) if service else ""
    found, seen = [], set()
    for query in HOW_TO_QUERIES if readable else ():
        for row in await rag.search(query.format(service=readable), service_type=service, contact_type=contact,
                                    nationality=nationality, match_count=2):
            key = row.get("id") or row.get("question")
            if key not in seen and row.get("service_type") == service:
                seen.add(key)
                found.append(row)
    rows = found + [m for m in matches if (m.get("id") or m.get("question")) not in seen]
    # "There is no single answer..." beside a row that gives the span makes the
    # model say it depends; the span is what they asked for.
    definite = [m for m in rows if not _NO_SINGLE_ANSWER.match(str(m.get("answer") or ""))]
    return definite if any(re.search(r"\bweeks?\b", str(m.get("answer") or "")) for m in definite) else rows


_NO_SINGLE_ANSWER = re.compile(r"\s*There is no single answer", re.IGNORECASE)


def _price_options_due(state: ConversationState) -> bool:
    return bool(
        client_facts.PRICE_DIRECT
        and (state.get("intent") == "fee_enquiry" or asks_about_price(state.get("incoming_text") or ""))
        and _subject_service(state) in ("", None, "fee_enquiry", "new_hiring", "transfer", "transfer_employer")
        and _retrieval_audience(state) != "candidate"
    )


async def _with_price_options(
    matches: list[dict], contact: str | None, subject: str | None = None, nationality: str | None = None
) -> list[dict]:
    """Every agency fee we state for the service asked about (both hiring
    services when none is named), ahead of the other rows."""
    found, seen = [], set()
    only = _aliased(subject) if subject and subject != "fee_enquiry" else None
    for service, query in PRICE_OPTION_QUERIES:
        if only and service != only:
            continue
        for row in await rag.search(query, service_type=service, contact_type=contact,
                                    nationality=nationality, match_count=3):
            key = row.get("id") or row.get("question")
            if key not in seen and row.get("service_type") == service:
                seen.add(key)
                found.append(row)
    return found + [m for m in matches if (m.get("id") or m.get("question")) not in seen]


def _briefing_cost_due(state: ConversationState, nationality: str | None) -> bool:
    """A closing briefing for a service whose price we state, for a
    nationality we hold one for."""
    service_key = state.get("service_type") or ""
    if service_key == "replacement":
        return replacement_package_fee_due(state)
    if service_key in ticket_service.CANDIDATE_SERVICES:
        return False
    if service_key not in kb_rules.fee_stated_services():
        return False
    if ticket_service.fee_varies_by_nationality(service_key):
        return ticket_service.fee_is_known_for(service_key, nationality)
    return True


async def _with_briefing_cost(
    matches: list[dict], state: ConversationState,
    service: str | None, contact: str | None, nationality: str | None,
) -> list[dict]:
    """The briefing set plus the service's best cost row, same filters."""
    readable = _readable_service(state.get("service_type"))
    found = await rag.search(
        f"{BRIEFING_COST_QUERY}{chr(10)}(cost of {readable})",
        service_type=service, contact_type=contact,
        nationality=nationality, match_count=1,
    )
    seen = {m.get("id") or m.get("question") for m in matches}
    out = list(matches)
    for row in found[:1]:
        if (row.get("id") or row.get("question")) not in seen:
            out.append(row)
    return out


async def briefing_records(state: ConversationState) -> dict[str, Any]:
    """The closing briefing's records, fetched by the COLLECTOR.

    Step 2c, live 2026-10-13 (conversation 3766, CB-2026-0033): "myself VD
    Growwstacks and my helper name is Devi lal singh Growwstacks and her
    workpermit would expire in 3 weeks" answered all three renewal questions at
    once. This node runs BEFORE the extraction, so the briefing was not due yet
    when it searched: it used the client's words, got five general rows and no
    fee row, and the collector then wrote the briefing from them - "Our agent
    will confirm the exact fee" where the answer is $695. Same search, filters,
    size and cost row as a briefing turn here; `state` carries the collected
    values from this turn.
    """
    contact = _retrieval_audience(state)
    nationality = _nationality(state)
    service = _service_filter(state)
    matches = await rag.search(
        _briefing_query(state),
        service_type=service,
        contact_type=contact,
        nationality=nationality,
        match_count=BRIEFING_MATCH_COUNT,
    )
    if _briefing_cost_due(state, nationality):
        if (state.get("service_type") or "") == "replacement":
            matches = await _with_replacement_fees(matches, state, contact)
        else:
            matches = await _with_briefing_cost(matches, state, service, contact, nationality)
    return {
        "rag_matches": matches,
        "rag_context": rag.format_context(matches),
        "rag_best_score": rag.best_similarity(matches),
    }


async def rag_retriever(state: ConversationState) -> dict[str, Any]:
    case_summary = None
    if state.get("intent") == "case_enquiry" and state.get("matched_case_id"):
        case_summary = await contact_service.get_case_summary(state["matched_case_id"])

    # Routing labels are per chunk, so the filter runs before the vector search.
    # Each one is inclusive of its catch-all bucket inside the match function;
    # anything we cannot determine is passed as None and simply not filtered on.
    query = _search_query(state)
    contact = _retrieval_audience(state)
    nationality = _nationality(state)
    service = _service_filter(state)
    overview = enquiry_overview_due(state)
    briefing = _briefing_turn(state) or overview
    matches = await rag.search(
        query,
        service_type=service,
        contact_type=contact,
        nationality=nationality,
        match_count=ENQUIRY_OVERVIEW_MATCH_COUNT if overview
        else BRIEFING_MATCH_COUNT if briefing else None,
    )
    if overview:
        matches = await _with_overview_extras(matches, service, contact, nationality)
        if client_facts.KB_GAP_NOT_FOR_SERVICES and client_facts.asks_how_to(state.get("incoming_text") or ""):
            matches = await _with_how_to_rows(matches, service, contact, nationality)
    elif briefing and _briefing_cost_due(state, nationality):
        if (state.get("service_type") or "") == "replacement":
            matches = await _with_replacement_fees(matches, state, contact)
        else:
            matches = await _with_briefing_cost(matches, state, service, contact, nationality)
    if _price_options_due(state) and not briefing:
        matches = await _with_price_options(matches, contact, _subject_service(state), nationality)
    best = rag.best_similarity(matches)

    # A service filter can starve a question the knowledge base can answer.
    # Live, 2026-09-03: with a passport_renewal ticket parked, "How much time it
    # takes in renewal" was filtered to the four passport_renewal rows, scored
    # 0.385 against them and fell under the soft floor, so the client got the
    # holding line. The rows that answer it — work permit renewal, filed under
    # 'renewal' — score 0.464 and were excluded by the filter, not by the
    # question. The next message, which happened to say the word "passport",
    # scored 0.506 and was answered, so from the client's side we ignored one
    # question and then answered it a message late.
    #
    # Same shape as the money-question carve-out in _service_filter above, and
    # handled here instead of by adding another keyword to it, because the
    # trigger is not the wording of the question — it is the filtered search
    # coming back empty-handed. Only ever widens: the narrow result is kept
    # unless the wider one genuinely scores better. The nationality filter is
    # deliberately NOT dropped — the KB holds per-nationality passport timings,
    # and a confident answer about the wrong country is worse than a holding
    # line.
    # ...but NOT when this service states its own price and the client is
    # asking for it. _service_filter keeps the filter for those three exactly
    # so another service's fee cannot be quoted; widening below the floor would
    # hand it straight back. Measured: a terse "what is cost" inside a PASSPORT
    # renewal scores 0.361 filtered, so it widens - and unfiltered the top row
    # is the WORK PERMIT renewal at $695, where the answer is $450. A wrong
    # price is worse than a vague one, so this turn keeps the narrow result and
    # falls to the holding line if it is genuinely too weak.
    #
    # Scoped to a PRICE question, not to money generally: the case this retry
    # was written for on 2026-09-03 was "How much time it takes in renewal" - a
    # TIMING question inside passport_renewal that needed the `renewal` rows,
    # and it still widens exactly as it did.
    fee_question = state.get("intent") == "fee_enquiry" or asks_about_price(
        state.get("incoming_text") or ""
    )
    if enquiry_overview_due(state):
        # Never widened: the whole point of the filter on this turn is that a
        # wider search reaches rows about some other way of hiring.
        pass
    elif (service in kb_rules.fee_stated_services() or service == "replacement") and fee_question:
        logger.info(
            "Retrieval under service=%s scored %.3f but it is a price question on a "
            "service that states its own fee - not widening, so another service's "
            "figure cannot be quoted",
            service,
            best,
        )
    elif service and best < settings.rag_soft_floor:
        wider = await rag.search(
            query,
            service_type=None,
            contact_type=contact,
            nationality=nationality,
        )
        wider_best = rag.best_similarity(wider)
        if wider_best > best:
            logger.info(
                "Retrieval under service=%s scored %.3f (floor %.2f); searching the whole "
                "knowledge base found %.3f — using the wider result",
                service,
                best,
                settings.rag_soft_floor,
                wider_best,
            )
            matches, best = wider, wider_best

    # A follow-up whose subject is in the client's previous message. Live
    # 2026-10-12, conversation 4443: "i am helper i want to know my rights" was
    # followed by "But you have that in your knowledge base so please provide
    # me with the rights to that", which on its own matches NOTHING (0.000) and
    # raised a ticket. Only when this message found nothing above the floor,
    # only for a question, and only when it points back ("that", "it"...); the
    # same filters, and the joined result is kept only if it scores better.
    incoming = state.get("incoming_text") or ""
    # 2026-10-23 (CB-2026-0124): a bare "yes" to our own clarifying question is
    # a follow-up too, whatever the intent was labelled - its subject is the
    # question before it.
    confirmation = confirms_our_question(incoming, state.get("history_text") or "")
    if (
        best < settings.rag_soft_floor
        and not briefing
        and (
            confirmation
            or (
                state.get("intent") in (KB_QUESTION_INTENTS | {"other"})
                and _REFERS_BACK.search(incoming)
            )
        )
    ):
        previous = last_client_line(state.get("history_text") or "")
        if previous:
            joined = await rag.search(
                f"{previous}\n{incoming}",
                service_type=service,
                contact_type=contact,
                nationality=nationality,
            )
            joined_best = rag.best_similarity(joined)
            if joined_best > best:
                logger.info(
                    "Follow-up scored %.3f on its own; with the previous message %.3f "
                    "- using the joined result",
                    best,
                    joined_best,
                )
                matches, best = joined, joined_best

    # The service's own content ahead of general entries on a service question.
    if SERVICE_ROWS_FIRST and not briefing and service and service_question(incoming):
        documents = asks_for_documents(incoming)
        if documents and service == "new_hiring":
            matches = await _with_hiring_document_rows(matches, service, contact, nationality)
        ordered = service_rows_first(matches, service, documents)
        if ordered is not matches:
            logger.info(
                "Service question under %s: %d of %d rows are the service's own - those first%s",
                service, sum(1 for m in ordered if m.get("service_type") == service),
                len(matches), " (only those, a documents question)" if len(ordered) < len(matches) else "",
            )
        matches = ordered
        best = max(best, rag.best_similarity(matches))

    return {
        "rag_matches": matches,
        "rag_context": rag.format_context(matches),
        "rag_best_score": best,
        "case_summary": case_summary,
    }
