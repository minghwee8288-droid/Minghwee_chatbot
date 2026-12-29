"""Ticket creation.

A ticket is the handover packet: everything the bot managed to collect before
it went silent, so the sales agent opens the thread already knowing what the
client wants.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any

from app.config import settings
from app.db.supabase import db
from app.services import kb_rules

logger = logging.getLogger(__name__)

TABLE = "cb_tickets"

# What the collector records for a field the client would not answer. Defined
# up here rather than beside the briefing labels below because Gate has to read
# it too, and a gate is evaluated long before a description is composed.
UNANSWERED = "not provided"


def _mentions(value: str, terms: tuple[str, ...]) -> bool:
    """Whether an answer contains any of these words.

    Anchored on a word boundary rather than a bare substring test: "all" as a
    plain substring matches "small" and "overall", and the care-type gates key
    off exactly that word.
    """
    haystack = (value or "").lower()
    return any(re.search(rf"(?<![a-z]){re.escape(term)}", haystack) for term in terms)


@dataclass(frozen=True)
class Gate:
    """A condition on an earlier answer that decides whether a field is asked.

    Three states, not a boolean, because "not yet known" is not "no":

    - ``open``      the answer is in and it opens this field — ask it.
    - ``closed``    the answer is in and it rules this field out — never ask,
                    and never even offer it to the extractor.
    - ``undecided`` the field it keys off is still unanswered. Not asked yet,
                    but still handed to the extractor, so a client who opens
                    with "I need someone for my 2 kids, 3 and 5" has already
                    answered it by the time we get there and is never asked.

    ``excludes`` is checked first: "no, I don't have pets" contains "have", and
    without it every household in Singapore would be asked what breed.
    """

    field: str
    matches: tuple[str, ...]
    excludes: tuple[str, ...] = ()

    def state(self, collected: dict[str, Any] | None) -> str:
        value = str((collected or {}).get(self.field) or "").strip()
        # UNANSWERED leaves the gate undecided rather than closing it. A client
        # who would not say what kind of care they need has not said there are
        # no children, and if they mention them later the extractor should
        # still be listening for it.
        if not value or value.lower() == UNANSWERED:
            return "undecided"
        if _mentions(value, self.excludes):
            return "closed"
        return "open" if _mentions(value, self.matches) else "closed"


@dataclass(frozen=True)
class Field:
    key: str
    label: str
    question: str
    # Asked at most this many times before it is recorded as unanswered and the
    # flow moves on. CONVERSATION_FLOWS §23.5: a client who cannot give a case
    # ID must never be blocked or asked again.
    max_asks: int = 3
    # Not needed for the lead. Asked once, dropped without complaint — §23.6,
    # and email specifically, which plenty of clients do not have.
    optional: bool = False
    # Which part of the conversation this belongs to. Fields are asked in list
    # order, so a group is simply a run of consecutive fields — the collector
    # uses it to let the model bridge naturally when the subject changes
    # instead of jumping from pets to salary with no seam.
    group: str = ""
    # The answers the form behind this flow accepts. Offered to the client as
    # examples, never read out as a menu, and never used to reject what they
    # actually say — a client who answers "3 bedroom HDB" has answered.
    options: tuple[str, ...] = ()
    # Whether that list is the WHOLE answer space rather than a set of examples.
    # False everywhere but one field, and it has to be: "a client who answers
    # '3 bedroom HDB' has answered" is the rule the line above states, and
    # `languages` exists in its current form because the bot was hiding four of
    # its seven options from a Tamil-speaking household.
    #
    # The exception is a helper's own country. Live, 2026-09-11, the first
    # conversation on the new number: "Which country are you from - the
    # Philippines, Indonesia, Myanmar, or another country?" - so the bot asked
    # a question whose next turn can only be a refusal, and invited the answer
    # it would then have to turn down. That trailing clause is not the model
    # improvising: _field_guidance TELLS it to say the client may give
    # "something not on the list", which is right for every other option set
    # here and precisely wrong for this one. Agency: "bot should not ask for or
    # another country thing in country question".
    options_are_exhaustive: bool = False
    # Whether more than one of those options can be true at once.
    #
    # True almost everywhere - `languages` takes four, `requirement` takes
    # childcare AND cooking - and `_field_guidance` says so, which is right.
    # For a person's OWN faith it is not: live 2026-09-17 the helper was asked
    # "may I know your religion, such as Muslim, Christian, Catholic, Hindu,
    # Buddhist, another faith, or more than one".
    #
    # Deliberately NOT `options_are_exhaustive`. That one suppresses the whole
    # invitation, and a helper whose faith is not one of the five still has to
    # be able to give it - the 2026-09-11 note on that flag is explicit that it
    # marks a closed answer space, and this is an open one that happens to take
    # a single answer. The EMPLOYER's half keeps multiple: "Muslim or Christian
    # is fine" is a real preference, and his list also ends in "no preference".
    multiple_answers: bool = True
    # Only asked once an earlier answer opens it. See Gate.
    gate: Gate | None = None
    # Phase 3 Step 6 part 1 (2026-10-14): the key of the field asked TOGETHER
    # with this one, in one natural sentence. Not `group` above, which names a
    # topic for the transition line. Only the field straight after this one in
    # the outstanding queue, at most two per message, and only when both
    # gates are already decided (paired_field). Empty everywhere until the
    # agency approves the pairs, so no message asks two things yet.
    ask_with: str = ""


# --- Fields per service ----------------------------------------------------
#
# CONVERSATION_FLOWS §22 for every flow except new_hiring, which now runs the
# full employer qualification set (§22-EXT below). Outside that flow nothing
# beyond the §22 list is asked: salary_expectation and summary are captured only
# if volunteered (§23.4, §23.9), interest_type is inferred from intent and never
# asked (§23.3), and phone, source, tenant, branch, temperature and status are
# already known (§0).
#
# Fields are asked in list order and grouped by topic, so the conversation moves
# through one subject at a time rather than hopping between them. A gated field
# sits directly under the answer that opens it.
#
# NOT collected here, deliberately: the identity block the work permit
# application needs — NRIC/FIN, date of birth, citizenship, passport number,
# spouse identity, residential address, occupation, income bracket and the IC
# numbers of everyone at the address. Every one of those is a Singpass field,
# and Rule 4 plus redact_nric() mean an NRIC typed into WhatsApp reaches the
# ticket as [REDACTED-ID] anyway. PENDING_DOCUMENTATION below puts it on the
# ticket as the salesperson's next step instead.

# Human-readable name for each service, used in prompts and log lines. Owned
# here rather than by a node module: find_merge_candidate() needs it and
# services must not import from graph.nodes (that direction is the other way
# round already — every node imports ticket_service).
SERVICE_LABELS = {
    "new_hiring": "hiring a new helper",
    "candidate_new_hiring": "finding work as a helper",
    "direct_hiring": "direct hire processing",
    "replacement": "replacing their current helper",
    "transfer": "a helper transfer",
    "transfer_employer": "a helper transfer",
    "renewal": "a work permit renewal",
    "insurance": "helper insurance",
    "home_leave": "home leave for their helper",
    "passport_renewal": "a passport renewal",
    "fee_enquiry": "our fees",
    "salary_enquiry": "helper salary",
    "dispute_salary": "a salary or leave issue",
    "missing_helper": "a helper who has gone missing",
    "complaint": "a complaint",
    "candidate_registration": "registering a helper for placement",
    # Not services, but they reach service_label() as topic keys — a ticket
    # raised for an unanswerable question, and the "Also asked about" line on a
    # merge. Without them the line read "Also asked about: their enquiry".
    "document_question": "required documents",
    "process_question": "how the process works",
    "general_question": "a general question",
    "case_enquiry": "their case status",
    "media_received": "a document they sent",
    "dispute_assault": "a safety report",
    "helper_complaint": "a helper's complaint",
}


def service_label(service_type: str | None) -> str:
    return SERVICE_LABELS.get(service_type or "", "their enquiry")


CANDIDATE_HIRING = "candidate_new_hiring"

# The three countries Ming Hwee recruits from, and the only three a job seeker
# can be taken through the registration for.
#
# Agency, 2026-09-11: "The bot should only proceed with the hiring flow if the
# candidate is from one of these three countries: Myanmar, Indonesia,
# Philippines. If the candidate provides any other country, the bot should
# clearly respond that we only help candidates from these three countries."
PLACEABLE_NATIONALITIES: tuple[str, ...] = (
    "the Philippines",
    "Indonesia",
    "Myanmar",
)

# Matched on SUBSTRINGS and tested in this order, because the alternative is a
# list of every way a person writes the name of her own country.
_PLACEABLE_PATTERN = re.compile(
    r"phil+ipp?in|filipin|pilipin"      # Philippines, Filipina, Pilipinas
    r"|indonesi|\bindo\b"               # Indonesia, Indonesian, "Indo"
    r"|myanmar|burma|burmese",
    re.IGNORECASE,
)

# The countries we do NOT place from, listed POSITIVELY rather than inferred
# from "did not match the three" - and that is the whole safety of this.
#
# An unrecognised answer is left UNDECIDED and the question is simply asked
# again, so a helper who answers "Java", "Cebu" or "from my village" is not
# turned away by a vocabulary gap; only somebody who actually names a country
# we cannot place is. The cost runs the right way round: a missed decline is
# one conversation a consultant closes, a wrong decline is a woman told to go
# away who should not have been.
#
# Singapore and Hong Kong are deliberately ABSENT. A helper already working
# here, or who worked two contracts in Hong Kong, can easily answer this
# question with where she IS rather than where she is from - and `current_location`
# asks her that separately a few questions later.
_UNPLACEABLE_PATTERN = re.compile(
    r"\bindian?\b|\bsri\s?lanka|\bbangladesh|\bnepal|\bcambodia|\bkhmer"
    r"|\bvietnam|\bthailand\b|\bthai\b|\bmalaysia|\bchina\b|\bchinese\b"
    r"|\bpakistan|\bethiopia|\bkenya|\buganda|\bnigeria|\bghana"
    r"|\btimor|\blaos?\b|\blaotian|\bbrunei",
    re.IGNORECASE,
)


def nationality_state(value: Any) -> str:
    """"supported" | "unsupported" | "undecided" for a job seeker's country.

    Three states rather than two, for the same reason Gate has three: a value
    nobody recognises is not evidence of anything, and closing on it is how a
    correct answer gets treated as a wrong one (2026-09-08, `requirement`).

    Placeable is tested FIRST, so "Chinese Indonesian" is Indonesian rather than
    Chinese - the one collision in the two lists, and it resolves the right way.
    """
    text = str(value or "").strip()
    if not text:
        return "undecided"
    if _PLACEABLE_PATTERN.search(text):
        return "supported"
    if _UNPLACEABLE_PATTERN.search(text):
        return "unsupported"
    return "undecided"


# An EMPLOYER's transfer request. Its own service rather than a remap onto
# new_hiring, and that distinction is the whole point: the topic key a ticket is
# blocked against is the service key. Folding an employer's transfer into
# new_hiring (the first fix for the helper-questionnaire bug) meant that once a
# hiring ticket existed, "I also want a transfer" computed the SAME topic key,
# so the graph read a brand-new request as a follow-up on the parked hiring
# topic and answered "a live agent will connect with you shortly" forever
# without ever collecting anything. Live, 2026-09-02 18:34-18:45. A separate key
# keeps the corrected employer-side questions AND its own ticket.
# Helper insurance. Named by the client (2026-09-04) as a small-ticket service
# alongside work permit and passport renewal — one we quote, explain and carry
# forward rather than hand straight to a consultant. Its own service key, not a
# remap onto `renewal`, for the reason spelled out above TRANSFER_EMPLOYER: the
# blocked-topic key IS the service key, so folding it into renewal would make an
# insurance question read as a follow-up on an already-parked permit renewal.
# cb_tkt_service_check does not allow 'insurance', so TICKET_SERVICE_FALLBACK
# files it under 'renewal' with the true key in captured_info.topic_key.
INSURANCE = "insurance"

TRANSFER_EMPLOYER = "transfer_employer"

# A helper who has run away, gone missing or not come back (2026-09-29). Its
# own service rather than a dispute_assault: see the note on _MISSING_HELPER in
# intent_classifier for the live conversation that made the difference.
MISSING_HELPER = "missing_helper"

# A client lodging a complaint about us - our service, a member of staff, how
# their case has been handled (2026-10-07). Its own service, never folded into
# whatever was being collected: live on conversation 26, "Hi / I want to lodge
# a complaint" was glued to the direct-hire intake the client had opened
# twenty minutes earlier, answered "please share your complaint in writing ...
# is there anything else I can help you with?" from clause 10.1 of the Service
# Agreement, and when he described it the next message was the next direct-hire
# question. No ticket, no reference, nobody told. The agency: "a complaint needs
# to have a clear expectation ... it should ask for details and provide [a]
# complaint / ticketing number". Pay and leave disputes keep dispute_salary.
COMPLAINT = "complaint"

# A helper's own complaint under Thomas's guidelines (app/graph/complaint_triage.py).
# Its topic key on captured_info, kept apart from every other topic; the stored
# service_type is dispute_assault or dispute_salary, which is what puts it on the
# portal's Complaints tab.
HELPER_COMPLAINT = "helper_complaint"

# What the client is told about the wait, and the number to call if it cannot
# wait. Both are the agency's own words (2026-10-07: "a senior team member will
# contact you within [one working day]. For urgent matters, you can reach us at
# 65342277"). One place, because the opening message and the closing message
# both say it and must never disagree.
COMPLAINT_RESPONSE_TIME = "within one working day"
COMPLAINT_URGENT_PHONE = "6534 2277"

# What the classifier calls a helper offering herself for placement. It is an
# intent name, not a flow — resolve_service() maps it onto CANDIDATE_HIRING.
CANDIDATE_REGISTRATION = "candidate_registration"

# Flows a helper drives herself. §5: employers never initiate a transfer.
CANDIDATE_SERVICES = {CANDIDATE_HIRING, "transfer"}

# Asked once at the end of the two lead-creating flows (§2 step 4, §3). Not in
# the §22 list because it is not required — plenty of clients have no email.
# Asked LAST in every flow it appears in, never near the top. A client who has
# opened a WhatsApp chat has already told us how to reach them; asking for an
# email as the second question reads as a form, and it was the second thing a
# real employer enquiry got asked before anyone had established what she wanted.
# It stays optional and max_asks=1, so it is offered once at the end and dropped
# without complaint — by then the client has answered everything that qualifies
# them, and the lead is already open on their name and number regardless.
# Only ask for an address once they have said they want updates by email.
# Agency feedback, 2026-09-04: the bot asked "do you have an email I can note
# down?" and the client answered "please update through this phone number
# whatsapp" — we had chosen the channel for them, then asked for the one detail
# that channel needs. Their suggested wording is the field below.
# Naming the OTHER channel is not a refusal of this one. The excludes here used
# to be ("whatsapp", "whats app", "here", "this number", "phone", "text",
# "chat") — the names of the alternative — and `excludes` is checked FIRST, so
# every way of saying "both" closed the gate, including the ones that say the
# word email outright. Agency test, 2026-09-17, direct hire: the client answered
# "both", was never asked for an address, and wrote "i said both then why you
# didnt ask for email". Measured across the family: "both", "both email and
# whatsapp", "email and whatsapp", "whatsapp and email", "email as well as
# whatsapp" and "send to both my email and here" were ALL closed. Only "email
# too" survived, and only because it happens to contain no exclude word.
#
# Those excludes were never needed: an answer naming only WhatsApp matches
# nothing here, and a gate with no match is closed already. What `excludes` is
# FOR is a negation that contains the match word — "no email", the same shape as
# "no, I don't have pets" containing "have" — so that is what it holds now.
_WANTS_EMAIL = Gate(
    "update_channel",
    # "both"/"either"/"any" are answers to a two-way question that include the
    # email half. The leading word boundary in _mentions does the delicate work
    # unaided: "neither" does NOT match "either", because a letter precedes it.
    ("email", "e-mail", "mail", "both", "either", "any"),
    excludes=(
        "no email",
        "no e-mail",
        "no mail",
        "not email",
        "not e-mail",
        "without email",
        "dont have",
        "don't have",
        "do not have",
        "dont use",
        "don't use",
    ),
)

# Which channel first, then the address only if they picked email.
#
# The question names "both" because it is a real answer and the old either/or
# wording hid it — a client who wants both had to volunteer a word the question
# had not offered. Three options named literally, so _field_guidance takes its
# "name them all" branch rather than dropping two in as examples.
_UPDATE_CHANNEL = Field(
    "update_channel",
    "how they would like to be kept updated",
    "Would you prefer updates by email, here on WhatsApp, or both?",
    max_asks=1,
    optional=True,
    group="staying in touch",
    options=("email", "WhatsApp", "both"),
)

_EMAIL = Field(
    "email",
    "email address",
    "What email should I send the updates to?",
    max_asks=1,
    optional=True,
    group="staying in touch",
    gate=_WANTS_EMAIL,
)

# §5 step 3 read with §0: the number is already known, so the question is
# whether to use it — never "what is your number".
_CONTACT_NUMBER = Field(
    "contact_number",
    "which number to use",
    "Is this the best number to reach you on, or would you prefer we use another one?",
    max_asks=1,
    optional=True,
)

# A case ID the client does not have must not block the flow (§23.5).
# No flow calls this any more (2026-09-04). Kept, not deleted: the client's
# objection is to ASKING for a case ID, not to the concept — a client who
# volunteers one is still recorded, and a future flow may want it back. The
# case itself is found from the phone number by contact.find_active_case().
def _case_id() -> Field:
    return Field("case_id", "case ID", "May I have your case ID?", max_asks=1, optional=True)


# Direct hire: the notice-period / clearance question only makes sense for a
# helper who is still working for somebody.
#
# It keyed on `employment_status` until 2026-09-17, when that field and
# `helper_location` were collapsed into the one question that actually changes
# the processing route (see `helper_transfer_case` below). A helper who IS in
# Singapore on a work permit under another employer is precisely the one with a
# release to get, so the single question answers this gate too and the pairing
# is tighter than it was: the old gate could open on a helper employed
# overseas, for whom "clearance from her current employer" means something
# quite different.
#
# `excludes` is checked first, which is what keeps "free to take a new job" and
# "between jobs" from matching on the word they contain - and, on a yes/no
# question, what keeps "no, she is not working for anyone" from opening on
# "working". A bare "no" matches nothing here and is closed already, which is
# the 2026-09-17 lesson about excludes: they are for a negation that CONTAINS
# the match word, never for naming the alternative.
_STILL_EMPLOYED = Gate(
    "helper_transfer_case",
    ("employ", "working", "works", "still with", "yes", "has a job"),
    excludes=(
        "not working",
        "no longer",
        "free",
        "between jobs",
        "never",
        "unemployed",
        "finished",
        "ended",
        "back home",
        "no job",
    ),
)


# --- Gates on the employer flow --------------------------------------------
#
# Each keys off an answer already given, so the detail questions only appear
# for the households they apply to: an eldercare-only client is never asked
# how old the children are, and a client with no pets is never asked the breed.
# "all of the above" deliberately opens both care gates.

_CHILDCARE = Gate(
    "requirement",
    ("child", "kid", "baby", "infant", "toddler", "newborn", "son", "daughter",
     "all of the above", "all", "everything", "both"),
)

_ELDERCARE = Gate(
    "requirement",
    ("elder", "senior", "old", "aged", "grandma", "grandmother", "grandpa",
     "grandfather", "parent", "mother", "father", "mum", "mom", "dad",
     "bedridden", "dementia", "stroke",
     "all of the above", "all", "everything", "both"),
)

_HAS_PETS = Gate(
    "pets",
    ("yes", "have", "dog", "cat", "bird", "fish", "hamster", "rabbit", "tortoise"),
    # "no pets" and "no, I don't have any" both contain a match term. Checked
    # first, so a negative answer closes the gate rather than opening it.
    excludes=("no pet", "none", "nope", "don't", "dont", "do not", "haven't", "havent"),
)

# The two opposite things an employer means by "transfer", as answered by
# transfer_direction. Everything after that first question is gated on it.
#
# Live complaint, 2026-09-04: "I'm looking for a transfer helper" was answered
# "May I know the helper's name?" — of someone who has not met her yet. The
# client's analogy: you would not ask for the developer's name from somebody who
# said they were looking to hire a developer. So the helper's name and the
# reason are asked ONLY of an employer releasing their own helper, and someone
# taking one on gets requirement questions instead.
_TAKING_ON_TRANSFER = Gate(
    "transfer_direction",
    ("taking on", "take on", "looking for", "looking to hire", "hire", "find",
     "want a transfer", "need a transfer", "new helper", "transfer helper", "take over"),
    excludes=("releas", "let her go", "let go", "my current", "transfer out",
              "send her", "my helper", "existing helper", "my own", "return her",
              "returning"),
)

# A home leave the HELPER is asking for herself. `requested_by` is written by
# the collector on every home-leave turn ("helper" or "employer"), never asked,
# so for an employer this is closed and the employer's details are not even
# offered to the extractor.
_HELPER_ASKING_FOR_LEAVE = Gate("requested_by", ("helper",))

_RELEASING_HELPER = Gate(
    "transfer_direction",
    ("releas", "let her go", "let go", "my current", "transfer out", "send her",
     "my helper", "existing helper", "my own", "move her", "return her",
     "returning", "send her back"),
    excludes=("taking on", "take on", "looking for", "looking to hire",
              "want a transfer helper", "need a transfer helper"),
)

# 28 Dec 2026 (TRANSFER_HELPER_IN_MIND): a transfer client is asked whether
# they already have a helper in mind BEFORE her name is asked. The client's
# test: they picked a nationality and were asked for a helper's full name
# with no helper yet. A yes (or a name given earlier) keeps the name question;
# a no files "Wants recommendations - no helper yet" and the preference
# questions follow, closing with our team sharing suitable biodatas.
TRANSFER_HELPER_IN_MIND = settings.transfer_helper_in_mind
REPLACEMENT_NO_HELPER_NAME = settings.replacement_no_helper_name
RECOMMENDATIONS_VALUE = "Wants recommendations - no helper yet"
_HAS_HELPER_IN_MIND = Gate(
    "helper_in_mind",
    ("yes", "yeah", "yup", "have", "already", "named", "her name", "i do", "she is",
     "my helper", "my current"),
    excludes=("no", "nope", "not yet", "don't", "dont", "do not", "recommend", "suggest",
              "none", "nobody", "no one", "looking for", "haven't", "havent", "wants"),
)
_HELPER_IN_MIND_NO = re.compile(
    r"^\W*(?:no|nope|nah|not\s+yet|none|nobody|no\s+one)\b|\b(?:recommend|suggest|"
    r"don'?t\s+have|do\s+not\s+have|haven'?t\s+(?:got|found|decided)|looking\s+for|"
    r"wants?\s+recommendations?)\b",
    re.IGNORECASE,
)


def helper_in_mind_is_no(value: Any) -> bool:
    """Whether the answer to "do you already have a helper in mind?" is a no."""
    text = str(value or "").strip()
    return bool(text) and bool(_HELPER_IN_MIND_NO.search(text)) and not re.match(
        r"^\W*(?:yes|yeah|yup)\b", text, re.IGNORECASE)


def wants_recommendations(collected: dict[str, Any] | None) -> bool:
    return TRANSFER_HELPER_IN_MIND and helper_in_mind_is_no((collected or {}).get("helper_in_mind"))


_RENEWING_POLICY = Gate(
    "insurance_need",
    ("renew", "renewal", "existing", "expiring", "expire", "current policy"),
    excludes=("new", "first", "buying", "just checking", "not sure"),
)

# Who referred them is worth asking ONLY where the name means something to
# this office. Until 2026-09-22 this opened on any referral at all, so a client
# who answered "friend or family referral" was asked which member of their
# family it was - the agency, on reading it live: "this sounds a bit too weird
# and personal, asking specifically which member of the client's family
# recommended". They are right, and the name was useless to us either way: a
# friend's or a relative's name is somebody we hold no record of and can do
# nothing with. OUR OWN STAFF is the case that survives, because that name is
# on our own payroll and the referral is credited to them.
_REFERRED_BY_STAFF = Gate(
    "referral_source",
    ("staff", "your team", "one of your", "employee", "agent", "consultant",
     "someone from ming hwee", "from ming hwee", "your office"),
    excludes=("friend", "family", "relative", "word of mouth", "neighbour",
              "neighbor", "colleague"),
)


# Whether THIS helper came from us. Shared by `replacement` and, since
# 2026-09-17, by `renewal`.
#
# ANSWERED FROM THE RECORDS, never asked - see `info_collector._known_fields`,
# which fills this on every turn so the question below is dead text kept as the
# fallback. It was a live question for part of one day.
#
# The note that stood here said it had to be a question, because prior_hires
# says whether we have ever placed ANYONE with them and not whether we placed
# THIS helper (`placements.candidate_id` is null on most rows, so there is
# nothing to match her against). That is still true of a POSITIVE count and it
# is why the fill's third branch reports what we hold rather than claiming her.
# It was never true of a zero: an employer we have never placed anyone with
# cannot be employing a helper we placed. The agency said so on 2026-09-17
# having watched it asked - "if the user is new it means the work permit is not
# from Ming Hwee, then why this question come" - and they are right.
#
# And it is NOT the question this file bans. "Have you hired with us before?"
# is answered by `prior_hires` and is never put to anyone (2026-09-04); this
# asks where one particular helper came from, which our records genuinely
# cannot answer.
#
# The agency asked for it on `renewal` on 2026-09-17: "For services such as
# Work Permit Renewal, the service is not limited to existing agency clients.
# The bot should therefore identify whether the enquiry is for an existing
# client/helper, or a new client/helper, in which case the bot should collect
# the required information and determine whether a new case/file needs to be
# opened." One question answers that, and it is a question we already ask
# elsewhere in exactly those words - so it is shared rather than retyped, for
# the reason `_hiring_field` exists (see section 9.8).
_HELPER_FROM_US = Field(
    "helper_from_us",
    "whether the current helper came from us",
    "Is your current helper from Ming Hwee, or did you hire her elsewhere?",
    max_asks=2,
    options=("from Ming Hwee", "hired elsewhere"),
)


# The religions the office actually places against, written once.
#
# The employer's list is this plus "no preference"; the helper's list is this
# exactly. They are DERIVED from one tuple rather than typed twice, for the
# reason `_matched_options` exists (section 9.8) - the two halves of a matched
# pair offering different words is a match a consultant then has to make by
# eye. This pair cannot literally share a list, because "no preference" is not
# a thing anybody can BE; it is the same shape as `preferred_nationality`, and
# it is the second pairing of that shape rather than a new kind of exception.
#
# Taken from what is on file rather than from general knowledge: the live
# `candidates.religion` values are Roman Catholic, Christian (other) and Hindu,
# and Muslim and Buddhist are the two the three source countries supply that
# those six rows happen not to. Not exhaustive - `options_are_exhaustive` is
# still only ever set on her country - so a helper whose faith is not listed
# still answers with it.
_RELIGIONS: tuple[str, ...] = (
    "Muslim",
    "Christian",
    "Catholic",
    "Hindu",
    "Buddhist",
)


# Removed on Thomas's instruction, 2026-10-15; do not reintroduce unless he
# asks. "A generic yes tells us nothing useful for matching." Each switch
# stops ONE question everywhere it is asked - every employer flow and the
# candidate registration, so the two sides stay matched - by dropping its
# fields from SERVICE_FIELDS after the lists are built (see
# _REMOVED_QUESTION_KEYS below). Stop asking only: no column is touched and
# a value already collected stays on its ticket. True puts the question back.
ASK_LANGUAGES = False   # languages (employer), languages_spoken (candidate)
ASK_RELIGION = False    # helper_religion (employer), religion (candidate)
ASK_COOKING = False     # cooking (employer), cooking_ability (candidate); the
                        # cooking + special_duties pair is unwired with it
ASK_HOUSE_RULES = False  # additional_notes ("any other house rules ...")

# Thomas's wording decisions on the low-value yes/no questions, 2026-10-15.
# Each True is the new wording; False restores the old question.
# A helper's own flows: "Is this the best number to reach you on?" is never
# asked; the WhatsApp number she writes from is used (info_collector fills it).
CONTACT_NUMBER_FROM_WHATSAPP = True
# Extra duties asked as WHICH, not yes/no, on both sides; the items are stored.
WHICH_DUTIES_WORDING = True
# Salary asked as a figure, not "do you have one in mind?".
SALARY_AS_A_FIGURE = True
# Nationality asked as a choice, not "do you have a preferred nationality?".
NATIONALITY_AS_A_CHOICE = True
# The fields asked as which/what under those switches; info_collector tells the
# model not to turn them back into yes/no.
NOT_YES_NO_KEYS: frozenset[str] = frozenset(
    (("special_duties", "duties_willing") if WHICH_DUTIES_WORDING else ())
    + (("budget", "expected_salary") if SALARY_AS_A_FIGURE else ())
    + (("preferred_nationality",) if NATIONALITY_AS_A_CHOICE else ())
)


# Dec 2026 FIX 1. False = the question as it was.
HOUSEHOLD_Q_V2_ENABLED = settings.household_q_v2_enabled
HOUSEHOLD_QUESTION = (
    "How many people live in your household? Please specify whether they are adults, "
    "elderly parents and/or children."
    if HOUSEHOLD_Q_V2_ENABLED
    else "How many people live in your household, and who are they - "
    "for example adults, elderly parents, and children?"
)

SERVICE_FIELDS: dict[str, list[Field]] = {
    # §2 — employer lead flow.
    #
    # Ordered identity first, then requirements, which is a deviation from the
    # §22 listing. The lead is opened as soon as the client gives their name, so
    # the questions that make them contactable come before the ones that qualify
    # them: a client who stops answering after two messages still leaves a lead
    # sales can ring, rather than a care type attached to nobody.
    #
    # The list past the §22 minimum is what an agent actually needs before they
    # can quote or shortlist anybody. With only four questions the bot was
    # closing an enquiry after two exchanges and handing over a ticket that said
    # little more than "wants a helper" — the agent then had to start the
    # conversation over. Everything added here is asked once and let go if it is
    # not answered, so a client in a hurry is still never blocked.
    "new_hiring": [
        # --- About them ---
        Field("full_name", "name", "May I know your name?", group="who they are"),
        # Asked about US, not about hiring in general — and only when the
        # database cannot answer it. `placements` records every helper we have
        # actually placed, so info_collector fills this field outright for an
        # employer with a placement on file and the question is never put.
        #
        # The old wording, "Is this your first time hiring a domestic helper?",
        # asked the wrong thing twice over. It asked about their whole hiring
        # history when what the agency needs to know is whether they are OUR
        # client, and it asked a returning client something our own records
        # already answered. Live, 2026-09-03: a client mid-transfer said
        # "Meanwhile I want to hire new helper" and was asked whether he had
        # ever hired a helper before — while telling us about the helper he
        # currently employs.
        Field(
            "first_time_hire",
            "whether they have hired through us before",
            "Have you hired a helper through our agency before, or will this be your "
            "first time hiring with us?",
            max_asks=2,
            group="who they are",
            options=("hired through us before", "first time with us"),
        ),
        # --- What they need ---
        #
        # requirement gates the two detail questions below it, so it is asked
        # before them and never after. Its own value is also what leads.requirement
        # is written from, which is why the key is unchanged from the four-question
        # version of this flow.
        Field(
            "requirement",
            "type of care",
            "What would you mainly need help with — childcare, eldercare, or general "
            "housework and cooking?",
            group="what they need",
            options=(
                "childcare",
                "eldercare",
                "general housework and cooking",
                "all of the above",
            ),
        ),
        Field(
            "children_detail",
            "the children",
            "How many children, and how old are they?",
            max_asks=2,
            group="what they need",
            gate=_CHILDCARE,
        ),
        Field(
            "elderly_detail",
            "the elderly family member",
            "Could you tell me a bit about them — their age, how mobile they are, and "
            "any medical conditions?",
            max_asks=2,
            group="what they need",
            gate=_ELDERCARE,
        ),
        # --- Their household ---
        Field(
            "household",
            "household size",
            # No brackets, and no options for _field_guidance to read into the
            # question. The agency, 2026-09-10: "do not ask for no. like 1-2,
            # 3-4, 5-6 which is looking wierd so only how many family members
            # are there". The brackets also capped the answer at the largest
            # one - a household of seven was shown "5-6" as the top choice
            # (2026-09-08, fixed then by naming all four, which is what they
            # have now asked to remove). A plain question takes any number.
            # Dec 2026 FIX 1 (HOUSEHOLD_Q_V2_ENABLED), Thomas's wording,
            # approved: "'who they are' does not sound nice" (29 Nov 2026).
            HOUSEHOLD_QUESTION,
            max_asks=2,
            group="their household",
        ),
        Field(
            "home_type",
            "type of home",
            "What type of home are you in - an HDB flat, a condo, a private "
            "apartment, or landed property?",
            max_asks=2,
            group="their household",
            options=(
                "HDB",
                "condo",
                "private apartment",
                "landed property",
            ),
        ),
        # "Understand house type, bedrooms and bathrooms" — the agency's own
        # new-hiring process, 2026-09-07. `home_type` says what kind of place
        # it is; this says how much of it there is to clean, which is the half
        # a helper is actually matched on: a 5-bedroom landed house and a
        # 2-bedroom condo are the same answer to `home_type` and completely
        # different jobs. Optional and asked once — this is a 25-field flow and
        # a client who has given the house type has usually said enough to
        # shortlist, so it must never become another blocking question.
        Field(
            "home_size",
            "how many bedrooms and bathrooms",
            "How many bedrooms and bathrooms are there?",
            max_asks=1,
            optional=True,
            group="their household",
        ),
        # commitments.share_room on the candidate form. A hard filter, not a
        # preference: every helper is profiled on whether she will share a room,
        # and plenty will not. Asking the employer nothing about it left the
        # matching side missing one of its three big constraints.
        Field(
            "helper_room",
            "her sleeping arrangement",
            "Will she have her own room, or would she be sharing?",
            max_asks=2,
            group="their household",
            options=(
                "own room",
                "sharing with a child",
                "sharing with an elderly family member",
                "shared space, not a separate room",
            ),
        ),
        Field(
            "pets",
            "whether they have pets",
            "Do you have any pets at home?",
            max_asks=2,
            group="their household",
            options=("no pets", "yes"),
        ),
        Field(
            "pet_detail",
            "the pets",
            "What kind, and how many?",
            max_asks=2,
            group="their household",
            gate=_HAS_PETS,
        ),
        Field(
            "languages",
            "languages spoken at home",
            "What languages are spoken at home? You can name more than one — "
            "English, Mandarin, Malay, Hokkien, Teochew, Cantonese, Tamil, or "
            "anything else.",
            max_asks=2,
            group="their household",
            options=(
                "English",
                "Mandarin",
                "Malay",
                "Hokkien",
                "Teochew",
                "Cantonese",
                "Tamil",
                "other",
            ),
        ),
        # --- Their preferences ---
        #
        # Everything from here down is optional bar the nationality: a client who
        # has answered eleven questions has earned the right to stop, and each of
        # these is asked once and let go. They are still worth asking — an agent
        # shortlisting without a budget or a rest-day expectation is guessing.
        Field(
            "preferred_nationality",
            "nationality preference",
            "Which nationality would you prefer: Filipino, Indonesian, Myanmar, "
            "or no preference?" if NATIONALITY_AS_A_CHOICE else
            "Do you have a preferred nationality?",
            group="their preferences",
            options=("Filipino", "Indonesian", "Myanmar", "no preference"),
            # The three we place, or none: nothing outside them to invite
            # (the replay offered "or something else?").
            options_are_exhaustive=NATIONALITY_AS_A_CHOICE,
        ),
        # Asked at the agency's instruction, 2026-09-17, and asked in place of
        # the pork/beef question rather than beside it - their words, after the
        # trade was put to them explicitly.
        #
        # Named in full in the written question so `_field_guidance` takes its
        # "name them all" branch. With six options and none of them in the
        # question it would pick two or three as examples, and a Hindu
        # household shown "Muslim or Christian" reads that as the whole of what
        # we place - the 2026-09-07 languages defect, which is the reason that
        # branch exists.
        Field(
            "helper_religion",
            "any preference on her religion",
            "Is there a religion you would prefer for her - Muslim, Christian, "
            "Catholic, Hindu, Buddhist, or no preference?",
            max_asks=1,
            optional=True,
            group="their preferences",
            options=_RELIGIONS + ("no preference",),
        ),
        # candidates.age and candidates.experience_years are both columns the
        # office filters on; neither had an employer-side counterpart, so a
        # consultant had to ring back for them before shortlisting anyone. One
        # question, because they are one thought.
        Field(
            "helper_profile",
            "the age and experience they want",
            "Any preference on her age, or how much experience she should have?",
            max_asks=1,
            optional=True,
            group="their preferences",
            # Options deliberately REMOVED, not reworded. _field_guidance drops
            # a field's options into the question as examples, so these came out
            # live as "how old would you prefer her to be, and should she have
            # at least 2 years of experience or previous Singapore experience?"
            # The agency, 2026-09-10: "dont now write these numbers 30-40 just
            # normaly ask age and experiece in good manner". The written
            # question already asks for both, and the brackets only narrowed the
            # answer a client would otherwise give in their own words.
        ),
        # The agency's process asks for the preferred EXPERIENCE type, and
        # names four: first-timer, ex-Singapore, ex-abroad, transfer
        # (2026-09-07). The old two-way question — "transfer, or a new hire
        # from overseas?" — could not record the distinction the office
        # actually filters on, because "new hire from overseas" collapses a
        # helper who has never left home with one who has already worked two
        # contracts in Hong Kong. Those are different people at different
        # salaries. Same key, so nothing downstream moves; only the question
        # and the option set widen.
        Field(
            "hire_source",
            "the kind of experience they want",
            "Are you open to a first-timer, or would you rather someone with "
            "experience - either she has worked in Singapore before, worked "
            "abroad, or is a transfer helper already here?",
            max_asks=1,
            optional=True,
            group="their preferences",
            options=(
                "first-timer",
                "worked in Singapore before",
                "worked abroad",
                "transfer helper already in Singapore",
                "no preference",
            ),
        ),
        # The pork/beef half went on 2026-09-17, replaced by `helper_religion`
        # below. The agency was shown that the pair of pork/beef questions was
        # the only place a placement's dietary constraint was captured on BOTH
        # sides of the desk, and answered: "in place of this ... ask the
        # religion question because that is priority."
        #
        # `no pork` and `no beef` left the OPTIONS with the clause, because
        # leaving them would half-ask the question that was just removed -
        # `_field_guidance` drops two or three options in as examples, so the
        # bot would have gone on saying "such as no pork or no beef" with the
        # question itself no longer asking it. `halal kitchen` and `vegetarian`
        # stay: those describe the client's own kitchen, which is a cooking
        # requirement and not a question about anybody's faith.
        Field(
            "cooking",
            "cooking requirements",
            # "i want childcare then why you are asking the cooking related
            # question" - the agency, 2026-09-18, mid-transfer, having
            # answered `requirement` with childcare alone. The old wording
            # ("any particular cooking you would want her to handle") takes
            # it as read that she will be cooking and asks only which kind,
            # so a household that has just said childcare is being asked to
            # choose between cuisines it never asked for.
            #
            # Reworded rather than GATED on `requirement`, and that is the
            # whole of the decision. A gate here would make
            # `_gates_are_exhaustive` true for `requirement` - measured:
            # childcare opens children_detail, eldercare opens
            # elderly_detail, "all of the above" opens children_detail, and
            # a cooking gate would cover "general housework and cooking" -
            # which switches `_undecidable_gate_keys` ON for that field and
            # reinstates the 2026-09-08 defect where "General house work"
            # was blanked and re-asked three times. An employer hiring for
            # childcare may still want her to cook for the children, so the
            # question is worth asking; it is the presumption that was
            # wrong.
            #
            # It opens with an auxiliary, so `_yes_no_question` recognises
            # it and a bare "no" closes it instead of being re-asked
            # (2026-09-09).
            "Would she need to do any cooking, and if so, any particular kind?",
            max_asks=1,
            optional=True,
            group="their preferences",
            options=(
                "Chinese",
                "Malay",
                "Indian",
                "Western",
                "halal kitchen",
                "vegetarian",
                "no specific requirement",
            ),
        ),
        # commitments.window_clean / wash_car / gardening / go_marketing /
        # hand_wash. Every candidate answers all five on her own form; the
        # employer was asked none of them, so five of the nineteen matching
        # commitments had nothing to match against. One question rather than
        # five, in the form's own wording so the extractor maps them cleanly.
        Field(
            "special_duties",
            "duties beyond ordinary housework",
            "Which of these would she need to do: window cleaning, car washing, "
            "gardening, grocery shopping, hand-washing laundry, or none?"
            if WHICH_DUTIES_WORDING else
            ("Beyond the usual cleaning and cooking, would she need to do things "
             if ASK_COOKING else
             "Beyond the usual housework, would she need to do things ")
            + "like high-rise window cleaning, car washing, gardening, grocery "
            "marketing, or hand-washing laundry?",
            max_asks=1,
            optional=True,
            group="their preferences",
            options=(
                "window cleaning (high-rise)",
                "car washing",
                "gardening / plant care",
                "marketing / grocery shopping",
                "laundry - hand wash",
                "none of these",
            ),
        ),
        # SGD, spelled out, on BOTH sides as of 2026-09-16.
        #
        # The 2026-09-11 change put "in SGD" on the helper's
        # `expected_salary` only, and argued the asymmetry was the point:
        # "an employer reading '$600-700' is in Singapore and cannot read
        # it as anything else". The agency disagreed on seeing the employer
        # flow - "also not asking salary range in SGD" - and they are the
        # ones who answer the phone when a client has budgeted in the wrong
        # currency.
        #
        # The bands carry the currency rather than the question alone,
        # because `_field_guidance` reads the OPTIONS into the spoken
        # question: live on 2026-09-16 that produced "such as below $500,
        # $500-600, or $600-700?" with no currency named anywhere. And
        # because `expected_salary` takes these same options through
        # `_matched_options("budget")`, changing them here changes her side
        # too, so the two halves of the pairing still offer the same words -
        # which is the whole reason that helper exists.
        #
        # The DIGITS are untouched on purpose. They are what
        # `ungrounded_figures` grounds the reply on (2026-09-09 D, where
        # every budget turn was being binned), so 500/600/700/800 must stay
        # exactly as they are.
        Field(
            "budget",
            "monthly salary budget",
            # The examples come from the options, which _effective_options
            # starts at the nationality's salary floor (kb_rules).
            "What monthly salary are you budgeting for her?" if SALARY_AS_A_FIGURE else
            "Do you have a monthly salary budget in mind, in SGD?",
            max_asks=1,
            optional=True,
            group="their preferences",
            options=(
                "below SGD 500",
                "SGD 500-600",
                "SGD 600-700",
                "SGD 700-800",
                "above SGD 800",
                "not sure yet",
            ),
        ),
        Field(
            "rest_day",
            "rest day arrangement",
            "How would you want to handle her rest days?",
            # Twice, not once: live (4551, 2026-10-08) the client used the
            # turn to answer the budget question before it, so a single ask
            # filed this "not provided" without his ever answering it.
            max_asks=2,
            optional=True,
            group="their preferences",
            # Plain words. "compensation in lieu" went out live (4551,
            # 2026-10-08) and the client later asked what the "relaxation
            # point" question had meant.
            options=("a weekly day off", "working on her rest day for extra pay", "flexible"),
        ),
        # --- When they need someone ---
        Field(
            "start_timeline",
            "start date",
            "How soon are you hoping to have someone start?",
            max_asks=2,
            group="timing",
            options=(
                "as soon as possible - within 2 weeks",
                "within 1 month",
                "within 2 months",
                "just exploring for now",
            ),
        ),
        # --- Anything else ---
        #
        # Also the bucket for a requirement the client volunteers that no other
        # field covers. Live, 2026-09-03: "She shouldn't do smoke and drinks not
        # allowed in my home please" was recorded nowhere and never mentioned
        # again — the label said only "anything else we should know", which is
        # not something an extractor reads a house rule into. The client noticed
        # ("Did you read this?") and had to ask twice before we acknowledged it.
        Field(
            "additional_notes",
            "any other requirements, house rules or preferences about the helper "
            # No "must be able to swim" here. It was written as an illustration of
            # the SHAPE of a requirement and reached a client verbatim — "...or
            # swimming ability?" — which the agency flagged as nonsense. An example
            # in a label is read as something to offer, so only requirements the
            # office really hears belong in one.
            "(e.g. no smoking, no drinking, no boyfriend, phone use during work)",
            "Anything else I should note down before I pull this together?",
            max_asks=1,
            optional=True,
            group="anything else",
        ),
        # --- Where they came from ---
        Field(
            "referral_source",
            "how they heard about us",
            "How did you hear about Ming Hwee?",
            max_asks=1,
            optional=True,
            group="how they found us",
            # "returning client" was an option until 2026-09-08, and the model
            # read the options straight into the question: "How did you hear
            # about Ming Hwee, such as through Google, a friend or family
            # member, social media, or are you a returning client?" - put to a
            # man whose placements we count on every single turn. Whether they
            # are returning is a matter of record, and offering it as an ANSWER
            # is the same defect as asking it outright, which has been banned
            # since 2026-09-04.
            options=(
                "Google search",
                "friend or family referral",
                "social media",
                "staff referral",
            ),
        ),
        Field(
            "referrer_name",
            # The label and the question both say STAFF now, so neither the
            # ticket nor the spoken question can drift back to asking after a
            # relative. Live before the gate narrowed, off the plain wording:
            # "Who in your family referred you to Ming Hwee?"
            "which of our staff referred them",
            "Which of our staff referred you?",
            max_asks=1,
            optional=True,
            group="how they found us",
            gate=_REFERRED_BY_STAFF,
        ),
        _UPDATE_CHANNEL,
        _EMAIL,
    ],
    # §3 — candidate lead flow. Separate from new_hiring: a job seeker is never
    # asked an employer's questions. Same identity-first ordering.
    "candidate_new_hiring": [
        Field("full_name", "name", "May I know your name?", group="who she is"),
        # The three countries, named in the question. Until 2026-09-11 this was
        # a bare "Which country are you from?" with NO options, and the note
        # beside the matched pair said constraining her to three would "turn a
        # Sri Lankan applicant away at the first question". The agency has since
        # said that is exactly the intended behaviour: "The bot should only
        # proceed with the hiring flow if the candidate is from one of these
        # three countries ... If the candidate provides any other country, the
        # bot should clearly respond that we only help candidates from these
        # three countries." So she is turned away - kindly, with the reason, and
        # with her follow-up questions answered - by nationality_state() below
        # and _UNPLACEABLE_NATIONALITY in info_collector.
        #
        # Naming them in the QUESTION is half the fix on its own: it constrains
        # the answer space, so the extractor has something to map onto and a
        # helper who would have written "Java" writes "Indonesia".
        Field(
            "nationality",
            "nationality",
            "Which country are you from - the Philippines, Indonesia or "
            "Myanmar?",
            group="who she is",
            options=PLACEABLE_NATIONALITIES,
            # The three ARE the answer space, so the question must not offer a
            # fourth - see Field.options_are_exhaustive.
            options_are_exhaustive=True,
        ),
        # Asked outright on 2026-09-10, and it is the first thing on the
        # candidates table: `age` is a column, and the EMPLOYER is asked for an
        # age preference (`helper_profile`) on every hiring enquiry. Without it
        # a consultant holding "someone in her thirties" on one side has
        # nothing to match on the other.
        Field("age", "age", "May I know your age?", max_asks=2, group="who she is"),
        # Her half of the pairing the agency asked for on 2026-09-17. Asked of
        # her, about her - the employer states a preference, she states a fact -
        # which is what makes the two matchable at all.
        #
        # "no preference" is deliberately NOT in her list: it is an answer to
        # the employer's question and not a thing anybody can be. The list is
        # otherwise the employer's, derived from the same tuple rather than
        # retyped.
        #
        # Her key is `religion` and his is `helper_religion`, which is the
        # 2026-09-10 rule: a candidate key never reuses a portable employer
        # key, or an employer's stated preference is carried into a helper's
        # file as her own faith.
        Field(
            "religion",
            "her religion",
            "May I know your religion - Muslim, Christian, Catholic, Hindu, "
            "Buddhist, or another faith?",
            max_asks=1,
            optional=True,
            group="who she is",
            options=_RELIGIONS,
            multiple_answers=False,
        ),
        # The categories here are deliberately WORD FOR WORD the ones the
        # employer's `requirement` field offers. A consultant matching this
        # helper to a family reads both sides of the same pairing, so if one
        # side said "eldercare" and the other "caring for the elderly" the
        # match has to be made by eye. Change these two lists together or not
        # at all.
        Field(
            "work_scope",
            "the work she can take on",
            "What kind of work are you able to take on — childcare, eldercare, or "
            "general housework and cooking?",
            max_asks=2,
            group="what she can do",
            options=(
                "childcare",
                "eldercare",
                "general housework and cooking",
                "all of the above",
            ),
        ),
        Field(
            "experience",
            "experience",
            "How many years of experience do you have as a helper?",
            max_asks=2,
            group="what she can do",
        ),
        # Deliberately separate from work_scope: what she is WILLING to do and
        # what she has actually been employed to do are different facts, and the
        # gap between them is exactly what a consultant needs to see. "I can do
        # all of the above" with two years of childcare only is a placeable
        # helper, but not for a bedridden grandmother.
        Field(
            "experience_field",
            "the work she has actually done before",
            "Which of those have you actually worked in before?",
            max_asks=2,
            group="what she can do",
        ),
        Field(
            "current_location",
            "where they are now",
            "Are you currently in Singapore or still overseas?",
            max_asks=2,
            group="where she is and when she can start",
        ),
        Field(
            "availability",
            "availability",
            "When would you be able to start?",
            max_asks=2,
            group="where she is and when she can start",
        ),
        # _UPDATE_CHANNEL and _EMAIL are appended with the matching questions
        # below, so "how should we reach you" stays the LAST thing asked.
    ],
    # §6 — direct hire. Was an EMPTY LIST, which is not the same as "no
    # questions": the intent routed to the collector, the collector found
    # nothing to ask, `info_complete` fired on the first turn, and the ticket
    # that reached an agent said "wants us to process a helper they have
    # already chosen" and nothing else — not who she is, not where she is, not
    # whether she is free to start. The agent had to begin the conversation
    # again.
    #
    # The six helper questions are the agency's own list (service process
    # table, 2026-09-07), in their order: who she is and how to reach her, then
    # where she is, then what has to be unwound before she can start. Their
    # note on the timeline is that there isn't one — it depends on her
    # location, nationality, employment status, availability and any notice or
    # clearance — which is exactly why all five are asked before anyone quotes
    # a date. The answer to "how long will it take" lives in the knowledge base
    # (Ming Hwee Service Notes), not here.
    #
    # `notice_clearance` is gated on her being employed: a helper already back
    # in her home country has nothing to serve out, and asking reads as though
    # we have not listened. Keys are deliberately `helper_`-prefixed so none of
    # them collide with the candidate flow's own `nationality` / `availability`,
    # which mean the opposite person.
    "direct_hiring": [
        Field("full_name", "name", "May I know your name?", group="who they are"),
        Field(
            "helper_name",
            "the helper's full name",
            "May I know the full name of the helper you would like to hire?",
            max_asks=2,
            group="the helper",
        ),
        Field(
            "helper_nationality",
            "the helper's nationality",
            "Which country is she from?",
            max_asks=2,
            group="the helper",
            options=(
                "Philippines",
                "Indonesia",
                "Myanmar",
                "India",
                "Sri Lanka",
                "other",
            ),
        ),
        # ONE question where there were two, 2026-09-17. `helper_location`
        # asked where she is ("here in Singapore, back in her home country, or
        # working in another country?") and `employment_status` asked whether
        # she is working - and the agency's objection is that between them they
        # ask four things when only one of them changes what we do:
        #
        #     "That is the only scenario that requires a different regulated
        #      process, i.e. a transfer case governed by MOM requirements.
        #      Whether the helper is in her home country, unemployed, working
        #      in another country, or otherwise outside Singapore, does not
        #      change the standard placement workflow."
        #
        # So the routing is a yes/no and nothing else is asked. YES is a
        # transfer case; NO is a standard new placement, and we do not go on to
        # ask which country she is sitting in, because the answer cannot change
        # anything we then do.
        #
        # It is deliberately NOT given `options`. The old question carried
        # three, and `_field_guidance`'s non-exhaustive branch appends "make
        # clear they may give something not on the list" - which is what put
        # "or somewhere else" in front of a client on 2026-09-17, the same
        # shape as the "or another country?" defect on 2026-09-11. A yes/no
        # question has nothing to enumerate and nothing to invite. It opens
        # with an auxiliary, so `_yes_no_question` recognises it and a bare
        # "yes" or "no" closes it rather than being re-asked by `_BARE_YES_NO`.
        Field(
            "helper_transfer_case",
            "whether she is on a work permit here under another employer",
            "Is she currently in Singapore, working under a Work Permit with "
            "another employer?",
            max_asks=2,
            group="the helper",
        ),
        Field(
            "notice_clearance",
            "any notice period or clearance still to be completed",
            "Does she still have a notice period to serve, or any clearance to "
            "get from her current employer before she can leave?",
            max_asks=1,
            optional=True,
            group="the helper",
            gate=_STILL_EMPLOYED,
        ),
        Field(
            "helper_availability",
            "when she can start",
            "When would she be available to start?",
            max_asks=2,
            group="the helper",
        ),
        # Moved from question THREE to here, 2026-09-17, and made optional.
        #
        # The agency: "The bot should not request personal contact details at
        # the beginning of the conversation. Contact information should only be
        # requested after the user has received the relevant process, timeline
        # and applicable cost information and has shown intent to proceed."
        #
        # Their own transcript is the evidence. Asked third - before the client
        # had been told a single thing about how a direct hire works or what it
        # costs - "What is the best number to reach her on?" was answered "I'm
        # not comfortable to provide this information now." Asked here it comes
        # after the overview, after her nationality and after we know whether
        # this is a transfer case, which is the point at which somebody has
        # decided to go ahead. Optional so a client who still declines is not
        # blocked: a number we can ask for later is worth less than a
        # collection that completes.
        Field(
            "helper_contact",
            "the helper's contact number",
            "What is the best number to reach her on?",
            max_asks=2,
            optional=True,
            group="the helper",
        ),
        _UPDATE_CHANNEL,
        _EMAIL,
    ],
    # §4
    # §4 — replacement. Four questions were not enough to shortlist anybody:
    # the agent got a name, a reason and a date, then had to start the
    # conversation over to find out how long the current helper had been there,
    # whether we placed her in the first place, what the client wants instead,
    # and whether the outgoing helper is going home or to another employer —
    # which is the difference between a repatriation and a transfer out, and
    # decides who in the office picks the case up. Added at the client's request,
    # 2026-09-03.
    "replacement": [
        # Added 2026-09-09 alongside `renewal`, from the same complaint. Not
        # asked here either, so rule 1c had nothing to greet them with and the
        # lead carried a phone number and a helper's name.
        #
        # It was left OUT of NAME_FROM_RECORD_ONLY that day, on the grounds
        # that "nobody has objected to the push name on these two". On
        # 2026-09-10 they objected: the flow opened "Hi Vaidik Dubey ... may I
        # know your current helper's name?" on a number with no employer
        # record at all, so that name came straight off the WhatsApp profile.
        # It is in the set now.
        Field(
            "full_name",
            "name",
            "May I know your name?",
            max_asks=2,
            group="who they are",
        ),
        # 29 Dec 2026 (REPLACEMENT_NO_HELPER_NAME, the client's instruction): never
        # asked (missing_fields), kept on the ticket when they volunteer it.
        Field("helper_name", "helper's name", "May I know your current helper's name?", max_asks=2,
              optional=REPLACEMENT_NO_HELPER_NAME),
        Field(
            "helper_tenure",
            "how long the current helper has been with them",
            "How long has your current helper been with you?",
            max_asks=2,
        ),
        _HELPER_FROM_US,
        Field("reason", "reason for the replacement", "What is the reason for the replacement?"),
        Field(
            "current_helper_exit",
            "what happens to the current helper",
            "Are you sending your current helper back to her home country, or "
            "transferring her to another employer?",
            max_asks=2,
            options=("going home", "transferring to another employer", "not decided yet"),
        ),
        # ONE question, about the NEW helper, and the history here is worth
        # keeping because both ends of it were reported by the agency.
        #
        # It used to ask two things at once - "When are you planning to replace
        # her, and when would you ideally want the new helper to start?" - and
        # was closed by an answer to the first half. Their words, 2026-09-18:
        # "it didnt followup this question (when would you ideally like the new
        # helper to start?)". So it was split in two.
        #
        # The half that was split OFF was then removed the same day, on their
        # instruction after seeing it live: "why this question is asking [When
        # is your current helper planning to leave?] ... remove this question
        # because it does not make any sense in the flow." They are right, and
        # the transcript shows exactly why - asked when she was planning to
        # leave, the client answered "she is not planning to leave but want her
        # to leave my home". A replacement is the EMPLOYER ending it; she has
        # no plan of her own to report. The wording was mine and it flipped the
        # agency from the employer ("when are you planning to replace her") to
        # her, which is what made it nonsense.
        #
        # What the flow actually needs is the date somebody has to be in place
        # by, and that is this one question. `current_helper_exit` already
        # establishes WHERE she is going, which is the part a consultant acts
        # on. `_DETAIL_LABELS` renders this "Needed by" and `lead.py` reads the
        # same key for the lead's urgency - both true of the new helper's start
        # date and neither true of the old helper's departure.
        Field(
            "timeline",
            "when the new helper should start",
            "When would you ideally like the new helper to start?",
            max_asks=2,
        ),
        Field(
            "replacement_preferences",
            "what they want in the replacement helper",
            "What are you looking for in the replacement helper — nationality, "
            + ("experience, languages, " if ASK_LANGUAGES else "experience, ")
            + "or anything else that matters to you?",
            max_asks=2,
        ),
    ],
    # An EMPLOYER's transfer. "Transfer" means two opposite things from this
    # side — taking ON a helper already in Singapore, or RELEASING their own to
    # another employer — and a short message rarely says which. So the first
    # question is the one that disambiguates, and the rest are neutral enough to
    # fit either. Deliberately short: the transfer process itself (release
    # letter, MOM paperwork) is a consultant's job, so this qualifies the
    # request and hands over rather than running a full hiring questionnaire.
    # None of these is the helper's own permit or her employer's consent — the
    # employer cannot answer those, which is what four testers flagged.
    TRANSFER_EMPLOYER: [
        # Only the fields that are peculiar to a transfer live here. The
        # take-on half is appended below from new_hiring's own list, because it
        # is the same question - which helper suits this household - answered
        # against the same form.
        #
        # Client feedback, 2026-09-07: "Bot doesn't ask for my name or
        # addresses me if it knows." This was the only employer flow with no
        # `full_name`, so rule 1c had nothing to use and the lead carried a
        # phone number and nothing else. Portable, and filled from the WhatsApp
        # push name, so a client we already know is never asked.
        Field(
            "full_name",
            "name",
            "May I know your name?",
            max_asks=2,
            group="who they are",
        ),
        # THREE ways in, named in the question so _field_guidance reads them all
        # out. Live 2026-09-28, "Hi May I know your transfer package and
        # policy?" was answered "Is the helper currently working for you, or
        # are you helping her find a new employer?" - the model's paraphrase of
        # a two-option question, and both of its halves are the RELEASE. Thomas:
        # "It missed the most common third scenario: a prospective employer
        # simply looking to engage/hire a transfer helper ... The bot needs a
        # proper three-way intent check upfront." The third is his too: an
        # employer ending the arrangement "would typically just return her to
        # the agency", and as the guarantor may still ask about the process.
        # Returning her opens the same branch as releasing her - the agent
        # needs her name and the reason either way. Each option is written
        # into the question word for word, which is what puts _field_guidance
        # on its "name them all" branch rather than "drop two in as examples".
        Field(
            "transfer_direction",
            "what they need",
            "Are you taking on a transfer helper already in Singapore, releasing "
            "your current helper to another employer, or returning your current "
            "helper to us?",
            max_asks=2,
            options=(
                "taking on a transfer helper",
                "releasing your current helper",
                "returning your current helper",
            ),
            multiple_answers=False,
        ),
        # --- Releasing their own helper: these are about HER ---
        # 28 Dec 2026 (TRANSFER_HELPER_IN_MIND): asked before her name, and
        # her name only after a yes. Off, the name is gated on the direction
        # alone, as before.
        *([Field(
            "helper_in_mind",
            "helper in mind",
            "Do you already have a helper in mind for the transfer?",
            max_asks=2,
            gate=_RELEASING_HELPER,
        )] if TRANSFER_HELPER_IN_MIND else []),
        Field(
            "helper_name",
            "helper's name",
            "May I know the helper's name?",
            max_asks=2,
            optional=True,
            gate=_HAS_HELPER_IN_MIND if TRANSFER_HELPER_IN_MIND else _RELEASING_HELPER,
        ),
        Field(
            "reason",
            "reason for the transfer",
            "What is the reason for the transfer?",
            max_asks=2,
            optional=True,
            gate=_RELEASING_HELPER,
        ),
    ],
    # §5 — candidate flow. A HELPER transferring herself to a new employer.
    "transfer": [
        Field("helper_name", "name", "May I know your name?"),
        Field("reason", "reason for the transfer", "May I know the reason for the transfer?"),
        Field(
            "permit_expiry",
            "work permit expiry",
            "When does your current work permit expire?",
            max_asks=2,
        ),
        Field(
            "employer_consent",
            "current employer's consent",
            "Has your current employer agreed to the transfer?",
            max_asks=2,
        ),
        Field(
            "availability",
            "availability",
            "When would you be free to start with a new employer?",
            max_asks=2,
        ),
        _CONTACT_NUMBER,
    ],
    # §7, §8, §9 — a case ID alone identifies the case, but only if the client
    # has one to hand. These three are the flows where that most often fails
    # (a helper rarely knows her employer's case reference), which is how a
    # ticket ended up reading "passport renewal" and nothing else. The helper's
    # name and the relevant expiry date let an agent find the case either way.
    # Deliberately three questions and two of them optional. This is a
    # small-ticket service: the knowledge base already answers what is legally
    # required and what a policy costs, so the job here is to establish which of
    # the two situations they are in and get it to the desk — not to qualify.
    INSURANCE: [
        # Added 2026-09-09 alongside `renewal`, from the same complaint. Not
        # asked here either, so rule 1c had nothing to greet them with and the
        # lead carried a phone number and a helper's name. Left OUT of
        # NAME_FROM_RECORD_ONLY deliberately: nobody has objected to the push
        # name on these two, and filling it from the profile is itself the
        # 2026-09-01 fix - this only gives the flow a question to fall back on
        # when there is no usable push name, so the lead carries a name.
        Field(
            "full_name",
            "name",
            "May I know your name?",
            max_asks=2,
            group="who they are",
        ),
        Field(
            "insurance_need",
            "what they need",
            "Are you buying insurance for a new helper, or renewing an existing "
            "policy?",
            max_asks=2,
            options=(
                "a new policy",
                "renewing an existing policy",
                "just checking what is required",
            ),
        ),
        Field(
            "helper_name",
            "helper's name",
            "May I know your helper's name?",
            max_asks=2,
            optional=True,
        ),
        Field(
            "policy_expiry",
            "when the current policy ends",
            "When does her current policy end?",
            max_asks=1,
            optional=True,
            gate=_RENEWING_POLICY,
        ),
    ],
    # No _case_id(), for the same reason passport_renewal has none: the client
    # grouped work permit renewal WITH passport renewal as a small-ticket
    # service, and their standing rule is that a reference number is never asked
    # for when the phone number already identifies the client. 2026-09-04.
    "renewal": [
        # The employer's own name comes first, 2026-09-09: the agency tested a
        # work permit renewal and asked "the chatbot is asking directly name of
        # helper, not saying before, may I know your name". It never had this
        # field - the flow opened straight on the helper - so rule 1c had
        # nothing to greet them with and the lead carried a phone number and a
        # helper's name. Same shape and same reasoning as passport_renewal on
        # 2026-09-08.
        Field(
            "full_name",
            "name",
            "May I know your name?",
            max_asks=2,
            group="who they are",
        ),
        Field("helper_name", "helper's name", "May I know your helper's name?", max_asks=2),
        _HELPER_FROM_US,
        Field(
            "permit_expiry",
            "work permit expiry",
            "When does her work permit expire?",
            max_asks=2,
        ),
    ],
    "home_leave": [
        # The employer's own name, first. Not asked for on 2026-09-09 when the
        # agency raised it against `renewal`, but the identical gap: this
        # flow also opened straight on the helper, and the name on a home
        # leave goes onto embassy paperwork exactly as it does on a passport
        # renewal. CLAUDE.md's own invariant - every employer flow asks the
        # client's name - was false here.
        Field(
            "full_name",
            "name",
            "May I know your name?",
            max_asks=2,
            group="who they are",
        ),
        Field("helper_name", "helper's name", "May I know your helper's name?", max_asks=2),
        # Added 2026-09-08 with the agency's home-leave flow, and it is the
        # field the whole service turns on. Everything differs by nationality:
        # a Filipino helper needs her ORIGINAL passport, a ticket itinerary and
        # six embassy forms signed in wet ink, takes about 4 weeks and costs
        # $420; an Indonesian helper needs copies and one form we provide,
        # takes about 2 weeks and costs $250. Without this the ticket does not
        # say which embassy, the retrieval filter is dropped (see
        # rag_retriever._nationality) so both routes compete, and the bot can
        # quote the wrong price against the wrong deadline. The agency's own
        # step 1 is "confirm nationality and intended travel dates".
        #
        # Portable, and the same key passport_renewal uses, so a client who has
        # already told us in another enquiry is not asked twice.
        Field(
            "nationality",
            "nationality",
            "Which country is she from?",
            max_asks=2,
        ),
        Field(
            "leave_dates",
            "travel dates",
            "When is she planning to travel, and when would she be back?",
            max_asks=2,
        ),
        # Agency, 2026-10-08: "in home leave bot not asking for the reason for
        # the leave". It decides how the case is handled - a family emergency
        # is urgent, and the knowledge base has its own row on arranging home
        # leave urgently - and it is on the embassy paperwork. Asked once.
        Field(
            "leave_reason",
            "reason for the leave",
            "What is the reason for her leave - her regular home leave, or "
            "something like a family matter?",
            max_asks=1,
        ),
        # Only when the HELPER is the one asking (requested_by, filled by the
        # collector, never asked). Agency's choice, 2026-10-08: serve her, and
        # take her employer's name and number so our agent can arrange it with
        # them - live (4551) the bot told her both "our agent can speak with
        # your employer directly" and "your employer needs to contact us",
        # with no number to do the first.
        Field(
            "employer_name",
            "her employer's name",
            "What is your employer's name?",
            max_asks=2,
            gate=_HELPER_ASKING_FOR_LEAVE,
        ),
        Field(
            "employer_contact",
            "her employer's phone number",
            "What is your employer's phone number, so our agent can contact them "
            "to arrange your leave?",
            max_asks=2,
            gate=_HELPER_ASKING_FOR_LEAVE,
        ),
    ],
    # No _case_id() here, deliberately. A passport renewal is opened by the
    # employer, not by anyone holding a reference number, and the client's
    # instruction (2026-09-04) is that this flow must NEVER ask for one: live,
    # the very first question a client got was "May I have your case ID?" and
    # the honest answer was "I don't have any case ID". We identify them from
    # the phone number instead — see contact.identify().
    "passport_renewal": [
        # The employer's own name comes first, 2026-09-08. Rule 1c has told
        # Claire to use the client's name since 2026-09-04 and this flow never
        # asked for it, so on a number we do not already know she had nothing to
        # use and opened cold. Portable and filled from the WhatsApp push name,
        # so a client we know is greeted, not interrogated.
        Field(
            "full_name",
            "name",
            "May I know your name?",
            max_asks=2,
            group="who they are",
        ),
        Field("helper_name", "helper's name", "May I know your helper's name?", max_asks=2),
        # Third, and the flow stops to explain itself the moment it is answered
        # - see BRIEFING_AFTER below.
        Field(
            "nationality",
            "nationality",
            "Which country is her passport from?",
            max_asks=2,
        ),
        Field(
            "passport_expiry",
            "passport expiry",
            "When does her current passport expire?",
            max_asks=2,
        ),
        # `helper_location` and `permit_expiry` were added on 2026-09-02 after a
        # tester said "you didnt asked any thing more related to the helper for
        # passport renewal", on the reasoning that where she is decides which
        # embassy handles it and that a permit expiring alongside the passport
        # changes the order of the work.
        #
        # Both removed 2026-09-09 at the client meeting, and the reasoning above
        # is what they corrected. Where she is was called **irrelevant** to a
        # passport renewal outright. And the work permit is a **separate
        # service**: "passport renewal and work permit renewal are completely
        # separate processes", so asking about one inside the other invites a
        # client to think we are handling both. A renewal that is genuinely due
        # is its own enquiry with its own flow, its own $695 and its own steps.
        #
        # Removed from the LIST, not the codebase, the same way `_case_id()` was
        # on 2026-09-04: the objection is to ASKING. A volunteered permit expiry
        # is still extracted, still in the transcript and still on the ticket.
        #
        # The urgency question ("How soon does she need the new passport?") was
        # removed on 2026-09-04 at the client's instruction: a passport that is
        # expiring IS the urgency, the answer is always "as soon as possible",
        # and the expiry date we already hold says it more precisely than the
        # client can. It bought a turn of the client's patience for nothing.
    ],
    # §10, §11 — only ever asked for what the client has not already stated.
    "fee_enquiry": [
        Field("nationality", "nationality", "Which nationality are you looking at?"),
        Field("care_type", "type of care", "What kind of care would this be for?"),
    ],
    "salary_enquiry": [
        Field("nationality", "nationality", "Which nationality are you looking at?"),
        Field("care_type", "type of care", "What kind of care would this be for?"),
    ],
    # §12 — the issue itself comes from what they already said, but an agent
    # picking up a pay complaint needs to know whose pay and for how long
    # before they can do anything about it.
    "dispute_salary": [
        Field("helper_name", "helper's name", "May I know your helper's name?"),
        Field(
            "issue_detail",
            "what happened",
            "Can you tell me a bit more about what has happened?",
            max_asks=2,
        ),
        Field(
            "issue_duration",
            "how long",
            "How long has this been going on?",
            max_asks=2,
        ),
    ],
    # A helper who has run away or not come back. Added 2026-09-29, from the
    # agency's own test: "Bot should be responding with questions like behaviour
    # of the helper before the day she went out and left, have client filed a
    # police report, etc. Instead of just saying call 999 if someone is in
    # danger and live agent will come back shortly." These are the things an
    # agent asks first, so asking them here is what shortens the wait rather
    # than adding to it. The first turn also tells the client what to do now
    # (info_collector.MISSING_HELPER_NOTE); the ticket goes out HIGH priority,
    # because the police and MOM report is due within 24 hours.
    #
    # Four questions, deliberately: past four a flow owes the client a reason
    # for the run (_COLLECTION_PURPOSE), and a worried employer should not be
    # given a preamble before the first question.
    MISSING_HELPER: [
        Field("helper_name", "helper's name", "May I know your helper's name?"),
        Field(
            "last_contact",
            "when she was last seen or heard from",
            "When did you last see her or hear from her?",
            max_asks=2,
        ),
        Field(
            "before_leaving",
            "anything unusual before she left",
            "Did anything happen, or did you notice anything different about "
            "her, in the days before she left?",
            max_asks=1,
            optional=True,
        ),
        Field(
            "police_report",
            "whether a police report has been made",
            "Have you made a police report yet?",
            max_asks=2,
        ),
    ],
    # A complaint about us. Exactly the three things the agency's own example
    # reply asks for - "your name, your case or helper details and what
    # happened" - and the opening turn asks for all three at once rather than
    # one at a time (info_collector.complaint_opening): somebody who is already
    # unhappy should not be walked through a form to be heard. The name comes
    # from our records when we hold it (NAME_FROM_RECORD_ONLY).
    COMPLAINT: [
        Field("full_name", "name", "May I know your name?", max_asks=1),
        Field(
            "complaint_subject",
            "which case or helper it is about",
            "Which case or helper is this about?",
            max_asks=1,
            optional=True,
        ),
        Field(
            "complaint_detail",
            "what happened",
            "Could you tell me what happened?",
            max_asks=2,
        ),
    ],
    # §13 — immediate escalation, nothing collected.
    "dispute_assault": [],
    # §18 — the bot cannot open the file, so there is nothing to ask.
    "media_received": [],
}

# Services that open at the top priority level rather than the default one.
HIGH_PRIORITY_SERVICES = {"dispute_assault", MISSING_HELPER, COMPLAINT}

# Mirrors cb_tkt_service_check. The chatbot recognises two kinds of enquiry the
# portal's schema predates — a candidate offering herself for placement, and a
# bare attachment — and inserting either aborts the row: a candidate offer was
# lost this way, traceback in the log, no work item, client told someone would
# follow up. The constraint is the portal's and is not ours to widen, so the
# ticket is filed under the nearest permitted type with the real one recorded in
# captured_info, where the agent opening it sees it first.
TICKET_SERVICE_TYPES = {
    "new_hiring",
    "direct_hiring",
    "replacement",
    "transfer",
    "renewal",
    "home_leave",
    "passport_renewal",
    "dispute_salary",
    "dispute_assault",
    "fee_enquiry",
    "salary_enquiry",
}

# §3 files the candidate job-seeking ticket under new_hiring. An attachment
# belongs to whatever the thread is already about, and falls back to transfer
# only when the thread has no service yet.
#
# The four informational intents below are not services at all — they are
# what a "couldn't answer this, raising a ticket" escalation carries as its
# topic now that every escalation gets a ticket (so there is something to
# block a follow-up against). A client explicitly asking for a human files
# under whatever bare intent the message itself classified as, for the same
# reason (see ticket_creator's handling of REASON_CLIENT_REQUESTED) — bare
# intents not listed here still fall through to the "transfer" default below.
# The real value survives in captured_info.topic_key/enquiry_type regardless
# of what the portal's column ends up holding.
TICKET_SERVICE_FALLBACK = {
    CANDIDATE_HIRING: "new_hiring",
    TRANSFER_EMPLOYER: "transfer",
    INSURANCE: "renewal",
    # The nearest permitted bucket: a problem with the helper they already
    # employ, filed apart from any sale (ALWAYS_SEPARATE, like the disputes).
    MISSING_HELPER: "dispute_salary",
    # The nearest of the eleven to a complaint, and the one the portal already
    # treats as "a problem to resolve" rather than a sale.
    COMPLAINT: "dispute_salary",
    CANDIDATE_REGISTRATION: "new_hiring",
    "media_received": "transfer",
    "general_question": "transfer",
    "process_question": "transfer",
    "document_question": "transfer",
    "case_enquiry": "transfer",
}

# Contacts who are offering someone *else* for placement. §15/§16: they raise no
# lead, so they never go down the candidate lead flow.
_THIRD_PARTY_CONTACTS = {"supplier", "partner"}

# Phase 3 Step 5 Batch G item F3 (Step 5 item 2), 2026-10-14. The agency's
# decision: anyone who is not the helper herself is a third party, an existing
# EMPLOYER included. Measured read-only before (section 9.41): an employer on
# file relaying "my friend's maid is looking for a new employer" was run
# through the candidate flow, and one run asked that employer "your name" as
# though they were the helper. A sender whose master record says employer
# cannot be the job seeker, so a registration from them is handed over like a
# supplier's. An unknown sender is left to the classifier (a job seeker
# usually writes from an unknown number). False = only supplier and partner.
THIRD_PARTY_EMPLOYER_RELAY = True


def _third_party_contacts() -> set[str]:
    return _THIRD_PARTY_CONTACTS | ({"employer"} if THIRD_PARTY_EMPLOYER_RELAY else set())


# Topics whose substitute never borrows the conversation's service: a request
# to speak to someone is not about whatever was being collected.
_ALWAYS_FALLBACK: set[str] = set()


def _storable_service(service_type: str, conversation: dict[str, Any]) -> tuple[str, str | None]:
    """(value to store, true type when it had to be substituted)."""
    if service_type in TICKET_SERVICE_TYPES:
        return service_type, None
    active = conversation.get("service_type")
    substitute = (
        active
        if active in TICKET_SERVICE_TYPES and service_type not in _ALWAYS_FALLBACK
        else TICKET_SERVICE_FALLBACK.get(service_type, "transfer")
    )
    logger.warning(
        "cb_tickets does not allow service_type=%r — filing under %r and recording the "
        "real type in captured_info",
        service_type,
        substitute,
    )
    return substitute, service_type


def resolve_service(service_type: str | None, contact_type: str | None) -> str | None:
    """Split the two hiring flows by who is asking (§3, and the routing rule).

    A helper who says "I am looking for work" produces intent new_hiring like
    an employer does. Running her through the employer flow asks her what kind
    of care *she* is looking for, which is why these are separate services.

    "I want job" takes the other route into the same flow: the classifier reads
    it as candidate_registration, which had no field list of its own. Collection
    therefore "finished" on her very first message with nothing captured, the
    thread was ticketed and handed to an agent before she had been asked a single
    question, and no leads_candidate row was written because the lead rules key
    off candidate_new_hiring. Both spellings now resolve to the one §3 flow.
    """
    contact = (contact_type or "").strip()
    if service_type == "new_hiring" and contact == "candidate":
        return CANDIDATE_HIRING
    # "Transfer" means two opposite things depending on who is asking. A helper
    # already in Singapore looking for a new employer drives the transfer flow —
    # her own permit expiry, her own employer's consent, her own availability.
    # An EMPLOYER who says "transfer" wants to *hire* a transfer helper, and
    # asking him those same questions (the helper's name, her permit expiry, her
    # current employer's consent, which number to reach him on) is exactly what
    # four separate testers flagged as nonsensical. For an employer it is simply
    # a hiring enquiry: route into new_hiring, where info_collector pre-seeds
    # hire_source="transfer" so he is never asked "transfer or new hire?" again.
    # Only a candidate keeps the helper-side transfer flow. The employer gets
    # TRANSFER_EMPLOYER — its own service, NOT new_hiring, so a transfer raised
    # after a hiring ticket is a new topic rather than a follow-up on the parked
    # one (see the constant).
    if service_type == "transfer" and contact != "candidate":
        return TRANSFER_EMPLOYER
    # A supplier or partner (and, with THIRD_PARTY_EMPLOYER_RELAY, an employer)
    # offering another helper keeps the bare registration service: they raise
    # no lead, so there is nothing to collect from them.
    if service_type == CANDIDATE_REGISTRATION and contact not in _third_party_contacts():
        return CANDIDATE_HIRING
    return service_type


def topic_key_for(service_type: str | None, contact_type: str | None, intent: str | None) -> str | None:
    """Which blocked-topic bucket a turn's classification falls into.

    Mirrors exactly what create() stores as captured_info['topic_key'] for a
    ticket raised from the same classification (resolve_service applied first,
    same as the collector does), so a later turn can look itself up in the
    open-tickets map from open_topics_for_conversation() and get acknowledged
    instead of re-answered or re-escalated.
    """
    resolved = resolve_service(service_type, contact_type)
    return resolved or intent


def fields_for(service_type: str | None) -> list[Field]:
    """Every field the flow defines, gated or not.

    The unfiltered list, because that is what the callers who need it want:
    ordering a briefing, labelling a captured value, and deciding whether a
    service collects anything at all. Use applicable_fields() to decide what to
    put to a client.
    """
    return SERVICE_FIELDS.get(service_type or "", [])


def applicable_fields(
    service_type: str | None,
    collected: dict[str, Any] | None,
    *,
    include_undecided: bool = False,
) -> list[Field]:
    """The fields that apply to this client, in asking order.

    Ungated fields always apply. A gated one applies once the answer it keys
    off has opened it.

    ``include_undecided`` keeps the fields whose gate cannot be decided yet.
    That is what the extractor wants and the asker does not: a client who says
    "I need someone for my mum, she's 82 and had a stroke" answers
    elderly_detail in the same breath as requirement, and dropping the field
    from the extraction list on that turn means asking for it again afterwards.
    """
    applicable: list[Field] = []
    for field in fields_for(service_type):
        if field.gate is None:
            applicable.append(field)
            continue
        state = field.gate.state(collected)
        if state == "open" or (include_undecided and state == "undecided"):
            applicable.append(field)
    return applicable



def _hiring_field(key: str, **overrides: Any) -> Field:
    """One of new_hiring's own fields, reused rather than copied.

    Duplicated constants that then diverge is a live problem in this codebase
    (§9.8), and a reworded question is exactly the kind of thing that would
    drift: the agency has already had `languages` and `household` rewritten
    once each. Taking the Field itself means a rewording lands in both flows.
    """
    source = next(f for f in SERVICE_FIELDS["new_hiring"] if f.key == key)
    return replace(source, **overrides)


# The take-on half of an employer transfer. Agency instruction, 2026-09-08:
# "if user is new then ask every question that is related and needed for the
# hiring ... not end conversation in 4 questions only ... after raising the
# ticket user should be satisfied that yaa i have provided enough details".
#
# It is the same job as a new hire - work out which helper suits this household
# - and the office filters on the same form, candidates.biodata. The only
# things left out are the ones a transfer has already settled:
#
#   * `hire_source` (first-timer / ex-Singapore / ex-abroad / transfer). They
#     have chosen a transfer helper; that IS the answer.
#   * `start_timeline`. The agency's 2026-09-07 instruction was that asking a
#     transfer client when they want it is not required - they are urgent by
#     definition and the answer is always "ASAP".
#   * `first_time_hire`, which is never asked of anyone and is filled from the
#     placements count.
#
# A NEW client answers most of this. An EXISTING one answers far less: ten of
# these keys are in _PORTABLE_ACROSS_SERVICES, so anything they told us in an
# earlier enquiry carries over and is not asked twice, and returning_note has
# the collector welcome them back by name before its first question.
#
# The dependent fields keep their OWN gate rather than _TAKING_ON_TRANSFER, and
# that is deliberate: children_detail keys off `requirement`, pet_detail off
# `pets`, email off `update_channel` - all of which are themselves take-on
# fields. For a client releasing their helper those parents are never filled,
# so the gates stay "undecided" and the questions are never asked. One gate per
# field is all the dataclass allows, and this is why it is enough.
SERVICE_FIELDS[TRANSFER_EMPLOYER] += [
    # --- what they need ---
    _hiring_field("requirement", gate=_TAKING_ON_TRANSFER),
    _hiring_field("children_detail"),
    _hiring_field("elderly_detail"),
    # --- their household ---
    _hiring_field("household", gate=_TAKING_ON_TRANSFER),
    _hiring_field("home_type", gate=_TAKING_ON_TRANSFER),
    _hiring_field("home_size", gate=_TAKING_ON_TRANSFER),
    _hiring_field("helper_room", gate=_TAKING_ON_TRANSFER),
    _hiring_field("pets", gate=_TAKING_ON_TRANSFER),
    _hiring_field("pet_detail"),
    _hiring_field("languages", gate=_TAKING_ON_TRANSFER),
    # --- their preferences ---
    _hiring_field("preferred_nationality", gate=_TAKING_ON_TRANSFER),
    _hiring_field("helper_religion", gate=_TAKING_ON_TRANSFER),
    _hiring_field("helper_profile", gate=_TAKING_ON_TRANSFER),
    _hiring_field("cooking", gate=_TAKING_ON_TRANSFER),
    _hiring_field("special_duties", gate=_TAKING_ON_TRANSFER),
    _hiring_field("budget", gate=_TAKING_ON_TRANSFER),
    _hiring_field("rest_day", gate=_TAKING_ON_TRANSFER),
    # --- anything else ---
    _hiring_field("additional_notes", gate=_TAKING_ON_TRANSFER),
    # --- how they found us / staying in touch ---
    _hiring_field("referral_source", gate=_TAKING_ON_TRANSFER),
    _hiring_field("referrer_name"),
    _hiring_field("update_channel", gate=_TAKING_ON_TRANSFER),
    _hiring_field("email"),
]


def _matched_options(key: str) -> tuple[str, ...]:
    """The option list the EMPLOYER's half of this pairing offers, verbatim.

    A consultant shortlisting reads both sides of the same pairing: the
    employer's ticket says what the household needs, the helper's says what she
    can take on. If one side said "eldercare" and the other "caring for the
    elderly", or one offered "$600-700" and the other "600 to 700 dollars", the
    match has to be made by eye - which is exactly what the note on `work_scope`
    has said since that field was written.

    Taken from the Field rather than retyped, for the reason `_hiring_field`
    exists: a duplicated constant that then diverges is a live problem here
    (§9.8), and the agency has already had `languages` and `household`
    reworded once each.

    The words are the employer's, but they are READ to the helper, so "her" is
    "your" (HELPER_OPTIONS_SECOND_PERSON, 2026-10-29: question 9 of her list read
    "working on her rest day for extra pay"). Only pronouns change, so the
    pairing still matches word for word otherwise.
    """
    options = next(f for f in SERVICE_FIELDS["new_hiring"] if f.key == key).options
    return in_second_person(options) if HELPER_OPTIONS_SECOND_PERSON else options


# 2026-10-29. False = the employer's options read to her unchanged.
HELPER_OPTIONS_SECOND_PERSON = True
_THIRD_PERSON = {"she": "you", "her": "your", "hers": "yours", "herself": "yourself"}
_THIRD_PERSON_WORD = re.compile(r"\b(she|her|hers|herself)\b", re.IGNORECASE)


def in_second_person(options: tuple[str, ...]) -> tuple[str, ...]:
    """The options with the helper's she/her written as you/your."""
    def swap(m: re.Match[str]) -> str:
        word = _THIRD_PERSON[m.group(1).lower()]
        return word.capitalize() if m.group(1)[0].isupper() else word
    return tuple(_THIRD_PERSON_WORD.sub(swap, option) for option in options)


# The candidate half of the matching form. Agency, 2026-09-10, after testing
# the flow as a job seeker: "it didnt ask for the age and any other question
# that are needed it end the conversation by taking few details".
#
# The asymmetry was measurable and it was the whole defect. The EMPLOYER is
# asked 25 questions about the helper they want - her age and experience, the
# languages spoken at home, whether she would have her own room, whether she
# can handle pork or beef, which extra duties are needed, how rest days would
# work, what they would pay. The HELPER registering was asked 9, six of which
# are identity and logistics. So a consultant with a hiring ticket reading
# "no pork, sharing with a child, weekly day off, around $600, window cleaning
# needed" had, on her side of the desk, her country, her work scope and her
# years - and had to ring her back to ask the rest. That is the 2026-09-04
# exercise ("the employer flow now asks what the candidate form profiles") run
# in the one direction it was never run in.
#
# THE RULE, and it is asserted rather than left to judgement: every question
# the employer is asked ABOUT a helper has a counterpart here, or the match is
# made by eye. What is deliberately NOT here is everything that belongs to the
# employer's own household - household size, home type, home size, how they
# found us, when they want someone to start. She is not being qualified as a
# client.
#
# Also deliberately absent, and each for its own reason:
#   * Her health and any illness. `biodata.health` holds it, and the MOM
#     medical examination is what establishes it. A self-report over WhatsApp
#     is neither reliable nor ours to collect.
#   * Her passport number. Rule 4a - the same reason `passportNo` is never read
#     out of biodata even though it sits right beside the expiry we do read.
#   * Marital status and children. On the form, but the employer flow asks no
#     question it would be matched against, so it fails the rule above. The
#     office takes it on the registration form.
#
# The keys are all NEW rather than the employer's own, and that is not
# cosmetic: `languages` and `budget` are in _PORTABLE_ACROSS_SERVICES, so
# reusing them would carry an employer's "Mandarin spoken at home" into a
# helper's file as a language SHE speaks. Same trap the direct-hire flow
# avoided with its `helper_` prefix, from the other side.
SERVICE_FIELDS[CANDIDATE_HIRING] += [
    # --- what she can do ---
    Field(
        "languages_spoken",
        "the languages she speaks",
        "Which languages do you speak, and how well? You can name more than "
        "one - English, Mandarin, Malay, Hokkien, Teochew, Cantonese, Tamil, "
        "or anything else.",
        max_asks=1,
        optional=True,
        group="what else she can do",
        options=_matched_options("languages"),
    ),
    # Cooking is a DUTY she may be willing to take on, not a thing to assume she
    # does. Live, 2026-09-10: a helper who had just said she does childcare and
    # eldercare was asked "What kind of cooking can you do ... and are you able
    # to handle pork or beef?" and pushed back - "but i am not going to do
    # cooking work then why asked me cooking related question i am applying for
    # childcare and eldercare jobs". She is right: the question presumes an
    # answer she never gave. The agency's instruction was to fold it into the
    # duties question, and their wording is used.
    Field(
        "duties_willing",
        "the extra duties she is willing to take on",
        "Which of these are you willing to do: window cleaning, car washing, "
        "gardening, grocery shopping, hand-washing laundry, or none?"
        if WHICH_DUTIES_WORDING and not ASK_COOKING else
        ("Would you be willing to do other duties such as cooking, high-rise "
         if ASK_COOKING else
         "Would you be willing to do other duties such as high-rise ")
        + "window cleaning, car washing, gardening, grocery shopping, or "
        "hand-washing laundry?",
        max_asks=1,
        optional=True,
        group="what else she can do",
        options=(("cooking",) if ASK_COOKING else ()) + _matched_options("special_duties"),
    ),
    # ...and only THEN, and only if cooking is actually in play, the detail an
    # employer's `cooking` question has to be matched against - which cuisines,
    # and whether she handles pork or beef. Exactly the pets -> pet_detail
    # idiom: the general question first, the detail only for the people it
    # applies to. A helper who never mentions cooking is never asked it, which
    # is the whole complaint.
    #
    # Gated on `work_scope` and NOT on `duties_willing`, which was tried first
    # and measured: `Gate` matches on substrings, so "no i dont want to cook,
    # only the window cleaning" contains "cook" and opened it. Catching that
    # needs a list of every way a person writes a negation, which is the trap
    # the note on Gate.excludes describes for pets - and getting it wrong here
    # means asking the cooking question of somebody who has just refused it in
    # writing, i.e. the exact complaint, twice.
    #
    # `work_scope` has a controlled vocabulary - childcare, eldercare, general
    # housework and cooking, all of the above - so the test is decidable rather
    # than a guess at phrasing. It is also precisely what the agency described:
    # "when the employee says she can work in elderly care and childcare, the
    # bot should not separately ask about cooking".
    #
    # KNOWN AND ACCEPTED: a helper whose scope is childcare only, who then says
    # in the duties answer that she would also cook, is not asked which cuisines
    # or about pork and beef. A consultant can ask her. That is the right way
    # round - the cost of missing it is one follow-up call, the cost of getting
    # the negation wrong is the complaint again.
    Field(
        "cooking_ability",
        "the cooking she can do",
        "What kind of cooking are you able to do?",
        max_asks=1,
        optional=True,
        group="what else she can do",
        options=_matched_options("cooking"),
        gate=Gate(
            "work_scope",
            matches=("cook", "housework", "all of the above", "all of these",
                     "everything", "anything"),
        ),
    ),
    Field(
        "pet_comfort",
        "whether she is comfortable around pets",
        "Are you comfortable working in a home with pets?",
        max_asks=1,
        optional=True,
        group="what else she can do",
        options=_matched_options("pets"),
    ),
    # --- what she is looking for ---
    Field(
        "room_sharing",
        "whether she would share a room",
        "Would you need your own room, or would you be willing to share?",
        max_asks=1,
        optional=True,
        group="what she is looking for",
        options=_matched_options("helper_room"),
    ),
    Field(
        "rest_day_preference",
        "how she would like rest days handled",
        "How would you like your rest days to work?",
        max_asks=1,
        optional=True,
        group="what she is looking for",
        options=_matched_options("rest_day"),
    ),
    # "in SGD", spelled out. The agency, 2026-09-11: "The bot should
    # consistently use SGD, not USD/dollars." The bands below are unchanged and
    # still shared with the employer's `budget` (_matched_options), because they
    # are the same money - it is the CURRENCY that was ambiguous, and only on
    # this side of the desk: an employer asked about "$600-700" is in Singapore
    # and cannot read it as anything else, while a helper answering this from
    # Manila or Jakarta reasonably can.
    Field(
        "expected_salary",
        "the salary she is looking for",
        "What monthly salary are you hoping for?" if SALARY_AS_A_FIGURE else
        "Do you have a monthly salary in mind, in SGD?",
        max_asks=1,
        optional=True,
        group="what she is looking for",
        options=_matched_options("budget"),
    ),
    # --- and that is the end of it ---
    #
    # THREE fields were removed here on 2026-09-11, and the flow now closes on
    # the salary question and goes straight into the briefing. The agency, after
    # testing it: "Remove the unnecessary final question ... once all required
    # information has been collected, the bot should directly provide the
    # registration-complete and next-steps message ... The bot should not ask
    # the candidate for additional information at this point."
    #
    #   * `candidate_notes` - "Anything else you would like me to note down
    #     before I pass this on?". Named by the agency for removal.
    #   * `update_channel` and `email` - she is messaging us ON WhatsApp, so
    #     asking which channel she would prefer is asking a question we can
    #     already see the answer to, and the closing line says "keep you updated
    #     on WhatsApp" either way. The agency's wording is "Do not ask the
    #     communication preference again if WhatsApp has already been selected";
    #     for a helper it always has been. Both stay on every EMPLOYER flow,
    #     where a client may genuinely want profiles emailed.
    #
    # ACCEPTED COST, recorded rather than buried: `candidate_notes` is what
    # produced "I do smoke and i can't leave that" in the agency's own test on
    # 2026-09-10 - a real matching fact that a consultant would otherwise have
    # to discover at the interview. It is their call and they have made it; a
    # helper who volunteers something unprompted is still extracted into
    # `bot_note` and still reaches the ticket.
]


# The nationalities a service actually has a PRICE for. Where a helper's
# nationality is not listed, no fee has ever been given to us and none may be
# quoted for her.
#
# Live, 2026-09-08: the closing briefing for a MYANMAR helper opened "The cost
# is $450". That figure is real and it is in the retrieved records - the row
# reads "$450 for a Filipino helper and $450 for an Indonesian helper ... if
# your helper is of another nationality, tell us and our agent will confirm
# the cost for her embassy" - so ungrounded_figures passed it happily. Grounded
# is not the same as true: it is the other two nationalities' price, quoted to
# a client whose price we do not know.
#
# home_leave is here for the same reason: $400 (PH, $420 since 2026-12-29) and $250 (ID) were given,
# Myanmar was not.
# 2026-09-24: the mapping now lives in cb_kb_rules (price_nationality), read
# through kb_rules.fee_by_nationality(). Code default: passport_renewal and
# home_leave -> PH, ID; new_hiring, transfer, transfer_employer -> PH, ID, MM.
# The note that sat beside the new_hiring entry, kept (section 0.3):
# 2026-09-22. Unlike the two above, we hold a price for all THREE
# nationalities here - so this entry is not about a missing price, it is
# about which of the three is hers. The agency fee for a new hire is
# $1,428 / $1,188 / $1,168 and for a transfer $1,688 / $1,588 / $1,288, and
# all three sit in the same retrieved set on a turn where the nationality
# is not yet established. A briefing that picks one is right a third of the
# time. Their rule 12: identify the service AND the nationality before
# giving a fee.
#
# It bites hardest on "no preference", which is a real and common answer to
# the hiring flow's own nationality question and is exactly the case where
# there is no single agency fee to give.


def fee_varies_by_nationality(service_type: str | None) -> bool:
    """Whether this service has a different price for different nationalities.

    The companion to fee_is_known_for, and the distinction matters: that one
    answers "may we quote", this one answers "is the nationality the thing
    standing in the way". A passport renewal for a MYANMAR helper is a service
    we price per nationality and hold no figure for; a new hire with no
    nationality settled is one we hold all three figures for and cannot pick
    between. Both must refuse to quote, and they refuse differently - the first
    says our agent will confirm, the second asks which nationality.
    """
    return (service_type or "") in kb_rules.fee_by_nationality()


def fee_is_known_for(service_type: str | None, nationality_code: str | None) -> bool:
    """Whether we hold a price for THIS service and THIS nationality.

    True when the service is not nationality-priced at all, so the ordinary
    rules apply and nothing extra is said.
    """
    known = kb_rules.fee_by_nationality().get(service_type or "")
    if known is None:
        return True
    return bool(nationality_code) and nationality_code in known


# Flows where the client's own name is taken from OUR RECORDS or asked for, and
# never assumed from the WhatsApp profile.
#
# Agency, 2026-09-08, on seeing "Hi Vaidik, I'm Claire ... May I know your
# helper's name?" go out to a number we had never spoken to: "We are picking the
# name from WhatsApp automatically ... This is what we don't want from now on in
# passport renewal flow." The push name is whatever the client set on their own
# profile - it is a reasonable label for a lead and it is not the employer's
# name on a document, which is what this flow is collecting.
#
# The rule they gave: ask when our records do not have it, greet when they do.
# Scoped rather than global on purpose - the opposite behaviour was itself a
# fix (2026-09-01, "stop asking for a name it just used in its greeting"), and
# they asked for this flow.
# `replacement` joined on 2026-09-10, when the agency tested it and asked for
# the same thing in the same words: "ask name of user before asking helper
# name and then greet by name and then with followup question of helper name
# like other flows". Read from the live row rather than assumed -
# conversation 3766, matched_employer_id NULL, so there was no record name at
# all, and "Hi Vaidik Dubey, I'm Claire ... may I know your current helper's
# name?" was the WhatsApp push name used as the client's own, exactly as on
# passport renewal. A replacement puts the client's name on the Replacement
# form, the Replacement Services and Fees form and the Employer Particulars
# form, which is the same reason the other three are here.
NAME_FROM_RECORD_ONLY = frozenset(
    {
        # new_hiring joined on 2026-09-16, and it is a REVERSAL of the note
        # that used to sit here. That note argued the flow should keep the
        # push name because it has no existing helper to ask about, so it
        # never produces "Hi <push name> ... may I know your HELPER's name?"
        # - the shape that drew the complaint four times. True, and beside
        # the point the agency was making. Testing new hiring on
        # 2026-09-16 they asked: "why chatbot is not asking the user name
        # like before it is again picking name automatically". The flow
        # opened "Hi Vaidik, I'm Claire ... how many people live in your
        # household?" - greeting a client by a label they set on their own
        # WhatsApp profile and never establishing the name that goes on the
        # Service Agreement, the Employer Particulars form and the Work
        # Permit application. Every other employer flow had been fixed one
        # at a time (2026-09-08, -09, -10) and this was the last one out.
        # It is now the whole set: every flow that collects the client's
        # name asks for it or reads it from our records, and none assumes
        # the profile. Asserted as that rule rather than as this list.
        "new_hiring",
        "passport_renewal",
        "renewal",
        "home_leave",
        "replacement",
        # The last three joined on 2026-09-10, when the agency was shown the
        # list and said to close it everywhere: "fill that gap in all of these
        # three services as well". Every one of them asks for a HELPER's name,
        # which is the shape that produced the complaint three times running -
        # "may I know your current helper's name?" reads as though we already
        # know the client, when all we know is what they called themselves on
        # WhatsApp. direct_hiring and transfer_employer both put the client's
        # name on MOM paperwork as well.
        "direct_hiring",
        "insurance",
        "transfer_employer",
        # A complaint is logged against a person and a reference is given to
        # them, so the name on it is theirs, never a WhatsApp label (2026-10-07).
        COMPLAINT,
        # The CANDIDATE flow, added 2026-09-10 when the agency tested it as a
        # job seeker: "bot didnt ask the name at first like all services then
        # it should greet after taking name". Live, it opened "Hi Vaidik Dubey,
        # I'm Claire ... Which country are you from?" - the WhatsApp push name
        # used as her own, and no name question at all.
        #
        # It behaves differently from the seven above and that is the point.
        # get_record_name() reads `employers`, and a helper has no employer
        # record, so record_name is ALWAYS empty here and the question is
        # always asked - which is the right outcome, because this name goes on
        # a Work Permit application. A helper who gave us her name on an
        # earlier enquiry is still greeted rather than asked: that comes off
        # leads_candidate.full_name in _known_fields, which runs before the
        # push name is ever considered.
        CANDIDATE_HIRING,
    }
)

# Still NOT in the set, and deliberately: `new_hiring`. It is the one employer
# intake with no existing helper to ask about, so it never produces the
# "you asked about her and not about me" shape that drove all four complaints,
# and filling the name from the push name there is itself the 2026-09-01 fix
# ("stop asking for a name it just used in its greeting"). It is now the only
# employer flow that reads the client's name off WhatsApp, so if a fifth
# complaint arrives, this is where it will be.


# A service that explains itself once, mid-collection, as soon as the one field
# the explanation depends on has been answered. The value is that field's key.
#
# Agency instruction, 2026-09-08: "we have to tell them the whole process, the
# documents required, the cost/fees, and how long it takes ... we are updating
# this process because a new user doesn't know how the process is going on."
# Their reasoning is the design: a passport renewal answers differently for
# every nationality - different documents, a different embassy visit, and for
# home leave a different price and lead time - so there is nothing honest to
# say before we know it, and once we do there is no reason to make the client
# drag it out of us a question at a time.
#
# It is deliberately NOT the opening turn. Briefing before the nationality is
# known produces "it depends on her nationality", which is the exact defect
# fixed on 2026-09-04: a sentence that tells the client nothing and is then
# followed by the question it depends on.
BRIEFING_AFTER: dict[str, str] = {
    "passport_renewal": "nationality",
    # Home leave, 2026-09-17. It had no entry, so it closed on the bare handover
    # line — and the agency's own screenshot shows the client having to ask
    # "how long will the documents take to process before i can buy the air
    # ticket?" to learn something the flow should have volunteered. The answer
    # they got was right; the question should never have been theirs to ask.
    #
    # Keyed on `nationality` for the reason passport renewal is: the documents,
    # the lead time AND the price all differ by it (PH original passport plus
    # her ticket itinerary, approximately 4 weeks; ID copies and one form we
    # provide, approximately 2 weeks), so before the nationality the only
    # honest briefing is "it depends" — the 2026-09-04 defect. It is question 3
    # of 4 here, so it is always answered, and answered a turn before the
    # collection completes, which is what the RETRIEVER needs (see the note on
    # CANDIDATE_HIRING below).
    #
    # FEE_BY_NATIONALITY already covers home_leave for PH and ID, so a Myanmar
    # helper's briefing defers the cost instead of quoting somebody else's.
    "home_leave": "nationality",
    # The helper's own registration, 2026-09-10. Agency, testing as a job
    # seeker: "the bot did not explain the next steps/process to the
    # candidate." It did not, and she had to ask - twice, and the first one got
    # a holding line. An employer who finishes a passport renewal is told what
    # happens next; a helper who has just answered seventeen questions about
    # herself was thanked and handed over.
    #
    # Keyed on `availability` rather than on the last field asked, because the
    # RETRIEVER has to know one turn AHEAD: it runs before the collector, so at
    # the final turn the state it reads does not yet contain the final answer.
    # `availability` is the last of the eight non-optional fields, so it is
    # always answered and always answered early enough.
    #
    # The cost is that _briefing_turn then reads True for the optional half of
    # the flow as well, so those turns retrieve the briefing set rather than the
    # client's own words. Measured against the alternatives and accepted: those
    # are turns where she is plainly ANSWERING (a question from her stands the
    # briefing down already), her answers there are things like "32" and "next
    # month" which match nothing anyway, and the retrieved rows are only used as
    # grounding. Keying it on a late OPTIONAL field instead would be tighter and
    # would silently lose the briefing whenever she declined that one question -
    # a briefing with no records is the 2026-09-09 defect, and that is the worse
    # failure of the two.
    CANDIDATE_HIRING: "availability",
    # Work permit renewal, 2026-09-18. Agency, after testing the fixed flow:
    # "after taking all the required details as per the flow the bot should
    # tell the process and documents needed and timeline and fees in proper
    # format without waiting for the user to ask". In their transcript it
    # closed on the bare handover line and the client asked "what is the
    # further process" and then "and what are the documents required" - both
    # answered correctly, and both questions that should never have been
    # theirs to ask. The third service to get a closing briefing, and the
    # machinery needed no change.
    #
    # Keyed on `helper_name`, NOT on the last field, for the reason spelled
    # out above: the RETRIEVER runs before the collector, so at the final turn
    # the state it reads does not yet hold the final answer. The questions
    # actually asked here are full_name -> helper_name -> permit_expiry
    # (`helper_from_us` is filled from the records and never asked, 2026-09-17),
    # so `helper_name` is answered exactly one turn before the collection
    # completes. It also survives a returning client whose name and helper are
    # both read off their file: those are filled on the opening turn, so the
    # briefing is still due on the turn the permit expiry lands.
    #
    # Nothing here varies by nationality - a work permit renewal is $695 and
    # about a week whoever she is - so unlike passport_renewal and home_leave
    # this is not keyed on one, and FEE_BY_NATIONALITY has no entry for it.
    #
    # Adding it here also REMOVES the opening overview, via the
    # BRIEFING_AFTER test in briefs_on_this_turn: a service that briefs at the
    # end does not also brief at the start. That is the intended trade, and it
    # is the same one passport_renewal made on 2026-09-09.
    "renewal": "helper_name",
    # Replacement, 2026-09-18. Agency, after testing it as an employer: "after
    # getting all the required details the bot should reply the process,
    # required documents, timeline and the cost, and at last of this message
    # this message should be attached [the handover line]." Their transcript is
    # the argument: the flow closed on the bare handover line, and the client
    # then asked "what is the further process", "and what are the documents
    # required" and "ok and what is the timeline and cost for that" - three
    # messages, all three answered correctly and in full, and not one of them
    # a question he should have had to think of.
    #
    # This closes the FIRST half of the section 9 entry that asked whether
    # `replacement` and `transfer_employer` should explain themselves too. They
    # have now said so for replacement; transfer_employer is still open and is
    # recorded there as a decision rather than an omission.
    #
    # Keyed on `timeline` - the second-to-last field - for the reason spelled
    # out twice above: the retriever runs before the collector, so the final
    # turn (the one answering `replacement_preferences`) reads a state that
    # holds everything up to and including `timeline`.
    #
    # Measured before it was added, because a briefing with no records is the
    # 2026-09-09 defect: BRIEFING_QUERY under `replacement` at
    # BRIEFING_MATCH_COUNT returns all four sections inside the top ten and
    # every row above the floor - what the employer does (0.633), what a
    # replacement is (0.576), what happens after choosing (0.575), the cost
    # (0.557), the documents (0.555), the process (0.529) and the timeline
    # (0.515). No query change and no new row.
    #
    # `replacement` is in COST_WITHHELD_SERVICES, so the cost section defers to
    # a consultant rather than quoting a package price, exactly as a Myanmar
    # home leave does. That is the correct output here, not a gap: live, the
    # answer it already gives is "if you are within the guarantee period there
    # is no additional agency service fee, while government and third-party
    # costs are separate".
    "replacement": "timeline",
    # An employer transfer, 2026-09-18. Agency, testing the take-on half:
    # "after getting all the required details bot didnt message the process,
    # documents, timeline, cost/fees". It did not - it closed on the bare
    # handover line, and the client then had to ask "ok what is the further
    # process and documents required", "and documnets required" and "what are
    # the documents requires": three messages chasing one thing, and the
    # documents half was never answered at all.
    #
    # This closes the SECOND half of the section 9 entry that asked whether
    # `replacement` and `transfer_employer` should explain themselves. Both
    # have now been answered by the agency, in both cases by testing the flow
    # and objecting to the silence. No employer intake briefs at neither end
    # any more.
    #
    # Keyed on `rest_day`, which is neither the last field nor the obvious
    # one, and both halves of that are deliberate:
    #
    #   * NOT the last field, for the reason spelled out three times above -
    #     the retriever runs before the collector, so the briefing has to be
    #     due one turn before the collection completes or it is built with no
    #     records, which is the 2026-09-09 defect.
    #   * NOT `referral_source`, which is the true second-to-last question,
    #     because it is filled from the RECORDS for a returning client
    #     (2026-09-08, "a client we have placed a helper for did not find us
    #     on Google"). Keyed there, the briefing would be due from turn one
    #     for exactly those clients and the retriever would spend the whole
    #     twenty-question intake searching for the briefing instead of for
    #     what they just said. `rest_day` is in neither
    #     `_PORTABLE_ACROSS_SERVICES` nor `_known_fields`, so it can only be
    #     filled by the client answering it.
    #
    # It leaves three optional questions after it, so the cost recorded for
    # CANDIDATE_HIRING applies here too and for the same reason it is
    # accepted: those turns are "no", "from social media" and an email
    # address, which match nothing in the knowledge base either way.
    #
    # The accepted gap, recorded rather than hidden: an employer RELEASING
    # their helper never reaches `rest_day` - it is gated on
    # _TAKING_ON_TRANSFER - so that half still closes on the handover line.
    # Their flow is four questions and both of its own fields are optional,
    # so there is no key that is reliably filled a turn before the end; the
    # honest fix is a second key here, not a guess at one, and nobody has
    # tested that half.
    #
    # `transfer_employer` is in COST_WITHHELD_SERVICES, so the cost section
    # defers to a consultant instead of quoting a package price, exactly as
    # `replacement` does. The deferral row written on 2026-09-08 is what it
    # says instead.
    TRANSFER_EMPLOYER: "rest_day",
    # Direct hire, 2026-09-18. Agency, testing it as an employer: "this is the
    # process related and documents related things we should tell this at last
    # with the process, requirements, timeline, cost/fees when all the
    # requirements are gathered bot have to message these things in single
    # message without waiting for the user to ask for."
    #
    # Their transcript is the argument twice over. It closed on the bare
    # handover line, and the client then asked "what is the further process",
    # "And what are the documents required ?" and "And how much time this
    # process takes" - three messages, all three answered correctly and in
    # full, and not one of them a question he should have had to think of.
    # That is the same sequence `replacement` and `transfer_employer` produced
    # hours earlier, from the same cause.
    #
    # And it REMOVES the opening overview, via the BRIEFING_AFTER test in
    # briefs_on_this_turn - which is the other half of what they asked for.
    # Live, the overview arrived welded onto the second question: "Thanks,
    # john. Direct hire involves processing the MOM application, documents,
    # insurance and bond, and getting the helper here and settled; may I know
    # the full name of the helper you would like to hire?" Their objection is
    # that this is process and document material and belongs at the END with
    # the timeline and the cost beside it, not in front of a client who has
    # just given his name. The same trade passport_renewal made on 2026-09-09
    # and `renewal` made this morning: a service that briefs at the end does
    # not also brief at the start.
    #
    # Keyed on `helper_availability` - the LAST REQUIRED field - for the
    # reason spelled out four times above: the retriever runs before the
    # collector, so the briefing has to be due one turn before the collection
    # completes or it is built with no records, which is the 2026-09-09
    # defect. The three questions after it (`helper_contact`, `update_channel`
    # and `email`) are all optional, so keying it on one of THOSE would lose
    # the briefing entirely whenever a client declined that question - and
    # declining `helper_contact` is not hypothetical, it is what their own
    # 2026-09-17 transcript did ("I'm not comfortable to provide this
    # information now"). `helper_availability` is in neither
    # `_PORTABLE_ACROSS_SERVICES` nor `_known_fields`, so it can only be
    # filled by the client answering it.
    #
    # Measured before it was added: BRIEFING_QUERY under `direct_hiring` at
    # BRIEFING_MATCH_COUNT returns all four sections inside the top ten and
    # every row above the floor - the process (0.653), what happens at the end
    # (0.623), the documents from the client (0.572), the step-by-step (0.572),
    # the documents we prepare (0.563), what happens after they choose (0.548),
    # the cost (0.541) and both timelines (0.535 overall, 0.504 for a helper
    # overseas). No query change and no new row.
    #
    # `direct_hiring` is in COST_WITHHELD_SERVICES, so the cost section defers
    # to a consultant rather than quoting a package total - and it has to,
    # because `quotes_hiring_package_cost` would otherwise swap the whole
    # briefing for the deferral line and the client would lose the process and
    # the documents with it.
    "direct_hiring": "helper_availability",
    # The last flow to get one, and the biggest. The agency tested it end to
    # end on 2026-09-19 and the collection closed on the bare handover line
    # after 22 questions - so the client asked the process, the documents, the
    # timeline and the charges, one after another, four questions nobody
    # should have had to think of. The same complaint they made about
    # `direct_hiring`, `replacement` and `transfer_employer`, arriving at the
    # one flow that never had it.
    #
    # Keyed on `start_timeline`, the LAST REQUIRED field, for the reason
    # spelled out five times in this table: the retriever runs before the
    # collector, so the key has to be filled a turn before the collection
    # completes or the briefing is built with no records. Everything after it
    # is optional, and an optional field a client declines is never filled -
    # which is exactly how `direct_hiring` would have lost its briefing.
    "new_hiring": "start_timeline",
}


def briefing_due(
    service_type: str | None,
    collected: dict[str, Any] | None,
    briefed: list[str] | None,
) -> bool:
    """Whether this turn is the one that lays the whole service out.

    Takes plain values rather than the graph state so both the retriever and
    the collector can ask the same question without importing each other, and
    so the two can never drift apart on what "due" means (§9.8).
    """
    key = BRIEFING_AFTER.get(service_type or "")
    if not key or service_type in (briefed or []):
        return False
    value = str((collected or {}).get(key) or "").strip()
    return bool(value) and value.lower() != UNANSWERED


# Phase 3 Step 6 part 1: ask two closely related fields in one message.
# False = always one field per message, whatever ask_with says.
PAIRED_QUESTIONS = True


def _gate_decided(field: Field, collected: dict[str, Any]) -> bool:
    return field.gate is None or field.gate.state(collected) != "undecided"


def paired_field(
    current: Field, missing: list[Field], collected: dict[str, Any]
) -> Field | None:
    """The field asked together with `current`, or None.

    Only the next outstanding field, only the one `current.ask_with` names,
    and only when both gates can already be decided - so a pair never asks
    a question whose answer could still close it. At most two per message:
    the partner's own ask_with is not followed.
    """
    if not PAIRED_QUESTIONS or not current.ask_with or len(missing) < 2:
        return None
    if missing[0].key != current.key:
        return None
    partner = missing[1]
    if partner.key != current.ask_with:
        return None
    if not (_gate_decided(current, collected) and _gate_decided(partner, collected)):
        return None
    return partner


# Phase 3 Step 6 part 4, 2026-10-14: the pairs the agency approved, and only
# those. Wired per service with dataclasses.replace rather than on the shared
# Field objects (helper_name, availability, the _hiring_field copies), so a
# pair in one flow never reaches another. Each pair must be adjacent in its
# flow (asserted in selfcheck_flows). Deliberately NOT wired, by decision:
# budget + rest_day, helper_profile + hire_source, and both replacement pairs.
# False = no field has a partner; PAIRED_QUESTIONS still guards the mechanism.
APPROVED_PAIRS_WIRED = True
APPROVED_PAIRS: dict[str, tuple[tuple[str, str], ...]] = {
    # cooking + special_duties only while the cooking question exists
    # (ASK_COOKING); special_duties is then asked on its own.
    "new_hiring": (("home_type", "home_size"),)
    + ((("cooking", "special_duties"),) if ASK_COOKING else ()),
    TRANSFER_EMPLOYER: (("home_type", "home_size"),)
    + ((("cooking", "special_duties"),) if ASK_COOKING else ())
    + (("helper_name", "reason"),),
    "direct_hiring": (("helper_name", "helper_nationality"),),
    # The helper's own leave only: both fields are gated on requested_by.
    "home_leave": (("employer_name", "employer_contact"),),
    CANDIDATE_HIRING: (("experience", "experience_field"), ("current_location", "availability"),
                       ("rest_day_preference", "expected_salary")),
    "transfer": (("employer_consent", "availability"),),
}

if APPROVED_PAIRS_WIRED:
    for _service, _pairs in APPROVED_PAIRS.items():
        _partner_of = dict(_pairs)
        SERVICE_FIELDS[_service] = [
            replace(f, ask_with=_partner_of[f.key]) if f.key in _partner_of else f
            for f in SERVICE_FIELDS[_service]
        ]


# The questions Thomas removed (2026-10-15), by switch. Applied last, so every
# list built above - the transfer take-on copies and the candidate half
# included - loses them in one place, and the all-at-once list, the extraction
# and the ticket all follow from SERVICE_FIELDS.
_REMOVED_QUESTION_KEYS: frozenset[str] = frozenset(
    (() if ASK_LANGUAGES else ("languages", "languages_spoken"))
    + (() if ASK_RELIGION else ("helper_religion", "religion"))
    + (() if ASK_COOKING else ("cooking", "cooking_ability"))
    + (() if ASK_HOUSE_RULES else ("additional_notes",))
)
# The lists as they were before the removal, for the self-checks that still
# guard the removed fields' own wording in case a switch is turned back on.
# Nothing in app/ reads it.
FIELDS_BEFORE_REMOVAL: dict[str, list[Field]] = {k: list(v) for k, v in SERVICE_FIELDS.items()}
for _service in SERVICE_FIELDS:
    SERVICE_FIELDS[_service] = [
        f for f in SERVICE_FIELDS[_service] if f.key not in _REMOVED_QUESTION_KEYS
    ]

# Thomas's review, 15 Nov 2026. Each switch on its own; False restores the
# earlier question exactly.
# SPECIAL_REQUIREMENTS_Q_ENABLED - the employer's "Which of these would she need
#   to do: window cleaning, car washing..." is replaced, in the same place, by a
#   question about special needs or routines (PENDING THOMAS APPROVAL). Filed as
#   special_requirements; a "no" moves on. The helper's own duties question
#   (duties_willing) is unchanged.
# ASK_CONTACT_PREFERENCE - False: "Would you prefer updates by email, WhatsApp
#   or both?" is asked in no flow. The email field stays where it was, gated on
#   that answer, so it is never asked either - but its gate is now always
#   undecided, which still puts it in front of the extractor, so an email the
#   client volunteers is saved exactly as before. No default value is written.
SPECIAL_REQUIREMENTS_Q_ENABLED = settings.special_requirements_q_enabled
ASK_CONTACT_PREFERENCE = settings.ask_contact_preference
_SPECIAL_REQUIREMENTS = Field(
    "special_requirements",
    "any special needs or routines she should know about",
    "Are there any special needs or routines she should know about? For example, taking a "
    "family member to the hospital once a month for dialysis, or taking a child to school at "
    "6 am and bringing them home at 11 am on weekdays. If there's nothing like that, just say no.",
    max_asks=1,
    optional=True,
)
# The lists before these two changes, for the self-checks that still guard the
# old questions' wording in case a switch is turned back. Nothing in app/ reads it.
FIELDS_BEFORE_15NOV: dict[str, list[Field]] = {k: list(v) for k, v in SERVICE_FIELDS.items()}
if SPECIAL_REQUIREMENTS_Q_ENABLED:
    for _service in ("new_hiring", TRANSFER_EMPLOYER):
        SERVICE_FIELDS[_service] = [
            replace(_SPECIAL_REQUIREMENTS, gate=f.gate, group=f.group)
            if f.key == "special_duties" else f
            for f in SERVICE_FIELDS[_service]
        ]
if not ASK_CONTACT_PREFERENCE:
    for _service in SERVICE_FIELDS:
        SERVICE_FIELDS[_service] = [
            f for f in SERVICE_FIELDS[_service] if f.key != "update_channel"
        ]

# 2026-10-30 (3766, all at once): "yes" to the pets question was followed by a
# bare "What kind, and how many?" in the missing-details list, with nothing to
# say what it was about. A follow-up question names its subject. False = the
# old questions.
FOLLOW_UP_WITH_CONTEXT = True
_CONTEXT_QUESTIONS = {
    "pet_detail": "You mentioned you have pets – what kind, and how many?",
    "children_detail": "You mentioned childcare – how many children, and how old are they?",
    "elderly_detail": ("You mentioned eldercare – could you tell me a bit about them: their age, "
                       "how mobile they are, and any medical conditions?"),
}
if FOLLOW_UP_WITH_CONTEXT:
    for _service in SERVICE_FIELDS:
        SERVICE_FIELDS[_service] = [
            replace(f, question=_CONTEXT_QUESTIONS[f.key]) if f.key in _CONTEXT_QUESTIONS else f
            for f in SERVICE_FIELDS[_service]
        ]


def missing_fields(service_type: str | None, collected: dict[str, Any]) -> list[Field]:
    """What still has to be asked — gated fields that do not apply are not missing."""
    return [
        field
        for field in applicable_fields(service_type, collected)
        if not str(collected.get(field.key) or "").strip()
        and not (REPLACEMENT_NO_HELPER_NAME and service_type == "replacement"
                 and field.key == "helper_name")
    ]


def preceding_group(service_type: str | None, collected: dict[str, Any], field: Field) -> str:
    """The topic covered just before this field, or "" if it opens the flow.

    Lets the collector tell the model it is changing the subject, so the move
    from pets to salary gets a seam instead of reading as the next row of a form.
    """
    ordered = applicable_fields(service_type, collected)
    for index, candidate in enumerate(ordered):
        if candidate.key == field.key:
            # Back to the nearest field that belongs to a topic at all. A field
            # with no group of its own must not make the NEXT one announce a
            # subject change it never left — reading the blank straight off
            # would have the collector introduce a topic the client is already
            # halfway through.
            for earlier in reversed(ordered[:index]):
                if earlier.group:
                    return earlier.group
            return ""
    return ""


# What still has to be collected after the chat, and never over it. These are
# the Singpass-backed fields on the work permit application: the employer's
# legal identity, their spouse's, where they live, what they earn and who else
# is at the address. The bot must not ask for any of it (Rule 4), so the ticket
# carries it as the salesperson's next step — otherwise a qualification the bot
# ran perfectly still leaves the agent wondering what is outstanding.
PENDING_DOCUMENTATION = (
    "Singpass identity (full legal name, NRIC/FIN, date of birth, citizenship, "
    "passport if EP holder)",
    "Marital status, and spouse identity and citizenship if married",
    "Residential address and type of residence",
    "Occupation, employer and monthly income bracket (NOA)",
    "Family members at the same address (name, relationship, IC/BC, date of birth)",
)

# Only the employer new-hire flow, which is the one that qualifies a client in
# full and therefore the one where "what is left to do" is a real question.
# direct_hiring and replacement end in the same paperwork, but neither was
# changed here and neither collects enough for the note to add anything an
# agent does not already know — adding it there would just be noise on a
# ticket whose handling nobody has revisited.
_DOCUMENTATION_SERVICES = {"new_hiring"}


def pending_documentation(service_type: str | None) -> tuple[str, ...]:
    return PENDING_DOCUMENTATION if service_type in _DOCUMENTATION_SERVICES else ()


def priority_for(service_type: str | None) -> str:
    """The level a new ticket opens at.

    Set once, here, at insert. The portal owns it from then on: an agent can
    re-triage a ticket to any of high/medium/low and nothing in the bot
    overwrites that. cb_tkt_priority_check permits both these values and the
    'urgent'/'normal' they replaced while the migration is in flight.
    """
    return "high" if service_type in HIGH_PRIORITY_SERVICES else "medium"


# Step 5 Batch B2 item 1 (2026-10-14): a reference is never issued twice.
# CB-2026-0033 went out three times in one day, on test threads cleared with
# reset-ui between them: the number was read off the highest ticket still on
# cb_tickets, so deleting a ticket handed its number out again. The database
# counter (scripts/sql/ticket_number_001_counter.sql) only ever goes up, and
# two tickets at the same moment take two numbers. Until that file is applied
# the function is missing and the old read-max path below is used, logged.
# False = the old read-max path always.
TICKET_NUMBER_COUNTER = True
_COUNTER_RE = re.compile(r"^CB-\d{4}-\d{4,}$")


async def next_ticket_number() -> str:
    """CB-YYYY-NNNN, sequential within the calendar year."""
    year = datetime.now(tz=timezone.utc).year
    prefix = f"CB-{year}-"
    if TICKET_NUMBER_COUNTER:
        try:
            number = await db.rpc("cb_next_ticket_number", {"p_year": year})
        except Exception:  # noqa: BLE001 - the function may not be applied yet
            logger.exception(
                "cb_next_ticket_number failed - apply scripts/sql/ticket_number_001_counter.sql; "
                "falling back to the highest number on the table, which can reuse a deleted "
                "ticket's number"
            )
        else:
            if isinstance(number, str) and _COUNTER_RE.match(number):
                return number
            # None under readonly (the preview refuses every RPC but the KB search).
            if number is not None:
                logger.error("cb_next_ticket_number returned %r - using the old path", number)
    try:
        result = await db.execute(
            db.table(TABLE)
            .select("ticket_number")
            .like("ticket_number", f"{prefix}%")
            .order("ticket_number", desc=True)
            .limit(1)
        )
        rows = result.data or []
        if rows:
            last = str(rows[0]["ticket_number"]).rsplit("-", 1)[-1]
            return f"{prefix}{int(last) + 1:04d}"
    except Exception:  # noqa: BLE001
        logger.exception("Could not read the last ticket number — falling back to a timestamp")
        return f"{prefix}{datetime.now(tz=timezone.utc).strftime('%m%d%H%M')}"
    return f"{prefix}0001"


async def last_for_conversation(conversation_id: int) -> dict[str, Any] | None:
    """The client's most recent ticket, for the 'previous enquiry' prompt line."""
    recent = await recent_for_conversation(conversation_id, limit=1)
    return recent[0] if recent else None


async def recent_for_conversation(conversation_id: int, *, limit: int = 3) -> list[dict[str, Any]]:
    """The client's last few tickets, newest first, so the prompt can flag a
    topic that looks different from what they raised before — not just repeat
    the single latest one. ``description`` is what carries the distinguishing
    detail (whose care, which child) that service_type alone cannot.
    """
    try:
        result = await db.execute(
            db.table(TABLE)
            .select("service_type, status, created_at, description")
            .eq("conversation_id", conversation_id)
            .order("created_at", desc=True)
            .limit(limit)
        )
    except Exception:  # noqa: BLE001 - a missing history line must not break the turn
        logger.exception("Could not read recent tickets for conversation %s", conversation_id)
        return []
    return result.data or []


async def latest_closed_at(conversation_id: int) -> datetime | None:
    """When a ticket on this conversation was last resolved or closed, if ever.

    The portal owns ticket status; an agent closing one ends the human pause on
    the chat at once (webhook.HUMAN_IDLE_GATE). A failed read is None.
    """
    try:
        result = await db.execute(
            db.table(TABLE)
            .select("updated_at")
            .eq("conversation_id", conversation_id)
            .in_("status", ["resolved", "closed"])
            .order("updated_at", desc=True)
            .limit(1)
        )
    except Exception:  # noqa: BLE001
        logger.exception("Could not read closed tickets for conversation %s", conversation_id)
        return None
    for row in result.data or []:
        try:
            when = datetime.fromisoformat(str(row.get("updated_at")).replace("Z", "+00:00"))
        except ValueError:
            return None
        return when if when.tzinfo else when.replace(tzinfo=timezone.utc)
    return None


async def picked_up_recently(conversation_id: int, hours: float) -> bool:
    """Whether a live agent has a ticket on this conversation in progress.

    The portal moves a ticket to `in_progress` when an agent picks it up; the
    bot never writes a ticket's status. Within `hours` of that change the bot
    stays quiet on the whole thread (webhook.TICKET_PICKUP_PAUSES, 2026-10-23).
    A failed read is "no" - this pause is one more lock, not the only one.
    """
    if hours <= 0:
        return False
    cutoff = datetime.now(timezone.utc).timestamp() - hours * 3600
    try:
        result = await db.execute(
            db.table(TABLE)
            .select("updated_at")
            .eq("conversation_id", conversation_id)
            .eq("status", "in_progress")
            .order("updated_at", desc=True)
            .limit(1)
        )
    except Exception:  # noqa: BLE001
        logger.exception("Could not read picked-up tickets for conversation %s", conversation_id)
        return False
    for row in result.data or []:
        try:
            when = datetime.fromisoformat(str(row.get("updated_at")).replace("Z", "+00:00"))
        except ValueError:
            continue
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        if when.timestamp() >= cutoff:
            return True
    return False


async def completed_topics_for_conversation(conversation_id: int) -> dict[str, dict[str, Any]]:
    """Topics whose LATEST ticket on this conversation a human has resolved or
    closed, keyed like open_topics_for_conversation.

    So a status question about finished work is answered as finished. Live,
    conversation 3766, 2026-10-08: CB-2026-0026 (Yoyo's home leave) was
    resolved in the dashboard, the client asked "is there any update on yoyos
    home leave", and the bot started the home-leave questions again and raised
    CB-2026-0027 for the same request - then, asked again, promised to "check
    the latest update with our team and come back", which nobody would.
    """
    try:
        result = await db.execute(
            db.table(TABLE)
            .select("ticket_number, status, updated_at, captured_info")
            .eq("conversation_id", conversation_id)
            .order("updated_at", desc=True)
            .limit(20)
        )
    except Exception:  # noqa: BLE001 - a nicety; never break the turn over it
        logger.exception("Could not read completed tickets for conversation %s", conversation_id)
        return {}
    completed: dict[str, dict[str, Any]] = {}
    seen: set[str] = set()
    for row in result.data or []:
        info = row.get("captured_info") or {}
        keys = [info.get("topic_key"), *(info.get("also_topics") or [])]
        for key in [k for k in keys if k]:
            if key in seen:
                continue
            # The newest ticket on a topic decides it: an open one means the
            # topic is parked, not finished.
            seen.add(key)
            if row.get("status") not in OPEN_STATUSES:
                completed[key] = {
                    "ticket_number": row.get("ticket_number"),
                    "status": row.get("status"),
                    "updated_at": row.get("updated_at"),
                }
    return completed


async def helpers_on_conversation(conversation_id: int, *, limit: int = 10) -> list[dict[str, str]]:
    """Helpers this client has named on earlier tickets, newest first.

    The other half of "check whether the employer has a helper before" (agency,
    2026-10-08): `placements` is empty on the live database today, so for most
    clients the helpers they have told us about are the only ones we know.
    Offered for confirmation, never filled in silently - a client with two
    helpers asking about one of them is exactly the 2026-10-08 home-leave
    defect, the other way round.
    """
    try:
        result = await db.execute(
            db.table(TABLE)
            .select("captured_info, created_at")
            .eq("conversation_id", conversation_id)
            .order("created_at", desc=True)
            .limit(limit)
        )
    except Exception:  # noqa: BLE001 - a nicety; never break the turn over it
        logger.exception("Could not read ticket helpers for conversation %s", conversation_id)
        return []
    helpers: list[dict[str, str]] = []
    for row in result.data or []:
        details = ((row.get("captured_info") or {}).get("details") or {})
        name = str(details.get("helper_name") or "").strip()
        if not name or name.lower() in {"not provided", UNANSWERED.lower()}:
            continue
        helper = {"helper_name": name[:300]}
        nationality = str(details.get("nationality") or details.get("helper_nationality") or "").strip()
        if nationality:
            helper["nationality"] = nationality[:100]
        helpers.append(helper)
    return helpers


# Statuses a ticket must be in to still be "live" — eligible to be matched
# against, blocked on, or merged into. resolved/closed are immutable history:
# nothing here ever looks at them, so nothing here can ever touch them.
OPEN_STATUSES = ("open", "in_progress")


async def open_topics_for_conversation(conversation_id: int) -> dict[str, dict[str, Any]]:
    """Live tickets on this conversation, keyed by the topic they block.

    A topic with an entry here is off-limits to the bot until its ticket
    leaves OPEN_STATUSES — the routing check in the graph computes the same
    key fresh each turn via topic_key_for() and looks itself up here. The same
    map doubles as the candidate pool for find_merge_candidate(): every ticket
    here is live and on this conversation, which is exactly what both callers
    need, so one read serves both.
    Fails open (nothing blocked) on a lookup error: a DB hiccup should not be
    able to silently mute the bot on every topic at once.
    """
    try:
        result = await db.execute(
            db.table(TABLE)
            .select("id, ticket_number, service_type, description, status, captured_info, created_at")
            .eq("conversation_id", conversation_id)
            .in_("status", OPEN_STATUSES)
            .order("created_at")
        )
    except Exception:  # noqa: BLE001
        logger.exception("Could not read open tickets for conversation %s", conversation_id)
        return {}

    topics: dict[str, dict[str, Any]] = {}
    for row in result.data or []:
        info = row.get("captured_info") or {}
        primary = info.get("topic_key") or primary_service_type(row)
        # also_topics are the ones folded in later (see add_topic_key). They
        # block exactly as the ticket's own topic does — the whole point of
        # merging is that one human is now handling all of it.
        for key in [primary, *(info.get("also_topics") or [])]:
            if key:
                topics[key] = row
    return topics


def primary_service_type(row: dict[str, Any] | None) -> str | None:
    """The service a ticket was originally raised for.

    service_type is stored as an array so one ticket can cover more than one
    service after a merge; this is always the first element — the portal-safe
    value _storable_service() chose when the row was created, and the one
    everything that needs a single hashable key (a topic map, a log line)
    should read.
    """
    values = (row or {}).get("service_type") or []
    return values[0] if values else None


# 2026-10-28: a ticket is described by its true topic (captured_info.topic_key)
# where the stored service_type is a substitute. False = the stored value.
TRUE_TOPIC_LABEL = True


def service_types_label(row: dict[str, Any] | None) -> str:
    """Every service a ticket covers, in plain words — 'hiring a new helper and our fees'."""
    values = list((row or {}).get("service_type") or [])
    # The stored value is a substitute when the true topic is not one of the
    # eleven the column allows: a helper's registration is filed under
    # new_hiring and was described to the model as "hiring a new helper", which
    # it paraphrased to a helper as "your placement" (CB-2026-0125, 2026-10-28).
    true_topic = ((row or {}).get("captured_info") or {}).get("topic_key")
    if TRUE_TOPIC_LABEL and true_topic and true_topic not in TICKET_SERVICE_TYPES and values:
        values[0] = true_topic
    labels = [service_label(v) for v in values]
    if not labels:
        return "their enquiry"
    if len(labels) == 1:
        return labels[0]
    return " and ".join(labels)


# How many follow-ups are kept on a ticket. An agent needs the recent gist of
# what the client has said since — not an unbounded transcript growing on a
# JSONB column forever.
_MAX_FOLLOW_UPS = 10


async def add_follow_up(ticket_id: str | None, message: str, *, source: str | None = None) -> None:
    """Record a message that arrived on a topic after its ticket was raised.

    Without this, anything the client says while a topic is parked — a chase,
    a correction, a new detail — never reaches the agent opening the ticket;
    it only ever reached the transcript. Never raises: called from the reply
    path, where a logging failure must not cost the client their reply.
    """
    if not ticket_id or not (message or "").strip():
        return
    try:
        row = await db.select_one(TABLE, "captured_info", id=ticket_id)
        if row is None:
            return
        info = dict(row.get("captured_info") or {})
        follow_ups = list(info.get("follow_ups") or [])
        entry = {"at": datetime.now(tz=timezone.utc).isoformat(), "message": message.strip()[:500]}
        if source:
            entry["source"] = source
        follow_ups.append(entry)
        info["follow_ups"] = follow_ups[-_MAX_FOLLOW_UPS:]
        await db.update(TABLE, {"captured_info": info}, id=ticket_id)
    except Exception:  # noqa: BLE001 - a logging failure must not cost the client their reply
        logger.exception("Could not record a follow-up on ticket %s", ticket_id)


# --- Description -----------------------------------------------------------
#
# A description is a briefing, not a transcript. It is composed from what we
# know about the enquiry — never assembled out of raw client messages, which is
# what produced the eight-line timestamped logs of "Also: 6756453423" that made
# the column unreadable. Three parts, in this order:
#
#   Employer needs help hiring a new helper.     <- one summary sentence
#   Care type: elderly care                      <- the captured facts, labelled
#   Case ID: 6756453423
#   Also asked about: our fees.                  <- anything folded in later
#
# Nothing here is timestamped: cb_tickets.created_at/updated_at already carry
# the times, and wp_chat_messages carries the conversation itself.

# What the ticket is, in one sentence, per service.
SERVICE_SUMMARIES = {
    "new_hiring": "needs help hiring a new helper",
    "candidate_new_hiring": "is looking for work as a helper",
    "candidate_registration": "is offering a helper for placement",
    "direct_hiring": "wants us to process a helper they have already chosen",
    "replacement": "wants to replace their current helper",
    "transfer": "needs help with a work permit transfer",
    "transfer_employer": "needs help transferring a helper in or out",
    "renewal": "needs a work permit renewal",
    "home_leave": "is arranging home leave for their helper",
    "passport_renewal": "needs help renewing a helper's passport",
    "fee_enquiry": "is asking about our agency fees",
    "salary_enquiry": "is asking about helper salary",
    "dispute_salary": "has raised a salary or leave issue",
    "missing_helper": "has reported that their helper has run away or gone missing",
    "complaint": "has lodged a complaint",
    "dispute_assault": "has reported a safety incident",
    "media_received": "sent an attachment for us to look at",
    "case_enquiry": "is asking about their existing case",
    "document_question": "is asking which documents are needed",
    "process_question": "is asking how the process works",
    "general_question": "asked something the bot could not answer",
}

# Who is asking, in the words an agent would use.
_CONTACT_NOUNS = {
    "employer": "Employer",
    "candidate": "Helper",
    "supplier": "Agent",
    "partner": "Partner",
}

# Labels for the captured values that go on the description. The Field.label
# wording is written to sit inside a spoken question ("May I have your case
# ID?"), which reads oddly as a column heading, so the ones an agent scans for
# get their own heading here and everything else falls back to the field label.
_DETAIL_LABELS = {
    "case_id": "Case ID",
    # Resolved from the portal, never asked for — see contact.get_cases. The
    # ban is on ASKING a client for a case reference, not on putting the one we
    # already hold in front of the agent who picks the ticket up.
    "case_number": "Case",
    "full_name": "Name",
    "helper_name": "Helper",
    "helper_in_mind": "Helper in mind",
    "email": "Email",
    "update_channel": "Prefers updates by",
    "contact_number": "Contact number",
    "nationality": "Nationality",
    "preferred_nationality": "Preferred nationality",
    "requirement": "Care type",
    "care_type": "Care type",
    "first_time_hire": "Hired before",
    "children_detail": "Children",
    # CONFIRM_BEFORE_CLOSE: the client changed the details three times while
    # confirming them (app/graph/confirm.py).
    "confirmation_note": "Note for the team",
    "elderly_detail": "Elderly",
    "household": "Household size",
    "home_type": "Home",
    "pets": "Pets",
    "helper_room": "Her room",
    "helper_profile": "Age / experience wanted",
    "special_duties": "Extra duties",
    "special_requirements": "Special requirements",
    "pet_detail": "Pet details",
    "languages": "Languages at home",
    "hire_source": "Experience wanted",
    "home_size": "Bedrooms / bathrooms",
    "cooking": "Cooking",
    "helper_religion": "Religion preferred",
    "religion": "Her religion",
    "rest_day": "Rest day",
    "additional_notes": "Also mentioned",
    "insurance_need": "Insurance needed for",
    "policy_expiry": "Current policy ends",
    "helper_tenure": "Current helper's time with them",
    "helper_from_us": "Where the current helper came from",
    "current_helper_exit": "Current helper going",
    "replacement_preferences": "Wants in the replacement",
    "referral_source": "Heard about us via",
    "referrer_name": "Referred by our staff member",
    "start_timeline": "Start date",
    "timeline": "Needed by",
    "budget": "Budget",
    "experience": "Experience",
    "current_location": "Currently in",
    "availability": "Available from",
    "permit_expiry": "Work permit expires",
    "passport_expiry": "Passport expires",
    "leave_dates": "Travel dates",
    "leave_reason": "Reason for the leave",
    "requested_by": "Requested by",
    "employer_name": "Her employer",
    "employer_contact": "Her employer's number",
    "employer_consent": "Employer consent",
    # The candidate's own half of the matching form. Every heading says whose
    # answer it is, because a consultant reads this ticket beside an employer's
    # and the two hold the opposite side of the same question - "Languages at
    # home" against "Languages she speaks", "Her room" against "Room".
    "age": "Age",
    "work_scope": "Work she can take on",
    "experience_field": "Worked in before",
    "languages_spoken": "Languages she speaks",
    "cooking_ability": "Cooking she can do",
    "duties_willing": "Extra duties she will do",
    "pet_comfort": "Comfortable with pets",
    "room_sharing": "Room",
    "rest_day_preference": "Rest days she wants",
    "expected_salary": "Salary she is looking for",
    "candidate_notes": "Also mentioned",
    # Direct hire — every one of these is about the helper the employer has
    # already chosen, so the headings say so. Without them the ticket falls
    # back to the Field.label, which is written to sit inside a spoken
    # question ("the helper's full name") and reads oddly as a heading.
    "helper_contact": "Helper's number",
    "helper_nationality": "Helper's nationality",
    "helper_transfer_case": "In Singapore on a permit with another employer",
    "helper_availability": "She can start",
    "notice_clearance": "Notice / clearance",
    "reason": "Reason",
    "issue_detail": "Issue",
    "complaint_subject": "About",
    "complaint_detail": "Complaint",
    "issue_duration": "Ongoing for",
    "client_message": "In their words",
    # A vague action request and the answer to our question about it
    # (app/graph/clarify.py, 2026-10-28).
    "request_summary": "Request (clarified)",
    "lead_number": "Lead",
    "attachments": "Attachments",
}

# Recorded by the collector for a field the client would not answer. It belongs
# in captured_info, where the gap is honest, but not on a briefing line.
_UNANSWERED = UNANSWERED

_MAX_DETAIL_VALUE = 120
_ALSO_PREFIX = "Also asked about:"


def _one_line(text: str | None) -> str:
    """Collapse a value to a single short line."""
    body = re.sub(r"\s+", " ", (text or "").strip())
    if len(body) <= _MAX_DETAIL_VALUE:
        return body
    return body[:_MAX_DETAIL_VALUE].rsplit(" ", 1)[0] + "…"


def _detail_label(service_type: str | None, key: str) -> str:
    if key in _DETAIL_LABELS:
        return _DETAIL_LABELS[key]
    for field in fields_for(service_type):
        if field.key == key:
            return field.label[:1].upper() + field.label[1:]
    return key.replace("_", " ")[:1].upper() + key.replace("_", " ")[1:]


def summary_line(service_type: str | None, contact_type: str | None) -> str:
    """'Employer needs help hiring a new helper.' — the top line of a ticket."""
    who = _CONTACT_NOUNS.get((contact_type or "").strip(), "Client")
    what = SERVICE_SUMMARIES.get(service_type or "")
    if not what:
        what = f"needs help with {service_label(service_type)}"
    return f"{who} {what}."


def compose_description(
    service_type: str | None,
    contact_type: str | None,
    captured: dict[str, Any] | None = None,
    *,
    also: list[str] | tuple[str, ...] = (),
) -> str:
    """The whole description, built from what we know rather than what was typed.

    ``captured`` is the flat collector bag (not the structured ticket shape), so
    this can be called before structure_captured() splits it.
    """
    lines = [summary_line(service_type, contact_type)]

    # In the order the flow asks for them, so the briefing reads the way the
    # conversation went. Anything captured outside the flow's own fields (a
    # media summary, the client's own words) follows.
    flat = {k: v for k, v in (captured or {}).items() if str(v or "").strip()}
    ordered = [f.key for f in fields_for(service_type) if f.key in flat]
    extras = [k for k in flat if k in _DETAIL_LABELS and k not in ordered]
    for key in [*ordered, *extras]:
        value = _one_line(str(flat[key]))
        if not value or value.lower() == _UNANSWERED:
            continue
        lines.append(f"{_detail_label(service_type, key)}: {value}")

    also_line = _also_line(also)
    if also_line:
        lines.append(also_line)
    return "\n".join(lines)


def _also_line(also: list[str] | tuple[str, ...]) -> str:
    labels = []
    for key in also or ():
        label = service_label(key)
        if label not in labels:
            labels.append(label)
    if not labels:
        return ""
    return f"{_ALSO_PREFIX} {', '.join(labels)}."


def initial_description(
    service_type: str | None,
    contact_type: str | None = None,
    captured: dict[str, Any] | None = None,
) -> str:
    """The description a ticket is created with."""
    return compose_description(service_type, contact_type, captured)


async def set_also_asked(ticket_id: str, also: list[str]) -> None:
    """Rewrite the 'Also asked about:' line to cover everything folded in so far.

    Rewritten rather than appended: the list is derived from
    captured_info.also_topics, which is already the complete set, so appending
    would just restate it once per turn. Never raises — a missing briefing line
    must not cost the client their reply.
    """
    if not ticket_id:
        return
    try:
        row = await db.select_one(TABLE, "description", id=ticket_id)
        if row is None:
            return
        lines = [
            ln
            for ln in (row.get("description") or "").splitlines()
            if ln.strip() and not ln.startswith(_ALSO_PREFIX)
        ]
        line = _also_line(also)
        if line:
            lines.append(line)
        await db.update(TABLE, {"description": "\n".join(lines)}, id=ticket_id)
    except Exception:  # noqa: BLE001
        logger.exception("Could not update the 'also asked' line on ticket %s", ticket_id)


async def add_service_type(ticket_id: str, service_type: str | None) -> None:
    """Add a service type to a ticket's service_type array, if it belongs there.

    Silently does nothing for a value outside the portal's fixed list
    (candidate_new_hiring, media_received, a bare intent used as a fallback
    topic) — cb_tkt_service_check only allows the same eleven values a ticket
    could ever be created under, and the real value is already on record in
    captured_info.topic_key regardless of what this array holds. The first
    element is never touched here — it stays whatever the ticket was
    originally raised for (see primary_service_type()).
    """
    if not ticket_id or service_type not in TICKET_SERVICE_TYPES:
        return
    try:
        row = await db.select_one(TABLE, "service_type", id=ticket_id)
        if row is None:
            return
        current = list(row.get("service_type") or [])
        if service_type in current:
            return  # already recorded — do not create duplicates
        await db.update(TABLE, {"service_type": current + [service_type]}, id=ticket_id)
    except Exception:  # noqa: BLE001
        logger.exception("Could not add service_type %r to ticket %s", service_type, ticket_id)


async def add_topic_key(ticket_id: str, topic_key: str | None) -> list[str] | None:
    """Record a second topic this ticket now also covers.

    open_topics_for_conversation() blocks a topic by looking its key up against
    open tickets. Without this, a topic folded into an existing ticket was
    never blocked: only the key the ticket was RAISED under is in the map, so
    the next message about the merged topic missed the block, ran the whole
    collection flow again, and came back round to the merge — appending to the
    same ticket on every turn. Recording it here means the second topic behaves
    exactly like the first: acknowledged once, then handled by the human.

    Unlike service_type, this takes any value — it is our own key, not the
    portal's constrained column, so candidate_new_hiring and the bare-intent
    fallback topics are all valid here.

    Returns the full also_topics list after the write, so the caller can rebuild
    the description's "Also asked about" line from it, or None when there was
    nothing to record.
    """
    if not ticket_id or not topic_key:
        return None
    try:
        row = await db.select_one(TABLE, "captured_info", id=ticket_id)
        if row is None:
            return None
        info = dict(row.get("captured_info") or {})
        if topic_key == info.get("topic_key"):
            return None  # this is what the ticket was raised for
        also = list(info.get("also_topics") or [])
        if topic_key in also:
            return also
        info["also_topics"] = also = also + [topic_key]
        await db.update(TABLE, {"captured_info": info}, id=ticket_id)
        return also
    except Exception:  # noqa: BLE001
        logger.exception("Could not record topic %r on ticket %s", topic_key, ticket_id)
        return None


async def merge_into(ticket_id: str, *, service_type: str | None) -> None:
    """Fold a related enquiry into an existing ticket instead of raising another.

    Deliberately takes no free text. It used to take the client's raw message
    and append it to the description, which is how the column filled up with
    "Also: 6756453423" and "Also: Dhdpyglxi" — fragments an agent cannot act
    on. What a merge actually adds is *which service* is now also covered; the
    message itself is already on the ticket as a follow-up (add_follow_up) and
    in the conversation transcript.

    The writes are independent and each fails safely on its own, so a partial
    failure still leaves the ticket valid rather than losing all of them.
    """
    await add_service_type(ticket_id, service_type)
    also = await add_topic_key(ticket_id, service_type)
    if also:
        await set_also_asked(ticket_id, also)


# Topics that always get their own ticket and never absorb another. A safety
# report or a formal complaint folded into a hiring enquiry is a complaint
# nobody sees; both directions of that merge are barred here.
ALWAYS_SEPARATE = {"dispute_assault", "dispute_salary", MISSING_HELPER, COMPLAINT}

# Which distinct piece of work each service belongs to.
#
# Two services in the same family are the same job seen from different angles
# and belong on one ticket. Two in different families are different jobs and
# must never share one, however close together they were mentioned: a transfer
# and a passport renewal are handled by different people, at different times,
# against different MOM submissions — merging them produced a single ticket
# reading ['new_hiring','fee_enquiry','transfer','passport_renewal'], which is
# four jobs and no owner for any of them.
#
# Anything not listed is its own family, so a new service type is separate by
# default rather than silently absorbed.
SERVICE_FAMILIES = {
    "new_hiring": "hiring",
    "direct_hiring": "hiring",
    CANDIDATE_HIRING: "candidate",
    CANDIDATE_REGISTRATION: "candidate",
}

# Topics that are not a piece of work in their own right — they qualify one.
# "How much is it?" and "what documents do I need?" asked during a hiring
# enquiry are part of that enquiry; asked cold, with nothing open, they raise
# their own ticket like anything else.
MODIFIER_TOPICS = {
    "fee_enquiry",
    "salary_enquiry",
    "general_question",
    "process_question",
    "document_question",
    "case_enquiry",
    "media_received",
}


def family_for(service_type: str | None) -> str:
    """The piece of work a service belongs to. Unlisted services are their own."""
    return SERVICE_FAMILIES.get(service_type or "", service_type or "")


def _families_covered(ticket: dict[str, Any]) -> set[str]:
    """Every family a ticket already covers — its own topic and anything merged.

    Read from captured_info, never from the service_type array: that column is
    constrained to the portal's eleven values, so a topic outside them is filed
    under a substitute (TICKET_SERVICE_FALLBACK sends an unanswerable general
    question to 'transfer'). Matching on the substitute would fold a real
    transfer request into an unrelated ticket. topic_key and also_topics hold
    the true values, which is exactly why they exist.
    """
    info = ticket.get("captured_info") or {}
    keys = [
        info.get("topic_key") or primary_service_type(ticket),
        *(info.get("also_topics") or []),
    ]
    return {family_for(key) for key in keys if key}


async def pick_ticket_to_update(
    open_tickets: dict[str, dict[str, Any]], *, message: str, service_type: str | None
) -> dict[str, Any] | None:
    """The live ticket this message belongs on, or None to raise a new one.

    The rule is the service family, decided in code rather than by a model:

      * a dispute or safety report always gets its own row (ALWAYS_SEPARATE);
      * a modifier topic — a fee, salary, document or process question, an
        attachment — lands on the open ticket it is qualifying;
      * anything else merges only into a ticket already covering its own
        family, and otherwise raises a new one.

    This replaces a merge-by-default rule that asked an LLM whether two topics
    were "the same issue" and folded them together whenever it was unsure. That
    fixed the duplicate-ticket-per-turn problem and created a worse one: four
    unrelated services on a single row. Families keep the deduplication (a fee
    question during a hiring enquiry still updates the hiring ticket) without
    ever merging two genuinely different jobs.
    """
    if service_type in ALWAYS_SEPARATE:
        return None

    candidates = [
        t
        for t in open_tickets.values()
        if t.get("id") and primary_service_type(t) not in ALWAYS_SEPARATE
        and not is_staff_ticket(t)
    ]
    if not candidates:
        return None

    if service_type in MODIFIER_TOPICS:
        # Qualifies whatever is open. With one ticket there is nothing to decide;
        # with several, ask which enquiry it belongs to and fall back to the one
        # being worked most recently.
        if len(candidates) == 1:
            return candidates[0]
        return await find_merge_candidate(
            {str(i): t for i, t in enumerate(candidates)}, message=message
        ) or candidates[-1]

    family = family_for(service_type)
    same_family = [t for t in candidates if family in _families_covered(t)]
    if not same_family:
        logger.info(
            "%r is a separate piece of work from the %d open ticket(s) — raising its own",
            service_type,
            len(candidates),
        )
        return None
    return same_family[-1]


async def find_merge_candidate(
    open_tickets: dict[str, dict[str, Any]], *, message: str
) -> dict[str, Any] | None:
    """Which open ticket a new ticket-worthy message continues, if any.

    The judgement itself, without the default: returns the ticket the model
    picked, or None when it picked none or was not confident enough. Callers
    decide what None means — pick_ticket_to_update() treats it as "raise a
    separate ticket", which is the only place that decision is made.
    """
    candidates = [t for t in open_tickets.values() if t.get("id")]
    if not candidates:
        return None

    from app.graph.llm import complete_json  # here: services must not import graph at module load
    from app.graph.prompts.templates import SAME_ISSUE_SYSTEM, SAME_ISSUE_USER

    lines = []
    for index, ticket in enumerate(candidates, start=1):
        # Every service the ticket already covers, not just the first — a
        # ticket already merged with fee_enquiry is exactly the kind of
        # context that should make the LLM more willing to fold a related
        # follow-up into it rather than raise another.
        label = service_types_label(ticket)
        description = (ticket.get("description") or "").strip() or "(no description yet)"
        lines.append(f"{index}. {label}\n   {description}")

    result = await complete_json(
        SAME_ISSUE_SYSTEM,
        SAME_ISSUE_USER.format(tickets="\n".join(lines), message=message),
        default={},
    )

    try:
        index = int(result.get("ticket_index"))
    except (TypeError, ValueError):
        return None
    try:
        confidence = float(result.get("confidence") or 0.0)
    except (TypeError, ValueError):
        confidence = 0.0

    # The bar sits at "more likely than not". It used to be 0.6, back when a
    # missed merge cost one extra ticket; now that a conversation is meant to
    # carry one live ticket, a hedged "probably the same" is the answer we want
    # to act on. Disputes and safety reports never reach here at all — see
    # ALWAYS_SEPARATE.
    if not (1 <= index <= len(candidates)) or confidence < 0.5:
        return None

    chosen = candidates[index - 1]
    logger.info(
        "Merge candidate: %r continues ticket %s (confidence %.2f): %s",
        message[:60],
        chosen.get("ticket_number"),
        confidence,
        result.get("reasoning") or "",
    )
    return chosen


# Flat keys that describe who is writing rather than what they asked for.
_CONTACT_KEYS = {
    "contact_type": "type",
    "whatsapp_name": "name",
    "whatsapp_number": "whatsapp_number",
}


def structure_captured(flat: dict[str, Any], *, detail_keys: set[str]) -> dict[str, Any]:
    """Group a flat bag of captured values into the shape a ticket stores.

        {"contact": {...}, "details": {...}, "notes": {...}}

    The collector and the lead writer both work in flat key/value pairs, and
    that is the right shape for them — a lead row has one column per answer.
    A ticket is read by a person, though, and a single flat dict mixing
    'preferred_nationality' with 'bot_note' and 'whatsapp_number' gives them no
    idea which parts are the client's answers and which are our own plumbing.
    The split happens here, at the last moment, so nothing upstream has to care.

    topic_key and enquiry_type are deliberately NOT folded in: create() puts
    them at the top level, where open_topics_for_conversation() looks for them.
    """
    contact: dict[str, Any] = {}
    details: dict[str, Any] = {}
    notes: dict[str, Any] = {}
    for key, value in (flat or {}).items():
        if value in (None, "", []):
            continue
        if key in _CONTACT_KEYS:
            contact[_CONTACT_KEYS[key]] = value
        elif key in detail_keys:
            details[key] = value
        else:
            notes[key] = value

    structured: dict[str, Any] = {}
    if contact:
        structured["contact"] = contact
    if details:
        structured["details"] = details
    if notes:
        structured["notes"] = notes
    return structured


async def create(
    *,
    conversation: dict[str, Any],
    service_type: str,
    captured_info: dict[str, Any],
    assigned_agent_id: str | None,
    assignment_rule: str | None,
    created_lead_id: str | None = None,
    description: str = "",
    complaint_level: str | None = None,
    priority: str | None = None,
    workflow_status: str | None = None,
) -> dict[str, Any] | None:
    stored_service, true_service = _storable_service(service_type, conversation)
    info = dict(captured_info or {})
    # The key a follow-up on this exact topic is matched against later — see
    # topic_key_for(). Always the value passed in here, never the (possibly
    # substituted) stored value, so a topic the portal's schema does not know
    # can still be blocked and resolved correctly.
    info.setdefault("topic_key", service_type)
    # The case this enquiry belongs to, when the portal holds one. cb_tickets
    # has no case_id column (checked against the live schema, 2026-09-09), so
    # the reference goes in captured_info, which is jsonb and needs no
    # migration. Additive: a conversation with no case is exactly as it was.
    _case = next(iter(conversation.get("matched_cases") or []), None)
    if _case and _case.get("case_number"):
        info.setdefault("case_number", _case["case_number"])
    if true_service:
        # First key, so it heads the agent's view of the ticket.
        info = {"enquiry_type": true_service, **info}

    payload = {
        "tenant_id": settings.tenant_id or None,
        "conversation_id": conversation["id"],
        # ticket_number is filled in by insert_numbered() below, which re-reads
        # it on a collision — two clients messaging at once otherwise generate
        # the same CB-YYYY-NNNN and the second ticket is silently lost.
        # An array so a later merge can add more services onto this same
        # ticket. Seeded with just stored_service, never true_service:
        # _storable_service() only sets true_service when the requested value
        # falls outside TICKET_SERVICE_TYPES, which is exactly what the
        # cb_tkt_service_check containment constraint enforces — a value that
        # needed substituting can never be a member in its own right. The real
        # requested type is still on record, in captured_info.topic_key /
        # enquiry_type above, regardless of what this array can hold.
        "service_type": [stored_service],
        "description": description or "",
        "priority": priority or priority_for(service_type),
        "captured_info": info,
        "employer_id": conversation.get("matched_employer_id"),
        "candidate_id": conversation.get("matched_candidate_id"),
        "supplier_id": conversation.get("matched_supplier_id"),
        "assigned_agent_id": assigned_agent_id,
        "assignment_rule": assignment_rule,
        "status": "open",
    }
    if created_lead_id:
        payload["created_lead_id"] = created_lead_id
    if complaint_level:
        payload["complaint_level"] = complaint_level
    if workflow_status:
        payload["workflow_status"] = workflow_status

    async def _insert(row: dict[str, Any]) -> dict[str, Any] | None:
        return await db.insert_numbered(
            TABLE,
            row,
            number_field="ticket_number",
            next_number=next_ticket_number,
        )

    try:
        ticket = await _insert(payload)
    except Exception:  # noqa: BLE001 - a ticket failure must not block the handover
        # cb_tickets.created_lead_id is a foreign key to leads(id), and the graph
        # checkpoint holds that id for the life of the thread. Delete the lead row
        # and every later insert on the conversation violates the constraint —
        # forever, because nothing clears the stale pointer. Live: conversation 36
        # raised ten ticket_raised handovers in twenty minutes, every one with
        # ticket_id NULL and no ticket behind it, because L-2026-0001 had been
        # removed by hand.
        #
        # The ticket is the work item; the lead link is a convenience. Dropping
        # the link to keep the ticket is the right trade in both directions.
        if not created_lead_id:
            logger.exception("Ticket creation failed for conversation %s", conversation["id"])
            return None
        logger.exception(
            "Ticket creation failed for conversation %s — retrying without the "
            "created_lead_id %s, which no longer resolves",
            conversation["id"],
            created_lead_id,
        )
        orphaned = dict(payload)
        orphaned.pop("created_lead_id", None)
        # Keep the trail: the agent should still see which lead this came from,
        # even though the row it pointed at is gone.
        orphaned["captured_info"] = {
            **info,
            "notes": {
                **(info.get("notes") or {}),
                "lead_link_broken": created_lead_id,
            },
        }
        try:
            ticket = await _insert(orphaned)
        except Exception:  # noqa: BLE001
            logger.exception(
                "Ticket creation failed for conversation %s even without the lead link",
                conversation["id"],
            )
            return None

    if ticket:
        logger.info(
            "Created ticket %s (%s, %s) on conversation %s",
            ticket.get("ticket_number"),
            f"{service_type} as {stored_service}" if true_service else service_type,
            payload["priority"],
            conversation["id"],
        )
        # ADLC: the dashboard's event log, fire-and-forget (app/services/monitor_events.py).
        from app.services import monitor_events

        monitor_events.record(monitor_events.TICKET_RAISED, conversation_id=conversation["id"],
                              ticket_ref=ticket.get("ticket_number"), level=complaint_level,
                              reason=f"ticket raised: {service_type}",
                              details={"service": service_type, "stored": stored_service,
                                       "priority": payload["priority"]})
    return ticket


def summarize(service_type: str | None, captured: dict[str, Any]) -> str:
    """Human-readable one-liner for logs and agent-facing notes."""
    labels = {field.key: field.label for field in fields_for(service_type)}
    parts = [
        f"{labels.get(key, key)}: {value}"
        for key, value in (captured or {}).items()
        if str(value or "").strip()
    ]
    return "; ".join(parts) or "no details captured"


# --- Dec 2026 FIX 2: sending a helper home without a replacement -------------
# (app/graph/send_back.py, SEND_BACK_INTENT_ENABLED). Its own service so its
# ticket topic never collides with a replacement's, filed under 'replacement'
# (the nearest of the eleven) with the true key in captured_info, like
# transfer_employer. Only the essentials: the client's name, the helper's name
# if we do not have it, and her intended last day. Nothing about a replacement,
# a new helper or a start date. Absent with the switch off.
SEND_BACK = "send_back"
if settings.send_back_intent_enabled:
    SERVICE_FIELDS[SEND_BACK] = [
        Field("full_name", "name", "May I know your name?", max_asks=2, group="who they are"),
        Field("helper_name", "helper's name", "May I know your helper's name?", max_asks=2),
        Field(
            "last_day",
            "her intended last day with them",
            "When would you like her last day with you to be?",
            max_asks=2,
        ),
    ]
    SERVICE_LABELS[SEND_BACK] = "sending their helper home"
    SERVICE_SUMMARIES[SEND_BACK] = "wants to send their current helper home, without a replacement"
    TICKET_SERVICE_FALLBACK[SEND_BACK] = "replacement"
    NAME_FROM_RECORD_ONLY = NAME_FROM_RECORD_ONLY | {SEND_BACK}
    _DETAIL_LABELS.setdefault("last_day", "Her last day")


# --- Live test of 16 Dec 2026: "I need to talk to Shirley" is its own topic --
# (SPEAK_TO_STAFF_ENABLED). It rode the clarified-action path, so the ticket was
# raised as a case enquiry: stored as 'transfer' (the case-enquiry substitute),
# blocking every later case question, described "Client is asking about their
# existing case. In their words: ..." on a number with no case (CB-2026-0332).
# Now its own topic key, which no classification ever computes, so it blocks
# nothing; never folded into another ticket and never folded into; stored under
# the most neutral of the eleven allowed values (an enquiry, not a sale), with
# the true topic in captured_info.topic_key, which is what the portal shows as
# "Filed as a substitute". Absent with the switch off.
SPEAK_TO_STAFF = "speak_to_staff"
if settings.speak_to_staff_enabled:
    SERVICE_LABELS[SPEAK_TO_STAFF] = "speaking to a member of our team"
    SERVICE_SUMMARIES[SPEAK_TO_STAFF] = "asked to speak to a member of our team"
    TICKET_SERVICE_FALLBACK[SPEAK_TO_STAFF] = "fee_enquiry"
    _ALWAYS_FALLBACK.add(SPEAK_TO_STAFF)


def staff_description(name: str | None, reason: str | None = None) -> str:
    """'Client asked to speak to Shirley. Reason: about my refund.'"""
    text = f"Client asked to speak to {name or 'our team'}."
    said = " ".join(str(reason or "").split()).strip().rstrip(".!")
    return f"{text} Reason: {said}." if said else text


async def set_description(ticket_id: str | None, description: str) -> None:
    """Replace a ticket's description. Never raises."""
    if not ticket_id or not description:
        return
    try:
        await db.update(TABLE, {"description": description}, id=ticket_id)
    except Exception:  # noqa: BLE001 - a description write must not cost the reply
        logger.exception("Could not update the description on ticket %s", ticket_id)


def is_staff_ticket(row: dict[str, Any] | None) -> bool:
    return bool(settings.speak_to_staff_enabled
                and ((row or {}).get("captured_info") or {}).get("topic_key") == SPEAK_TO_STAFF)


async def set_captured_fields(ticket_id: str | None, fields: dict[str, Any]) -> None:
    """Put top-level keys on a ticket's captured_info (Dec 2026 FIX 4: the
    staff member asked for, and why). Never raises."""
    if not ticket_id or not fields:
        return
    try:
        row = await db.select_one(TABLE, "captured_info", id=ticket_id)
        if row is None:
            return
        info = {**dict(row.get("captured_info") or {}), **fields}
        await db.update(TABLE, {"captured_info": info}, id=ticket_id)
    except Exception:  # noqa: BLE001 - a logging failure must not cost the reply
        logger.exception("Could not update captured_info on ticket %s", ticket_id)
