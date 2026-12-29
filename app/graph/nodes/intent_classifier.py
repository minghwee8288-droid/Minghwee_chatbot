"""Node 1 — classify what the client wants."""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

from app.config import settings
from app.graph import clarify
from app.graph.closure import is_closing, is_pure_acknowledgement, needs_no_reply
from app.graph import confirm as _confirm
from app.graph.guards import (
    answering_our_question,
    asks_for_documents,
    asks_own_helper_rights,
    claire_has_spoken,
    confirms_being_a_helper,
    greeting_only,
    last_bot_line,
)
from app.graph.language import mainly_non_english
from app.graph.llm import complete_json
from app.graph.prompts.templates import (
    ASSAULT_VERIFY_SYSTEM,
    ASSAULT_VERIFY_USER,
    INTENT_SYSTEM,
    INTENT_USER,
)
from app.graph.state import (
    ALL_INTENTS,
    CANDIDATE_INTENT,
    CASE_INTENT,
    KB_QUESTION_INTENTS,
    MEDIA_INTENT,
    SERVICE_INTENTS,
    TICKET_ONLY_INTENTS,
    TICKETABLE_INTENTS,
    ConversationState,
    effective_contact_type,
)
from app.services import ticket as ticket_service

logger = logging.getLogger(__name__)

# Belt-and-braces safety net: these never depend on the model behaving.
ASSAULT_PATTERNS = re.compile(
    r"\b(assault|abuse[ds]?|abusive|molest|rape|beat(en|ing)?|hit me|hit her|hitting|"
    r"slap(ped|ping)?|punch(ed|ing)?|kick(ed|ing)?|choke|strangl|threaten(ed|ing)?|"
    r"violent|violence|harass(ed|ment)?|not safe|unsafe|injur(y|ed)|bleeding)\b",
    re.IGNORECASE,
)
# "run away" and "police report" were in the list above until 2026-09-29, and
# they are the two phrases an EMPLOYER uses about a helper who has gone
# missing - which is not a harm report and must not get the 999 script. Live,
# conversation 1687: "my helper has run away and is nowhere to be found ... i
# have called her 10 times" was force-classified dispute_assault with no
# verification and answered "please make sure everyone is safe right now, and
# call the police on 999 if anyone is in immediate danger". The agency: "bot is
# misreading the situation ... Bot should be responding with questions like
# behaviour of the helper before the day she went out and left, have client
# filed a police report". Worse, "police report" would have escalated the
# client's own ANSWER to that question. Both moved to HARM_SIGNALS below,
# which is verified by a second LLM check, so a helper writing that she wants
# to run away from an abusive home is still caught - by the model, which is
# told safety comes first, and out of hours by the verified net.

# An employer telling us their helper has run away, gone missing or not come
# back. Its own flow (ticket.MISSING_HELPER): the first steps from our records,
# then the questions an agent needs before they can act. The subject has to be
# the HELPER - "my helper / maid ... ran away" or "she did not come back" - so
# a helper writing "I ran away from my employer" does not match and stays with
# the model and the harm check.
_MISSING_HELPER = re.compile(
    r"\b(?:helper|maid|fdw|mdw|domestic\s+(?:helper|worker))\b[^.?!]{0,60}?"
    r"\b(?:ran|run|running|runs|gone|went)\s+away\b"
    r"|\b(?:helper|maid|fdw|mdw)\b[^.?!]{0,40}?\b(?:is|has\s+gone|went|gone|been)\s+missing\b"
    r"|\bmissing\s+(?:helper|maid)\b"
    r"|\b(?:helper|maid|fdw|mdw)\b[^.?!]{0,40}?\babscond"
    r"|\b(?:helper|maid|fdw|mdw|she)\b[^.?!]{0,40}?"
    r"\b(?:did\s*n.?t|didnt|has\s*n.?t|hasnt|never|not)\s+(?:come|came|return(?:ed)?)\s+"
    r"(?:back|home)\b",
    re.IGNORECASE,
)

# A client lodging a complaint about us (ticket.COMPLAINT). Deterministic, for
# the reason _MISSING_HELPER is: the model reads "I want to lodge a complaint"
# against the conversation it lands in, and on conversation 26 (2026-10-07) it
# kept the direct-hire intake that was in progress - "the client only greets
# and announces a complaint without describing its subject, so the active
# direct-hiring service remains in progress" - so the complaint raised no
# ticket and the client's description of it was answered with the next
# direct-hire question. A complaint is never an answer to one of our questions.
# The lookaheads keep "no complaints, thank you" and "not complaining, just
# asking" out of it.
_COMPLAINT = re.compile(
    r"^(?!.*\bno\s+complaints?\b)(?!.*\bnot\s+(?:a\s+)?complain)"
    r"(?!.*\bnothing\s+to\s+complain)"
    r"(?=.*?\b(?:complain(?:t|ts|ing|ed|s)?|grievances?)\b)",
    re.IGNORECASE | re.DOTALL,
)

# A REQUEST to lodge a complaint, as opposed to the word appearing at all.
# Needed only while the client is answering a question we just asked, because
# that is where the word turns up about something else. Live 2026-10-08, a
# replacement: asked why they want to replace the helper, the client wrote "He
# is not good at cooking, she always makes more salt in my food. Many times I
# have complained about this to you also" - the REASON, mentioning past
# complaints - and _COMPLAINT turned it into complaint ticket CB-2026-0031 with
# the replacement abandoned. Every phrasing conversation 26 used is still here,
# so "I want to lodge a complaint" mid-intake still opens one.
_LODGES_COMPLAINT = re.compile(
    r"^(?!.*\bno\s+complaints?\b)(?!.*\bnot\s+(?:a\s+)?complain)"
    r"(?!.*\b(?:don'?t|do\s+not|not)\s+(?:want|wish|need)\s+to\s+"
    r"(?:complain|lodge|file|make|raise))"
    r"(?=.*?(?:"
    r"\b(?:want|wish|would\s+like|like|need|have)\s+to\s+"
    r"(?:(?:lodge|file|make|raise|submit|log|register)\s+(?:a\s+|an\s+|my\s+)?"
    r"(?:formal\s+|official\s+)?(?:complaint|grievance)|complain)\b"
    r"|\b(?:lodge|file|make|raise|submit|log|register)\s+(?:a\s+|an\s+|my\s+)?"
    r"(?:formal\s+|official\s+)?(?:complaint|grievance)\b"
    r"|\b(?:i\s+have|i've\s+got|i\s+got)\s+(?:a\s+|an\s+)?(?:formal\s+)?(?:complaint|grievance)\b"
    r"|\bthis\s+is\s+(?:a\s+)?(?:formal\s+|official\s+)?(?:complaint|grievance)\b"
    r"|\bi(?:'m|\s+am)\s+complaining\b"
    r"))",
    re.IGNORECASE | re.DOTALL,
)

# Words that end a complaint collection early. Anything else said while one is
# being collected belongs to it - see the hold in intent_classifier().
_LEAVE_COMPLAINT = re.compile(
    r"\b(?:never\s*mind|forget\s+(?:it|the\s+complaint|about\s+it)|"
    r"cancel\s+(?:it|the\s+complaint|my\s+complaint)|no\s+need\s+to\s+log)\b",
    re.IGNORECASE,
)

# An explicit ask for a person (2026-10-28): "call me" is NOT one of these any
# more while clarify.VAGUE_ACTION_CLARIFY is on - it is a vague action request,
# asked about first (what about, and when). Talking to a person is immediate.
_EXPLICIT_HUMAN = re.compile(
    r"\b(speak|talk|chat)\s+(to|with)\s+(an?\s+)?(human|person|real person|someone|"
    r"agent|consultant|manager|boss|thomas)\b|\b(?:live|real|human)\s+agent\b",
    re.IGNORECASE,
)

# 2026-10-28, conversation 3766, 6:31 PM SGT. Mid transfer intake, "What
# documents do I need to hire a Filipino helper?" stayed on transfer (the live
# collection) and was answered with an MWO contract-verification list and the
# transfer question again. "Hire a [nationality] helper" with no transfer,
# release or return word in it is a NEW HIRE. A question about it is answered
# (answer_only); the next turn may collect. False = the classifier's label.
# 2026-10-30: a live collection holds through a question about our own
# question, and through the model swapping one hiring flow for its sibling on a
# turn that names no service (see the rule after the answer rule).
LIVE_COLLECTION_HOLDS = True
_HIRING_SIBLINGS = frozenset({"new_hiring", "transfer", ticket_service.TRANSFER_EMPLOYER})
_ASKS_WHAT_WE_MEANT = re.compile(
    r"\b(?:did\s*n[o']?t|do\s*n[o']?t|didnt|dont|not)\s+(?:understand|get)\b"
    r"|\bwhat\s+(?:is|was)\s+(?:this|that|it)\s+for\b|\bwhat\s+do\s+you\s+mean\b"
    r"|\bwhat\s+does\s+(?:this|that|it)\s+mean\b|\bwhy\s+(?:are|do)\s+you\s+ask"
    r"|\bmeaning\s*\?|\bnot\s+clear\b|\bunclear\b",
    re.IGNORECASE,
)


def asks_what_we_meant(message: str) -> bool:
    """The client asking what our last question meant, or why we asked it."""
    return bool(_ASKS_WHAT_WE_MEANT.search(message or ""))


HIRE_IS_NEW_HIRE = True
_HIRES_A_HELPER = re.compile(
    r"\b(?:hire|hiring|employ|employing)\s+(?:a\s+|an\s+|one\s+|another\s+)?(?:new\s+)?"
    r"(?:filipin[ao]|philippine|indonesian|myanmar|burmese)?\s*"
    r"(?:helper|maid|fdw|mdw|domestic\s+(?:helper|worker))s?\b",
    re.IGNORECASE,
)
_NOT_A_NEW_HIRE = re.compile(
    r"\b(?:transfer\w*|releas\w*|return\w*|replac\w*|direct(?:ly)?\s+hir\w*)\b", re.IGNORECASE
)
# Services a hire question may be lifted out of: the transfer flows (the live
# case), a bare money enquiry, or nothing at all. A direct hire or a
# replacement in hand keeps its own reading of "hire a helper".
_HIRE_LIFTS_FROM = {None, "transfer", "transfer_employer", "fee_enquiry", "salary_enquiry", "new_hiring"}


def hires_a_new_helper(message: str) -> bool:
    text = message or ""
    return bool(_HIRES_A_HELPER.search(text) and not _NOT_A_NEW_HIRE.search(text))


HUMAN_REQUEST_PATTERNS = re.compile(
    r"\b(speak|talk|chat)\s+(to|with)\s+(a\s+)?(human|person|real person|someone|"
    r"agent|consultant|manager|boss|thomas)\b|\bcall me\b|\bwho am i (talking|speaking) to\b",
    re.IGNORECASE,
)

# Deterministic transfer detector. The model keeps reading "transfer my maid" as
# new_hiring and showing the first-time-hire question — the one question a
# transfer must never get (client spec, 2026-09-03: "Hello" -> "I need to
# transfer my maid to someone else" -> "Is this your first time hiring...?").
# "transfer" within a few words of a helper/employer/permit word (either order),
# plus "change employer" and "take over a transfer". resolve_service() still
# splits an employer's transfer into its own employer-answerable flow.
_TRANSFER_PATTERN = re.compile(
    r"\btransfer\b(?:\W+\w+){0,4}\W+"
    r"(?:maid|helper|fdw|domestic\s+worker|worker|employer|permit|service|her|him|she)\b"
    r"|\b(?:maid|helper|fdw|domestic\s+worker|worker|employer|permit|her|she)\b"
    r"(?:\W+\w+){0,4}\W+\btransfer\b"
    r"|\bchange\s+(?:my\s+|her\s+|the\s+)?employer\b"
    r"|\btake\s+over\s+(?:a\s+)?transfer\b",
    re.IGNORECASE,
)

# Deterministic job-seeker detector. A helper offering herself is
# candidate_registration, but "I heard you provide work so we can earn money" /
# "I need a job" / "I can go to someone's home and do some work" was deflected as
# 'other' with a holding line (live, 2026-09-03). Phrased to catch a job-seeker
# without catching an employer: "someone's home" (a stranger's, not "my home"),
# "I am a maid", "need a job" — never "I need a helper".
#
# Split in two on 2026-09-18, because the two halves are not the same claim.
# Everything in ASKS_FOR_WORK is somebody asking for a job outright. SELF_ID is
# a person saying who she is, and that is all it is.
_JOBSEEKER_ASKS_FOR_WORK = re.compile(
    r"\b(?:need|want|looking\s+for|searching\s+for)\s+(?:a\s+)?(?:job|work\b)"
    r"|\blooking\s+for\s+(?:a\s+)?employer\b"
    r"|\bgive\s+me\s+(?:a\s+)?(?:job|work)\b"
    r"|\bregister\s+(?:me|myself)\b"
    r"|\bprovide\s+(?:some\s+)?work\s+(?:to|for)\s+(?:us|me)\b"
    r"|\b(?:someone|somebody)(?:'?s)?\s+home\b(?:\W+\w+){0,6}\W+\bwork\b"
    r"|\bwork\b(?:\W+\w+){0,6}\W+(?:someone|somebody)(?:'?s)?\s+home\b",
    re.IGNORECASE,
)

_JOBSEEKER_SELF_ID = re.compile(
    # The lookahead keeps "i am a helper's employer" out: that is the employer.
    r"\bi\s*(?:'m|\s+am)\s+(?:a\s+)?(?:maid|helper|domestic\s+worker)\b(?!\s*'s\b)",
    re.IGNORECASE,
)

# 2026-10-29, conversation 3766, 6:45 PM IST: "hey i need a job" raised
# CB-2026-0130 on the spot, with no question asked. The number still carried
# the 28 Oct employer testing - contact_type 'employer' on the row and an OPEN
# employer lead, which effective_contact_type() keeps over one message's
# reading - so resolve_service() treated her as an employer relaying a helper
# (THIRD_PARTY_EMPLOYER_RELAY) and kept the bare candidate_registration, which
# has no fields: "complete" on turn one, ticket. A reset cleared the lead and
# the same message at 6:48 PM started the intake. Asking for work in her own
# words, with no one else's helper named and no employer master record, is
# her registration: the classifier resolves it to candidate_new_hiring itself.
# False = resolve_service decides from the contact type, as before.
JOBSEEKER_SPEAKS_FOR_HERSELF = True

_JOBSEEKER_PATTERN = re.compile(
    _JOBSEEKER_ASKS_FOR_WORK.pattern + "|" + _JOBSEEKER_SELF_ID.pattern,
    re.IGNORECASE,
)


# 4 Nov 2026, conversation 4443: "what are your fees for a Filipino helper?", then "i
# want a job that's why asking", was asked "What kind of care would this be for?" a
# second time and raised fee ticket CB-2026-0170. The override below stands aside while
# a service is in hand, because "looking for work" may be someone else's helper
# ("she is looking for work elsewhere", as a reason for a replacement). The sender
# asking for work in the first person is her registration at ANY point: it ends the
# employer flow, with or without a record on the number. False = as above.
JOBSEEKER_ANY_POINT = True
_SEEKS_WORK_HERSELF = re.compile(
    r"\bi\s*(?:'?m|\s+am)?\s*(?:really\s+|just\s+)?(?:want|need|looking\s+for|searching\s+for|seeking)\s+"
    r"(?:(?:a|an|some|new|another)\s+){0,2}(?:job\b|work\b(?!\s+(?:done|permit|pass)))"
    r"|\bi\s+(?:want|need|would\s+like)\s+to\s+(?:work\b(?!\s+(?:permit|pass))|find\s+(?:(?:a|an|new)\s+){0,2}(?:job|work|employer))"
    r"|\b(?:helper|maid|domestic\s+worker)\s+(?:and\s+)?(?:i\s*(?:'?m|\s+am)\s+)?(?:looking|searching)\s+for\s+"
    r"(?:(?:a|an|new)\s+){0,2}(?:employer|job|work)\b"
    r"|\bi\s*(?:'?m|\s+am)?\s*(?:looking|searching)\s+for\s+(?:(?:a|an|new)\s+){0,2}employer\b"
    r"|^\W*(?:(?:hi|hello|hey)\W+)?(?:looking|searching)\s+for\s+(?:(?:a|an|new)\s+){0,2}(?:job|work|employer)\b"
    r"|\b(?:give|find)\s+me\s+(?:(?:a|an|new)\s+){0,2}(?:job|work|employer)\b"
    r"|\bsaya\s+(?:mau|ingin|cari|mencari|perlu)\s+(?:\w+\s+)?(?:kerja|pekerjaan)\b"
    r"|\b(?:gusto|kailangan)\s+ko\s+(?:ng\s+)?(?:trabaho|magtrabaho)\b|\bnaghahanap\s+ako\s+ng\s+trabaho\b",
    re.IGNORECASE,
)
_FOR_SOMEONE_ELSE = re.compile(
    r"\bfor\s+(?:my|our|her|him)\b|\bmy\s+(?:\w+\s+)?(?:helper|maid|worker|friend|sister|cousin)\b",
    re.IGNORECASE,
)


def seeks_work_herself(message: str) -> bool:
    text = message or ""
    return bool(
        JOBSEEKER_ANY_POINT
        and _SEEKS_WORK_HERSELF.search(text)
        and not _FOR_SOMEONE_ELSE.search(text)
        and not relays_another_helper(text)
    )


def _is_jobseeker(message: str, intent: str) -> bool:
    """Whether this message is somebody asking us for work.

    Asking for work outright is always a job seeker, whatever the model said.

    Saying "I am a helper" is NOT, once the model has already named a real
    service — she has told us who she is and then told us what she wants, and
    what she wants is the service. Live 2026-09-18, on the agency's home-leave
    test: the model classified "hi i am a helper and i want to go home leave"
    as `home_leave` CORRECTLY, 4 phrasings out of 4, and this override threw
    that away for `candidate_registration` with no service at all - so she was
    handed to a live agent on her first message, and the next seven turns ran
    the EMPLOYER's home-leave intake at her, "May I know your helper's name?"
    included. The self-identification is the one sentence a helper is most
    likely to open with, and it was the one sentence that broke her flow.
    Nothing is lost on the case this net was built for: measured on the same
    day, the model returns `candidate_registration` by itself for "i am a
    maid", "i am a helper looking for work" and "i am a maid and i need a job",
    and the override already skips an intent it has classified that way.

    The same holds for a QUESTION. Live 2026-10-12, conversation 4443: "i am
    helper i want to know my rights" was a general_question to the model and
    this override made it candidate_registration. Retrieval then tagged it
    "(candidate registration)", which pulls the employer's hiring rows to the
    top (0.540 against the helper's own rows at 0.529), and she was handed to
    a live agent for something the helper-rights rows answer. She is a helper
    already, asking a question - not a job seeker.
    """
    if _JOBSEEKER_ASKS_FOR_WORK.search(message):
        return True
    if not _JOBSEEKER_SELF_ID.search(message):
        return False
    return intent not in SERVICE_INTENTS and intent not in KB_QUESTION_INTENTS


# Enquiries that ride along inside a bigger service request rather than
# replacing it — a new-hiring client always asks about price at some point.
SOFT_SERVICES = {"fee_enquiry", "salary_enquiry"}


# DeepSeek regularly invents intent names — 'request for elderly care services',
# 'clarification', 'provide information'. Dropping those to 'other' sends a real
# hiring enquiry down the informational path, so nothing is ever collected.
# Salvage them by keyword before giving up.
_INTENT_ALIASES: tuple[tuple[re.Pattern[str], str], ...] = (
    # Before the hiring patterns: "I have a helper looking for work" contains
    # 'helper' and would otherwise be salvaged as new_hiring.
    (re.compile(
        r"candidate|job\s*seeker|register.*(helper|candidate|myself)|"
        r"(looking|search\w*)\s+for\s+(a\s+)?(job|work|employer)|"
        r"want[s]?\s+(a\s+)?(job|work)|find\w*\s+(a\s+)?job",
        re.I,
     ), "candidate_registration"),
    (re.compile(r"introduc|about\s+(you|your|the\s+agency)|who\s+are\s+you", re.I), "agency_info"),
    (re.compile(r"replace|replacement", re.I), "replacement"),
    (re.compile(r"insuran", re.I), "insurance"),
    (re.compile(r"renew", re.I), "renewal"),
    (re.compile(r"transfer", re.I), "transfer"),
    (re.compile(r"home\s*leave|vacation|going home", re.I), "home_leave"),
    (re.compile(r"passport", re.I), "passport_renewal"),
    (re.compile(r"direct\s*hir", re.I), "direct_hiring"),
    (re.compile(r"hir(e|ing)|new helper|maid|worker|domestic|elderly|childcare|kids|care", re.I), "new_hiring"),
    (re.compile(r"fee|cost|price|charge|package", re.I), "fee_enquiry"),
    (re.compile(r"salary|wage|pay", re.I), "salary_enquiry"),
    (re.compile(r"assault|abuse|violen|unsafe", re.I), "dispute_assault"),
    (re.compile(r"dispute|complain|grievance", re.I), "dispute_salary"),
    (re.compile(r"document|form|paperwork", re.I), "document_question"),
    (re.compile(r"process|procedure|step|timeline|how long", re.I), "process_question"),
    (re.compile(r"case|status|progress|update", re.I), "case_enquiry"),
    (re.compile(r"greet|hello|hi\b", re.I), "greeting"),
    (re.compile(r"clarif|information|assistance|enquir|inquir|question", re.I), "general_question"),
)


# Concrete services a client names outright, matched against their MESSAGE — the
# aliases above only ever see the model's returned intent string, never the
# client's own words. Deliberately only the standalone, unambiguous words: not
# new_hiring's broad net ("care", "kids", "worker") and not the money words, so
# this can override an ambiguous classification without mistaking an ordinary
# collection answer for a new request.
_NAMED_SERVICE = (
    # First, and a situation rather than a word: a helper who has run away is
    # named as surely as "transfer" is, and it is what keeps the stickiness
    # rules below from pulling the report back into whatever flow was running.
    (_MISSING_HELPER, ticket_service.MISSING_HELPER),
    # Second, for the same reason: a complaint names its own topic however much
    # of another service it mentions - "your agent never replied about my
    # transfer" is a complaint, not a transfer request. A REQUEST to complain,
    # not the word: "many times I have complained about this" names no service
    # (2026-10-08), and the bare word is already forced by the override in
    # intent_classifier() wherever it should be.
    (_LODGES_COMPLAINT, ticket_service.COMPLAINT),
    (re.compile(r"\btransfer\b", re.I), "transfer"),
    # Before renewal: "renew my insurance" names both, and the one the client
    # actually asked for is the insurance.
    (re.compile(r"\binsuran", re.I), "insurance"),
    # ...and before renewal for the SAME reason, which this table got right for
    # insurance and wrong for passports until 2026-09-18. "renew my helper's
    # passport" names both, and the one the client asked for is the passport:
    # `\brenew` matched first, so every passport phrasing resolved to `renewal`
    # - the WORK PERMIT service. Measured, 4 phrasings out of 4.
    #
    # It is a wrong PRICE, not merely a wrong label: a passport renewal is $450
    # and a work permit renewal is $695, and `FEE_STATED_SERVICES` holds both,
    # so the figure goes out stated rather than deferred. "A wrong price is
    # worse than a vague one" (2026-09-08) - and `ungrounded_figures` cannot
    # help, because $695 is genuinely in the records it grounds on.
    (re.compile(r"\bpassport\b", re.I), "passport_renewal"),
    (re.compile(r"\brenew", re.I), "renewal"),
    # The service names itself without the word "renewal". Live 2026-09-18:
    # "hello what is the fees for work permit" - the client dropped it, so
    # nothing here matched, the money rule could not fire and fee_enquiry
    # collected its own two hiring-shaped fields ("Which nationality are you
    # looking at?", "what kind of care would this be for?") on a work permit
    # question. Renewal is the only thing we do with a work permit.
    # Placed AFTER transfer and passport, so "transfer her work permit" is
    # still a transfer and "her passport and work permit" is still the
    # passport.
    (re.compile(r"\bwork\s*permit\b|\bwp\b", re.I), "renewal"),
    (re.compile(r"\breplace", re.I), "replacement"),
    (re.compile(r"\bhome\s*leave\b|\bgoing\s+home\b", re.I), "home_leave"),
    (re.compile(r"\bdirect\s*hir", re.I), "direct_hiring"),
)

# The client asking FOR work, as opposed to answering a question with a word that
# happens to be a service name. Gates the override below so "her passport is
# expiring" mid new_hiring does not get read as a passport_renewal request.
_WANTS_SERVICE = re.compile(
    r"\b(want|need|looking\s+for|require|help\s+with|do\s+you\s+(do|have|offer)|"
    r"can\s+you|would\s+like|another|other|different|new)\b",
    re.IGNORECASE,
)


# Status language: chasing the case a human already owns, as opposed to asking
# about the service in general. These are a chase even when phrased with
# "how long". Lives here rather than in blocked_topic_responder, which imports
# it, because that module already imports _named_service from this one and the
# reverse direction would be a cycle.
_CHASING_STATUS = re.compile(
    r"\bany\s+(?:update|news)\b"
    r"|\bwhat'?s?\s+(?:the\s+)?status\b"
    r"|\bhow\s+far\b"
    r"|\bis\s+it\s+(?:done|ready|approved|confirmed)\b"
    r"|\bstill\s+waiting\b"
    r"|\bprogress\b",
    re.IGNORECASE,
)

# Step 2d (2026-10-13). An update request is a chase, however it is worded.
# Live, conversation 3766 (CB-2026-0033): "any update?" got the status reply,
# and "ok can you tell me any updates on this" got "Noted, I've added that for
# our agent" - filed as a detail. "\bany\s+update\b" cannot match the plural,
# and _ASKS_US is anchored at the start, which "ok" defeats, so the message
# read as a statement. False = only _CHASING_STATUS counts, as before.
CHASE_BEFORE_NOTE = True

_ASKS_FOR_AN_UPDATE = re.compile(
    r"\bany\s+(?:updates?|news|word|progress|feedback)\b"
    r"|\bis\s+there\s+(?:an?\s+|any\s+)?(?:updates?|news|progress)\b"
    r"|\bupdates?\s+(?:me|us)\b"
    r"|\bupdates?\s+(?:on|about|regarding)\s+(?:this|that|it|my|the|her|his|our)\b"
    r"|\b(?:give|send|tell|share|let)\s+(?:me|us)\s+(?:know\s+)?(?:an?\s+|any\s+|the\s+)?"
    r"(?:latest\s+|current\s+)?(?:updates?|news|status|progress)\b"
    r"|\bkeep\s+(?:me|us)\s+(?:updated|posted|informed)\b"
    r"|\bwhat(?:'?s|\s+is)\s+(?:the\s+)?(?:latest|update|news)\b"
    r"|\bwhat(?:'?s|\s+is)\s+happening\s+(?:with|on|to)\b"
    r"|\bstatus\s+(?:update|of|on|check)\b"
    r"|\bwhere\s+are\s+(?:we|things)\s+(?:on|with|at)\b"
    r"|\bhow(?:'?s|\s+is)\s+(?:it|this|that|my|the|her)\b[^.?!]{0,30}"
    r"\b(?:going|coming\s+along|progressing)\b"
    r"|\banything\s+new\b"
    r"|\b(?:have|did)\s+you\s+hear[d]?\s+(?:anything|back)\b",
    re.IGNORECASE,
)


def asks_for_an_update(message: str) -> bool:
    """A chase or update request on the client's own case, with or without "?".
    Read before a message is treated as a detail to note."""
    body = message or ""
    if _CHASING_STATUS.search(body):
        return True
    return CHASE_BEFORE_NOTE and bool(_ASKS_FOR_AN_UPDATE.search(body))


# Step 2b (2026-10-13). A detail about a topic whose ticket is open stays on
# that topic, unless the client clearly asks for a different service. Live,
# conversation 3766: with work permit renewal CB-2026-0033 open, "also please
# note she prefers to fly on a weekend" was read as home_leave - the model's
# reasoning: "a preference for the helper's travel timing, indicating a
# home-leave arrangement" - and a new home-leave intake asked the helper's name
# again. False = the model's label stands, as before.
DETAIL_STAYS_ON_PARKED_TOPIC = True
# Step 5 Batch E item 10: see the rule in intent_classifier.
REST_DAY_PUSHBACK_STAYS = True


def _pushes_back_on_rest_day(message: str, collected: dict) -> bool:
    # Imported here: info_collector imports this module.
    from app.graph.nodes.info_collector import pushes_back_on_rest_day

    return pushes_back_on_rest_day(message, collected)

# Says outright that this is a detail for the record.
_GIVES_A_DETAIL = re.compile(
    r"\b(?:please\s+)?note\b|\bfyi\b|\bjust\s+so\s+you\s+know\b|"
    r"\bfor\s+your\s+(?:info|information|reference)\b|\bby\s+the\s+way\b|\bbtw\b|"
    r"\bforgot\s+to\s+(?:mention|say|tell)\b",
    re.IGNORECASE,
)
# Asks for something to be done. Anyone's want or need counts ("my helper
# needs to go home"), because a new request is the case that must NOT be held.
_REQUESTS_SOMETHING = re.compile(
    r"\b(?:want|wants|need|needs|would\s+like|looking\s+for|require|requires|"
    r"help\s+with|arrange|apply)\b",
    re.IGNORECASE,
)
_ASKS_US = re.compile(
    r"\?|^\W*(?:when|how|what|why|which|where|who|is|are|can|could|will|would|"
    r"did|do|does|any)\b",
    re.IGNORECASE,
)


def states_a_detail(message: str) -> bool:
    """A statement that adds something - not a question, a chase, a bare
    acknowledgement or a request for work. "please note" / "fyi" make it a
    detail even with a want or need in it; a named service is tested
    separately by the caller."""
    body = (message or "").strip()
    if (
        not body
        or _ASKS_US.search(body)
        or asks_for_an_update(body)
        or is_pure_acknowledgement(body)
        or is_closing(body)
    ):
        return False
    return bool(_GIVES_A_DETAIL.search(body)) or not _REQUESTS_SOMETHING.search(body)


def _named_service(text: str) -> str | None:
    """A concrete service the client named outright in their own words, if any."""
    for pattern, service in _NAMED_SERVICE:
        if pattern.search(text or ""):
            return service
    return None


def _coerce_intent(raw_intent: str, raw_service: Any) -> str:
    """Map whatever the model returned onto an intent we actually route on."""
    intent = (raw_intent or "").strip().lower().replace(" ", "_")
    if intent in ALL_INTENTS:
        return intent

    # The service field is often right even when the intent name is invented.
    if isinstance(raw_service, str) and raw_service in TICKETABLE_INTENTS:
        logger.info("Unknown intent %r — using service_type %r instead", raw_intent, raw_service)
        return raw_service

    for pattern, mapped in _INTENT_ALIASES:
        if pattern.search(raw_intent or ""):
            logger.info("Unknown intent %r — mapped to %r", raw_intent, mapped)
            return mapped

    logger.warning("Unknown intent %r from classifier — treating as other", raw_intent)
    return "other"


def _normalise_service(intent: str, raw_service: Any) -> str | None:
    service = raw_service if isinstance(raw_service, str) else None
    if service in TICKETABLE_INTENTS:
        return service
    if intent in TICKETABLE_INTENTS:
        return intent
    return None


# A wider net than ASSAULT_PATTERNS, used only by the out-of-hours override.
# There, recall matters more than precision: every hit is verified by a second
# LLM check before anything happens, so a false positive costs one API call,
# while a miss costs a client reporting harm at 2am and hearing nothing back.
# ASSAULT_PATTERNS stays tight because it force-escalates without verification.
HARM_SIGNALS = re.compile(
    r"\b(scared|afraid|frighten(ed|ing)?|terrified|panic|"
    r"lock(ed|ing)?\s+(her|herself|him|himself|the\s+door)|trapped|escape|"
    r"danger(ous)?|emergency|hurt(ing)?|harm(ed|ing)?|"
    r"forc(e|ed|ing)|not\s+allowed|won'?t\s+let\s+her|refus(e|ed|ing)\s+to\s+let|"
    r"took\s+her\s+passport|confiscat|"
    r"no\s+food|not\s+enough\s+food|starv(e|ed|ing)|no\s+sleep|"
    r"shout(ing|ed)?|scream(ing|ed)?|yell(ing|ed)?|"
    r"bruis(e|ed|es)|blood|wound|suicide|kill|"
    r"run(?:ning)?\s+away|ran\s+away|"
    r"police)\b",
    re.IGNORECASE,
)


# 2026-10-30: more crisis phrases force the safety reply, like ASSAULT_PATTERNS
# (no verification; the model harm check stays the second layer for anything
# they miss). Written in the first person where an employer would use the
# same words about a helper ("she cannot go out alone"), and "no food" only
# as being given none ("no food allergies" is an intake answer). English plus
# a few unambiguous Bahasa Indonesia and Tagalog phrases. Self-harm has no
# flow of its own, so it takes the same safety reply.
# False = ASSAULT_PATTERNS alone, as before.
CRISIS_KEYWORDS = True
CRISIS_PATTERNS = re.compile(
    # locked in / not allowed out
    r"\blocked\s+(?:me\s+)?(?:in|inside|up)\b|\b(?:i|we)\s+(?:am\s+|'m\s+|are\s+)?"
    r"(?:cannot|can'?t|cant|not\s+allowed\s+to|never\s+allowed\s+to)\s+go\s+out\b"
    r"|\b(?:i\s+am|i'?m|we\s+are)\s+not\s+allowed\s+(?:to\s+go\s+)?out\b"
    r"|\b(?:not|never|won'?t|don'?t)\s+let(?:ting)?\s+me\s+(?:go\s+)?out\b"
    r"|\bdikurung\b|\bikinulong\b|\bnakakulong\b"
    # no food
    r"|\bno\s+food\s+(?:for|since|to\s+eat|given)\b|\bnot\s+(?:been\s+)?given\s+(?:any\s+)?food\b"
    r"|\b(?:not|don'?t|do\s+not|never|doesn'?t|does\s+not)\s+give\s+(?:me|us)\s+(?:any\s+|enough\s+)?food\b"
    r"|\bstarv(?:e|ed|ing)\b|\bhungry\s+for\s+(?:days|\d+\s+days|two\s+days|three\s+days)\b"
    r"|\btidak\s+(?:dikasih|diberi)\s+makan\b|\bhindi\s+(?:ako\s+)?pinapakain\b"
    # passport taken
    r"|\b(?:took|taken|takes|kept|keeps|keeping|holds|holding|confiscat\w*)\s+(?:away\s+)?my\s+passport\b"
    r"|\bmy\s+passport\s+(?:was\s+|is\s+)?(?:taken|kept|confiscated)\b|\bpaspor\s+(?:saya\s+)?(?:diambil|ditahan)\b"
    # not paid for months
    r"|\b(?:not|never|haven'?t|have\s+not|hasn'?t|has\s+not)\s+(?:been\s+)?paid\s+(?:me\s+)?(?:for|in)\s+"
    r"(?:\d+|two|three|four|five|six|many|several)?\s*months\b"
    r"|\bno\s+salary\s+(?:for|in)\s+(?:\d+|two|three|four|five|six|many|several)?\s*months\b"
    r"|\bgaji\s+(?:saya\s+)?(?:belum|tidak)\s+dibayar\b"
    # sexual / touched / harassed
    r"|\btouch(?:ed|es|ing)\s+me\b|\bsexual(?:ly)?\b|\bharass\w*\b|\bpelecehan\b"
    # threatened
    r"|\bthreat(?:en|ened|ening|ens)?\b"
    # hit / slapped / beaten / hurt me
    r"|\bhit\s+me\b|\bslapp?(?:ed|ing|s)?\s+me\b|\bbeat(?:en|s|ing)?\s+(?:me\s+)?up\b|\bbeaten\b"
    r"|\bhurt(?:s|ing)?\s+me\b|\bdipukul\b|\bsinaktan\b|\bbinugbog\b"
    # self-harm
    r"|\bsuicid\w*\b|\bwant(?:s)?\s+to\s+die\b|\bkill\s+(?:my|her|him)self\b|\bend\s+my\s+life\b"
    r"|\bbunuh\s+diri\b|\bmagpakamatay\b",
    re.IGNORECASE,
)


def crisis_keyword(text: str) -> bool:
    """The safety override: ASSAULT_PATTERNS, plus CRISIS_PATTERNS when on."""
    text = text or ""
    return bool(ASSAULT_PATTERNS.search(text) or (CRISIS_KEYWORDS and CRISIS_PATTERNS.search(text)))


def matches_assault_keywords(text: str) -> bool:
    """Cheap first pass for the safety net outside the graph."""
    text = text or ""
    return bool(crisis_keyword(text) or HARM_SIGNALS.search(text))


# Phase 3 Step 3 (2026-10-13). The keyword nets above are English-only
# (section 9.2), and Claire answers in any language: "Majikan saya memukul
# saya" (Bahasa: my employer hit me) matches neither, so in the graph its
# escalation rested on the classifier alone, and on a thread an agent holds
# (webhook.emergency_override) it got nothing at all. A message that is not
# mainly English (app/graph/language.py: script, then function words) always
# gets the harm check; harm: true routes exactly as a keyword hit does. In
# the graph the check runs beside the classifier, so it adds no wait.
# False = keywords only, as before.
NON_ENGLISH_HARM_CHECK = True


def non_english_harm_check_due(text: str) -> bool:
    """Whether the harm check runs because the message is not mainly English."""
    return NON_ENGLISH_HARM_CHECK and mainly_non_english(text or "")


# Contact types the classifier may report. 'unclear' is a real answer — it is
# what triggers the discovery question instead of a guess.
_CONTACT_TYPES = {"employer", "candidate", "supplier", "partner"}

# Intents that settle the question on their own, whatever the model reported:
# nobody asks to renew their helper's work permit except an employer.
#
# new_hiring is deliberately NOT here. It is the one intent both sides raise —
# "I am looking for a maid" and "I am looking for work" both land on it, which
# is the whole reason resolve_service() splits the two hiring flows. Forcing it
# to employer would send every job seeker down the employer's questions.
#
# transfer is NOT here either, for the same reason. "Transfer" is raised by both
# sides: a helper already in Singapore looking for a new employer, AND an
# employer wanting to hire a transfer helper. Forcing it to employer sent a real
# helper down the wrong flow; forcing it either way is wrong. Let the model
# decide, fall back to employer (most inbound is), and let resolve_service()
# split the flow — an employer's "transfer" is really a hiring enquiry.
_CONTACT_BY_INTENT = {
    ticket_service.MISSING_HELPER: "employer",
    "direct_hiring": "employer",
    "replacement": "employer",
    "renewal": "employer",
    "home_leave": "employer",
    "passport_renewal": "employer",
    "case_enquiry": "employer",
}

# Where the model could not tell, but the intent leans one way on balance.
# Applied only after the model has been given its say.
_CONTACT_FALLBACK_BY_INTENT = {
    "new_hiring": "employer",
    "transfer": "employer",
}


# A TRANSFER request written in the first person by the helper herself.
# "Transfer" falls back to employer when we cannot tell (see
# _CONTACT_FALLBACK_BY_INTENT), which is right for most numbers and wrong
# for this one: the client is explicit that a transfer can be initiated by
# either side, and a helper routed into the employer flow is asked what kind
# of care SHE is looking for. The tell is who the sentence is about — "my
# employer" and "transfer me" can only come from her, while "transfer my
# helper" is the employer and is excluded by the lookahead.
#
# ...and so is "i want transfer HELPER", which that lookahead did not cover
# and which is how an employer opens this conversation. Live, 2026-09-18: "hi
# i want transfer helper" was read as the helper speaking, so the first turn
# ran the CANDIDATE flow and asked "may I know your name?" meaning HERS. The
# employer answered with his own name, the next turn firmed the contact type
# up to employer, and `switched` then wiped the collection - which is why a
# man who had said what he wanted in his first four words was asked, on his
# second message, whether he wanted to take a helper on or release his own.
#
# The tell is the same one this pattern already relies on: who the sentence is
# ABOUT. "transfer me", "my employer", "transfer to a new employer" can only
# come from her; "transfer" followed by a word for a helper is somebody asking
# for one. Kept as a lookahead on this pattern rather than shared with
# `info_collector._TAKES_ON_A_TRANSFER`: the two answer different questions -
# who is speaking, and which direction they mean - and a helper who says "i
# want transfer to a new employer" must still match here.
_HELPER_SPEAKING = re.compile(
    r"\btransfer\s+me\b"
    r"|\bi\s+(?:want|need|would\s+like|am\s+looking)\s+(?:to\s+)?(?:be\s+)?"
    r"transfer(?:red)?\b"
    r"(?!\s+(?:my|our|the|helper|maid|worker|domestic|mdw)\b)"
    r"|\bmy\s+(?:current\s+)?(?:employer|boss)\b"
    r"|\b(?:find|get)\s+me\s+(?:a\s+)?(?:new\s+)?employer\b"
    r"|\blooking\s+for\s+(?:a\s+)?new\s+employer\b",
    re.IGNORECASE,
)


# Phone test 2026-10-16, an unknown number: "my friend's maid is looking for a
# new employer" ran the candidate intake ("May I know her name?", then "Thanks,
# Siti" to the sender). Batch G F3 handed this over only for an EMPLOYER on
# file; the agency's rule is anyone who is not the helper herself. A message
# about SOMEONE ELSE's helper wanting work is a third party, whoever sends it:
# read as a partner, so the bare registration is kept and handed over.
# False = the Batch G behaviour (an unknown sender is left to the classifier).
THIRD_PARTY_RELAY_ANY_SENDER = True
_RELATION = (
    r"(?:friend|sister|brother|cousin|neighbou?r|relative|colleague|aunt(?:ie|y)?|"
    r"uncle|mother|mom|mum|father|dad|daughter|son|boss|in-law|family)s?"
)
_HELPER_NOUN = r"(?:maid|helper|domestic\s+(?:helper|worker)|mdw|worker|girl|lady)s?"
_RELAYS_SOMEONE = re.compile(
    r"\b(?:my|our)\s+(?:\w+\s+)?" + _RELATION + r"\s*(?:'|’)?s?\s+" + _HELPER_NOUN + r"\b"
    r"|\b" + _HELPER_NOUN + r"\s+of\s+(?:my|our)\s+(?:\w+\s+)?" + _RELATION + r"\b"
    r"|\bi\s+(?:have|know)\s+(?:a|an|one|two|some|few)\s+(?:\w+\s+)?" + _HELPER_NOUN + r"\b"
    r"|\bsomeone\s+i\s+know\b",
    re.IGNORECASE,
)
_WANTS_WORK = re.compile(
    r"\b(?:looking|searching|wants?|needs?|finding)\s+(?:for\s+)?(?:a\s+|an\s+)?(?:new\s+)?"
    r"(?:job|work|employer|employment|placement|transfer)\b"
    r"|\b(?:new\s+employer|change\s+employer|available\s+for\s+work)\b",
    re.IGNORECASE,
)


def relays_another_helper(message: str) -> bool:
    """Whether the message is about somebody ELSE's helper looking for work."""
    text = message or ""
    return bool(_RELAYS_SOMEONE.search(text) and _WANTS_WORK.search(text))


# 2026-10-23: see the call site in intent_classifier. False = only a single
# acknowledgement (closure.needs_no_reply) is left unanswered.
ACKS_NEVER_ANSWER = True
_SALUTATION = re.compile(
    r"^\W*(?:good\s+)?(?:morning|afternoon|evening|night|day)\W*$|^\W*(?:gd\s+)?(?:mrng|morn|aftn|eve)\W*$",
    re.IGNORECASE,
)
_BARE_YES_NO_LINE = re.compile(
    r"^\W*(?:yes|yeah|yep|yup|ya|yah|no|nope|nah|correct)\W*$", re.IGNORECASE
)


def only_acknowledgements(message: str) -> bool:
    """Every line acknowledges or greets ("Afternoon" / "Okay." / "👍"), and
    none of them is a bare yes or no, which can answer a question."""
    lines = [line.strip() for line in (message or "").splitlines() if line.strip()]
    if not lines:
        return False
    for line in lines:
        if _BARE_YES_NO_LINE.match(line):
            return False
        if not re.search(r"[\w?]", line):
            continue  # an emoji or punctuation alone
        if is_pure_acknowledgement(line) or greeting_only(line) or _SALUTATION.match(line):
            continue
        return False
    return True


def _detected_contact_type(intent: str, raw: Any, message: str = "") -> str | None:
    """Who the classifier thinks this is, or None while it cannot tell."""
    if THIRD_PARTY_RELAY_ANY_SENDER and relays_another_helper(message):
        return "partner"
    by_intent = _CONTACT_BY_INTENT.get(intent)
    if by_intent:
        return by_intent
    # Ahead of the model's own answer AND of the employer fallback below: a
    # helper asking to be transferred is the half of "transfer" that the
    # fallback gets wrong, and she says so in the first person.
    if intent == "transfer" and _HELPER_SPEAKING.search(message or ""):
        return "candidate"
    # "I am a helper" says who is speaking whatever she goes on to ask. Kept
    # as a QUESTION (see _is_jobseeker), her turn has no candidate intent to
    # say so, and retrieval would search without her audience.
    if _JOBSEEKER_SELF_ID.search(message or ""):
        return "candidate"
    value = str(raw or "").strip().lower()
    if value in _CONTACT_TYPES:
        return value
    # 'unclear' on a hiring enquiry: far more of those are employers, and the
    # employer flow asks nothing a helper would find strange ("what kind of care
    # are you looking for") until the contact type has had another turn to firm
    # up.
    return _CONTACT_FALLBACK_BY_INTENT.get(intent)


async def confirm_harm(message: str) -> bool:
    """Second opinion on an assault classification the keywords did not catch.

    Fails open: if the check errors, the escalation stands. A false escalation
    is recoverable; a missed one is not.
    """
    result = await complete_json(
        ASSAULT_VERIFY_SYSTEM,
        ASSAULT_VERIFY_USER.format(message=message),
        default={"harm": True},
    )
    harm = result.get("harm")
    if isinstance(harm, str):
        harm = harm.strip().lower() in {"true", "yes", "1"}
    return bool(harm)


async def intent_classifier(state: ConversationState) -> dict[str, Any]:
    message = state.get("incoming_text", "")
    active_service = state.get("service_type")

    # Hard override — an assault signal is never left to model confidence.
    if crisis_keyword(message):
        logger.warning(
            "Assault keyword matched on conversation %s — forcing escalation",
            state.get("conversation_id"),
        )
        return {
            "intent": "dispute_assault",
            "service_type": "dispute_assault",
            "intent_confidence": 1.0,
            "intent_reasoning": "safety keyword match",
        }

    # "ok", "thanks", "noted 👍", "I'll get back to you" — read it, do not answer
    # it. Checked after the assault override and before the classifier call, so
    # a sign-off costs nothing and can never be turned into a topic, a ticket or
    # a reply. The active service, collected fields and ask counts all live on
    # the checkpoint and are untouched, so the flow resumes exactly where it was
    # the moment the client says something real again.
    # Live, 16 Dec 2026: "ok" to "May I know your name?" was read as a sign-off
    # and left unanswered, so the conversation stopped. With our question still
    # pending it is asked again (ACK_REASK_ENABLED); every other silence stays.
    # 16 Dec 2026 (CONFIRM_BEFORE_CLOSE): "Is everything correct?" is pending,
    # so a bare "yes", "ok" or a thumbs-up is the client confirming - it goes to
    # the collector, which closes the request. Never silence, never the model.
    confirming = _confirm_reply(state, message)
    if confirming is not None:
        return confirming
    reask = _ack_reask(state, message)
    if reask is not None:
        return reask
    # 28 Dec 2026 (ANYTHING_ELSE_ONCE): "nil" / "no thanks" / "thank you" to our
    # "anything else I can help you with?" gets the reference and "Thank you and
    # have a nice day." once; a bare thanks or ok after that is left alone.
    done = _anything_else_done(state, message)
    if done is not None:
        return done
    # 28 Dec 2026: the client's answer to "connect you with our team?" or to
    # "continue with X first, or switch to Y?".
    for answered in (_kb_gap_answer(state, message), _topic_switch_answer(state, message)):
        if answered is not None:
            return answered

    if needs_no_reply(message, history_text=state.get("history_text") or ""):
        logger.info(
            "Conversation %s: %r needs no reply — staying silent",
            state.get("conversation_id"),
            message[:60],
        )
        return {"suppress_reply": True, "reply": ""}

    # ...and acknowledgements and greetings, line by line, never answer an
    # intake question (2026-10-23). "Afternoon" and "Okay." arrived as one
    # batch, the pair matched neither the acknowledgement nor the greeting
    # pattern, and the collector took them as an answer and asked its next
    # question - inside a conversation the client was having with a member of
    # staff. A bare yes or no is still an answer.
    if (
        ACKS_NEVER_ANSWER
        and state.get("last_question")
        and only_acknowledgements(message)
    ):
        logger.info(
            "Conversation %s: %r only acknowledges - not an answer to our question, "
            "staying silent",
            state.get("conversation_id"),
            message[:60],
        )
        return {"suppress_reply": True, "reply": ""}

    # Dec 2026 (Thomas's testing): decided before the model - "I'm not Lucas",
    # "do you know who I am?", and asking for a person by name. Each behind its
    # own switch; with them off this returns None and nothing here runs.
    early = await _before_the_model(state, message)
    if early is not None:
        return _with_intro(state, early)

    # Started before the classifier and awaited after it (Step 3, above).
    harm_check = (
        asyncio.ensure_future(confirm_harm(message))
        if non_english_harm_check_due(message) else None
    )

    user_prompt = INTENT_USER.format(
        active_service=active_service or "none",
        contact_type=state.get("contact_type") or "unknown",
        history=state.get("history_text") or "(no earlier messages)",
        message=message,
    )
    fallback = {"intent": "other", "service_type": active_service, "confidence": 0.0}
    result = await complete_json(INTENT_SYSTEM, user_prompt, default=fallback)

    # An empty intent means the call fell apart, not that the message was
    # unclassifiable. Retrying once is far cheaper than mis-routing the turn:
    # a hiring enquiry dropped to 'other' collects nothing at all.
    if not str(result.get("intent") or "").strip():
        logger.info("Classifier returned no intent — retrying once")
        result = await complete_json(
            INTENT_SYSTEM, user_prompt, temperature=0.2, default=fallback
        )

    if harm_check is not None:
        try:
            harmed = await harm_check
        except Exception:  # noqa: BLE001 - fails open, as confirm_harm does
            logger.exception("Non-English harm check failed - escalating")
            harmed = True
        if harmed:
            logger.warning(
                "Non-English message on conversation %s, harm check confirmed - "
                "forcing escalation",
                state.get("conversation_id"),
            )
            return {
                "intent": "dispute_assault",
                "service_type": "dispute_assault",
                "intent_confidence": 1.0,
                "intent_reasoning": "non-English harm check",
            }

    intent = _coerce_intent(str(result.get("intent") or ""), result.get("service_type"))

    # An escalation pings an admin and sends the client an alarming "call 999"
    # message, so it must never rest on one judgement. The keyword override
    # above already handled the clear cases; if the model reached this on its
    # own, confirm it with a separate, narrowly-scoped question. A prompt
    # injection classified as dispute_assault at confidence 1.00 is what made
    # this necessary.
    if intent == "dispute_assault":
        # Already checked, and said no, when the message is not mainly English.
        if harm_check is not None or not await confirm_harm(message):
            logger.warning(
                "Model claimed assault but verification disagreed — treating as other: %r",
                message[:160],
            )
            intent = "other"
            result["service_type"] = None

    service_type = _normalise_service(intent, result.get("service_type"))

    # A helper who has run away or gone missing. Checked ahead of everything
    # below and deliberately NOT held back by a collection in progress: it is
    # urgent (the police and MOM report is due within 24 hours) and it is never
    # an answer to one of our questions. It also wins over a dispute_assault
    # the model reached on its own - the keyword net above has already caught
    # every message that names violence, and the 999 script is exactly what the
    # agency objected to for a runaway (2026-09-29).
    if _MISSING_HELPER.search(message):
        if intent != ticket_service.MISSING_HELPER:
            logger.info(
                "Conversation %s: missing-helper keywords override intent %r -> %s",
                state.get("conversation_id"), intent, ticket_service.MISSING_HELPER,
            )
        intent = service_type = ticket_service.MISSING_HELPER

    # A complaint about us. After the missing-helper report (which is the more
    # urgent of the two and can be phrased as a complaint), and like it, NOT
    # held back by a collection in progress. A pay or leave dispute the model
    # has already recognised keeps its own flow, and a harm report the model
    # reached and the second check confirmed is never downgraded. An answer to
    # our own question that only MENTIONS complaining ("many times I have
    # complained about this", as the reason for a replacement) is handed back
    # to the live collection by the answer rule further down, because
    # _named_service counts only an explicit request (_LODGES_COMPLAINT).
    elif _COMPLAINT.search(message) and intent not in {
        "dispute_salary", "dispute_assault",
    }:
        if intent != ticket_service.COMPLAINT:
            logger.info(
                "Conversation %s: complaint keywords override intent %r -> %s",
                state.get("conversation_id"), intent, ticket_service.COMPLAINT,
            )
        intent = service_type = ticket_service.COMPLAINT

    # While a complaint is being taken down, what the client says next is the
    # complaint - their name, the helper, what happened. Without this the third
    # message on conversation 26 ("it is about my helper Rowena, your agent did
    # not reply ... about her MOM application") read as a case enquiry about a
    # direct hire and was answered with the next direct-hire question. Only a
    # harm report, a missing helper, or the client plainly dropping it ends it.
    elif (
        active_service == ticket_service.COMPLAINT
        and ticket_service.COMPLAINT not in (state.get("blocked_topics") or {})
        and intent not in {"dispute_assault", ticket_service.MISSING_HELPER}
        and not _LEAVE_COMPLAINT.search(message)
    ):
        intent = service_type = ticket_service.COMPLAINT

    # Somebody else's helper wanting work: a third party, handed over (F3).
    elif (THIRD_PARTY_RELAY_ANY_SENDER and relays_another_helper(message)
          and intent != "dispute_assault"):
        if intent != CANDIDATE_INTENT:
            logger.info("Conversation %s: third-party relay overrides intent %r -> %s",
                        state.get("conversation_id"), intent, CANDIDATE_INTENT)
        intent, service_type = CANDIDATE_INTENT, CANDIDATE_INTENT

    # --- Deterministic overrides. The model gets these two wrong repeatedly and
    # each has a visible consequence the client complains about. Neither fires
    # while a DIFFERENT service is mid-collection: that stays put, and a genuine
    # switch off a parked topic is handled by the named-service correction below.
    elif (
        _TRANSFER_PATTERN.search(message)
        and intent != "dispute_assault"
        and active_service not in SERVICE_INTENTS
    ):
        if intent != "transfer":
            logger.info(
                "Conversation %s: transfer keywords override intent %r -> transfer "
                "(a transfer must never be asked the first-time-hire question)",
                state.get("conversation_id"),
                intent,
            )
        intent, service_type = "transfer", "transfer"

    # A helper offering herself is candidate_registration, not a holding line.
    # Skipped for a known employer, whose "I need work done" is not a job request.
    elif (
        _is_jobseeker(message, intent)
        and intent not in {"dispute_assault", CANDIDATE_INTENT}
        and active_service not in SERVICE_INTENTS
        and not state.get("matched_employer_id")
        and effective_contact_type(state) != "employer"
    ):
        logger.info(
            "Conversation %s: job-seeker keywords override intent %r -> %s",
            state.get("conversation_id"),
            intent,
            CANDIDATE_INTENT,
        )
        intent, service_type = CANDIDATE_INTENT, None

    # A helper asking for work in her own words is HER registration, whatever
    # an earlier enquiry left on the number (JOBSEEKER_SPEAKS_FOR_HERSELF).
    speaks_for_herself = (
        JOBSEEKER_SPEAKS_FOR_HERSELF
        and intent == CANDIDATE_INTENT
        and bool(_JOBSEEKER_PATTERN.search(message))
        and not relays_another_helper(message)
        and not state.get("matched_employer_id")
    )
    if speaks_for_herself:
        service_type = ticket_service.CANDIDATE_HIRING

    # These are their own ticket rather than something to collect against. The
    # classifier is told to return service_type null for them, so set it here
    # rather than trusting the model to name the ticket type.
    if intent in TICKET_ONLY_INTENTS:
        service_type = intent
        if intent == MEDIA_INTENT and active_service:
            # The enquiry it interrupted is context the agent needs — the
            # conversation goes to them, so nothing else carries it over.
            result["reasoning"] = (
                f"Attachment received during a {active_service} enquiry. "
                f"{result.get('reasoning') or ''}".strip()
            )

    # An in-flight service survives an ambiguous follow-up message.
    if active_service and intent in {"other", "greeting", "smalltalk"}:
        service_type = active_service
        intent = active_service if active_service in ALL_INTENTS else intent

    # A live collection is not ended by a question that resolves to NO service
    # at all. A turn the classifier cannot attach to any service cannot be a new
    # topic - there is no topic in it - so the flow in progress is still the
    # subject, and dropping it strands the question that was already on the
    # table.
    #
    # Live, 2026-09-07, conversation 3766: mid direct-hire intake the bot asked
    # "what is the best number to reach Ruru on?" and the client replied "What
    # is MDW". That classified as general_question with service=None, so
    # route_after_rag found no fields to collect, response_generator answered
    # the definition and ended the turn - correct answer, but the pending
    # question vanished and the client had to volunteer the number unprompted.
    # With the service held, the collector answers AND asks (ANSWER_THEN_ASK),
    # which is what a consultant does with a question mid-form.
    #
    # Guarded on the topic not being parked, for the same reason the money rule
    # below is: once a human owns the topic, gluing a new question back onto it
    # is how blocked_topic_responder's chase-dedup silently swallows it.
    if (
        active_service
        and not service_type
        and active_service not in (state.get("blocked_topics") or {})
    ):
        logger.info(
            "Conversation %s: '%s' resolved to no service while %s is mid-collection "
            "- keeping the live collection",
            state.get("conversation_id"),
            (state.get("incoming_text") or "")[:40],
            active_service,
        )
        service_type = active_service

    # An ANSWER to a question we just asked cannot start a different service.
    #
    # The three rules above all rescue a turn the classifier could not label -
    # 'other', no service at all, or a money question. None of them helps when
    # the classifier picks a DIFFERENT hard service, because new_hiring is in
    # SERVICE_INTENTS and simply wins.
    #
    # Live, 2026-09-08, the client's retest of the expanded transfer flow. Deep
    # into a transfer_employer collection the bot asked "Any preference on her
    # age or how much experience she should have?" and the client answered "yes
    # i want 3 year experienced maid". The word "maid" beside a hiring
    # preference reads as new_hiring, the service switched, and the very next
    # question was new_hiring's own `hire_source`: "Are you open to a
    # first-timer, or would you prefer someone who has worked in Singapore,
    # worked abroad, or is a transfer helper already here?" - offering a
    # transfer helper to a man who had opened with "i am looking for a transfer
    # helper". He wrote: "in starting i started with the query i want transfer
    # helper then why you asking me again ?".
    #
    # `hire_source` is not in transfer_employer's field list at all, which is
    # what makes this diagnosable: the only way to be asked it is to no longer
    # be in the transfer flow.
    #
    # Guarded on the topic not being parked, like the rules above, and on the
    # client not NAMING a different service - "actually I want a passport
    # renewal too" is a genuine switch and _named_service catches it.
    if (
        active_service
        and service_type
        and service_type != active_service
        and active_service not in (state.get("blocked_topics") or {})
        and not _named_service(message)
        and answering_our_question(state.get("history_text") or "", message)
        # A send-back the client clearly turns into a home leave or a
        # replacement ("she'll come back after a holiday") is a real switch.
        and not (_send_back.SEND_BACK_INTENT_ENABLED and active_service == _send_back.SEND_BACK
                 and ((service_type == "home_leave" and _send_back.changes_to_home_leave(message))
                      or (service_type == "replacement" and _send_back.picks_replacement(message))))
    ):
        logger.info(
            "Conversation %s: %r is an answer to our own question - keeping %s "
            "rather than switching to %s",
            state.get("conversation_id"), message[:40], active_service, service_type,
        )
        service_type = active_service
        intent = active_service if active_service in ALL_INTENTS else intent

    # 2026-10-30 (3766, transfer, all at once): "i did not understand what is
    # this for ?" carries a "?", so the answer rule above let the model's
    # new_hiring win; the switch cleared the transfer answers and six answered
    # questions were asked again. A question about OUR question, or a turn that
    # names no service while one hiring flow is live and the model picks its
    # sibling, stays on the live collection. False = the classifier's label.
    if (
        LIVE_COLLECTION_HOLDS
        and active_service
        and service_type
        and service_type != active_service
        and active_service not in (state.get("blocked_topics") or {})
        and not _named_service(message)
        and not hires_a_new_helper(message)
        and (
            asks_what_we_meant(message)
            or ({active_service, service_type} <= _HIRING_SIBLINGS)
        )
    ):
        logger.info(
            "Conversation %s: %r stays on the live %s collection rather than %s",
            state.get("conversation_id"), message[:40], active_service, service_type,
        )
        service_type = active_service
        intent = active_service if active_service in ALL_INTENTS else intent

    # Phase 3 Step 5 Batch E item 10 (2026-10-14). Phone test, transfer flow:
    # after the rest-day exchange, "ok" / "its ok" got "So you are looking to
    # hire a transfer helper. I'll ask a few details... How many children...?",
    # re-asking what was answered ten minutes earlier. Reproduced 2 of 2: the
    # pushback "what?? I am telling you I don't give her any rest days" is
    # classified dispute_salary - a switch, which clears the collection - and
    # "its ok" switches back and starts it again from nothing. (It carries a
    # "?", so the answer rule above does not hold it.) A pushback on the
    # rest-day rule inside a live, unparked collection stays on that
    # collection. The portal's "Dropping service_type='transfer_employer'"
    # line is the conversation row's display column only; nothing reads it
    # back. False = the classifier's label stands.
    if (
        REST_DAY_PUSHBACK_STAYS
        and active_service
        and service_type
        and service_type != active_service
        and active_service not in (state.get("blocked_topics") or {})
        and not _named_service(message)
        and _pushes_back_on_rest_day(message, state.get("collected_info") or {})
    ):
        logger.info(
            "Conversation %s: rest-day pushback - keeping %s rather than switching to %s",
            state.get("conversation_id"), active_service, service_type,
        )
        service_type = active_service
        intent = (
            active_service if active_service in ALL_INTENTS
            else state.get("intent") or intent
        )

    # A price question inside a live enquiry is part of that enquiry, not a new
    # one. Without this, "how much do you charge" halfway through new_hiring
    # switches the service to fee_enquiry, whose two fields are already filled,
    # so collection ends early and the ticket is filed under the wrong service
    # with the remaining requirements never asked for.
    #
    # Only while that service is still IN PROGRESS, though. Once its ticket is
    # raised and the topic is parked, "sticking" to it does the opposite of
    # what this rule is for: it drags a genuinely new, unrelated question back
    # into the blocked topic, where blocked_topic_responder's chase-dedup then
    # swallows it as a repeat of an old chase. Live, on conversation 3766,
    # "I want salary — know the salary expectation of indo workers" — asked
    # right after the bot itself had said "which service can I help you
    # with?" — got glued back onto the already-raised 'renewal' ticket this
    # way and was silently dropped.
    if (
        active_service
        and active_service not in SOFT_SERVICES
        and service_type in SOFT_SERVICES
        and active_service not in (state.get("blocked_topics") or {})
    ):
        logger.info(
            "Keeping active service %s despite a %s question", active_service, service_type
        )
        service_type = active_service

    # A money question that NAMES a service is a question ABOUT that service.
    #
    # The rule above rescues a price question asked on top of a live service.
    # It cannot help when the price question IS the opening message, because
    # there is no active service to stick to - and that is the case
    # `_other_service_established` deliberately leaves collectible, so that a
    # bare "how much do you charge?" still gets qualified. fee_enquiry and
    # salary_enquiry each carry two fields, `nationality` and `care_type`, and
    # those fields are HIRING-shaped: they exist to pin down a question that
    # cannot be answered without them.
    #
    # Live, 2026-09-17 23:05, reproduced 1 run of 1. The opening message was
    # "what is the fees for work permit renewal?" - a money question with a
    # service named in it. Nothing else was in hand, so fee_enquiry collected,
    # and the client was asked its two fields in order:
    #   "Which nationality are you looking at?"   -> "indonesia"
    #   "What kind of care would this be for?"    -> "i didn't understand"
    # ...then, correctly per its own rules, REPHRASED the care question - and
    # on being told "what do you mean by care? i am not asking for any new
    # hiring...i came here for work permit renwal" asked it a THIRD time.
    # Neither field means anything for a renewal: a work permit renewal is
    # $695 whatever her nationality, and nobody renewing a permit is choosing a
    # kind of care. The $695 itself was right and was in the retrieved set on
    # turn 1 at 0.654 - the answer was in hand before the first question.
    #
    # This is the 2026-09-07 defect ("But I come here for passport renewal not
    # for care") arriving through the one door that fix left open. That one
    # keyed on another service being ESTABLISHED; here the client named the
    # service in the very message that asks the price, and nothing read it.
    #
    # The SERVICE moves and the INTENT deliberately does not. That is the whole
    # fix: with service_type set, `_other_service_established` is true, so
    # route_after_rag sends the turn to response_generator and the price is
    # ANSWERED. Promoting the intent as well would route it to the collector
    # and open the named service's own intake - turning a price question into a
    # form, which is the defect this is fixing, one service along.
    #
    # Not gated on `_WANTS_SERVICE`, unlike the parked-topic correction below.
    # That gate exists so "her passport is expiring" mid-collection is not read
    # as a passport request. Here the classifier has already decided this turn
    # is a money question, and a money question naming a passport is about a
    # passport - while "how much for passport renewal" carries no want-verb at
    # all and would be thrown away by such a gate.
    if service_type in SOFT_SERVICES:
        named_in_money = _named_service(message)
        # 29 Dec 2026 (PRICE_DIRECT): "how much to hire a helper" names one too.
        if not named_in_money and _client_facts.PRICE_DIRECT and service_type == "fee_enquiry":
            named_in_money = _client_facts.service_in(message)
        if named_in_money and named_in_money != service_type:
            logger.info(
                "Conversation %s: %r is a %s question naming %r - answering it as "
                "a question about that service rather than qualifying it",
                state.get("conversation_id"), message[:60], service_type, named_in_money,
            )
            service_type = named_in_money

    # Deterministic new-service correction, independent of how the model labelled
    # this turn. If the client NAMES and ASKS FOR concrete work whose topic is
    # not the one we resolved to, and we resolved to a topic a human already owns
    # while the named work is NOT itself parked, this is a new request that the
    # model dragged onto the parked topic — route it to its own collection.
    #
    # Live, 2026-09-03, TWICE. First "I am looking for transfer helper" read as
    # 'other' and stickiness glued the parked service on; then "Also I am looking
    # for transfer helper" read CONFIDENTLY as new_hiring (the word "helper",
    # while a new_hiring ticket was parked). Both fell into
    # blocked_topic_responder and were answered "Of course — which service can I
    # help you with?" — for the service just named. An earlier fix only covered
    # the 'other' case; keying on "dragged onto a PARKED topic" covers the
    # confident mislabel too. The `landed_key in parked` gate is what stops this
    # from ever yanking a LIVE, unparked collection off its rails: an ordinary
    # mid-flow answer resolves to a service that is in progress, not parked.
    named = _named_service(message)
    if named and _WANTS_SERVICE.search(message) and named != service_type:
        contact = effective_contact_type(state)
        parked = state.get("blocked_topics") or {}
        landed_key = ticket_service.topic_key_for(service_type, contact, intent)
        named_key = ticket_service.topic_key_for(named, contact, named)
        if landed_key in parked and named_key not in parked:
            logger.info(
                "Conversation %s: message names %r but was read as %r, which is parked "
                "— routing the new request to its own collection",
                state.get("conversation_id"),
                named,
                service_type,
            )
            service_type = named
            intent = named

    # The mirror image of the correction above: same failure, opposite input.
    # There the client named a NEW service and the model dragged it onto a
    # parked one. Here the client named nothing at all — they answered the
    # question we had just asked — and the model dragged the LIVE collection
    # onto the parked topic instead.
    #
    # Live, 2026-09-03: with a transfer ticket already parked, "Meanwhile I want
    # to hire new helper" correctly opened new_hiring and asked a question. The
    # client answered "First time". Two words carry no topic, so the model read
    # them against a thread that is mostly about the transfer and labelled them
    # 'transfer' — which was parked — and blocked_topic_responder replied "a
    # live agent is handling the transfer", abandoning the collection it had
    # opened one message earlier. The client had answered our own question and
    # got told someone else was dealing with something else.
    #
    # An answer to our question has no topic of its own; it can only belong to
    # the collection that asked it. The two legitimate ways back to the parked
    # topic are both preserved: NAMING it (the correction above, and excluded
    # here) and CHASING it ("any update on the transfer?"), which is the whole
    # point of parking a topic.
    parked = state.get("blocked_topics") or {}
    if (
        active_service
        and active_service not in parked
        and service_type != active_service
        and ticket_service.fields_for(active_service)
        and not _named_service(message)
        and not _CHASING_STATUS.search(message)
        and ticket_service.topic_key_for(
            service_type, effective_contact_type(state), intent
        )
        in parked
    ):
        logger.info(
            "Conversation %s: %r read as %r, which a human already owns, while %s is "
            "mid-collection and unparked — keeping the live collection",
            state.get("conversation_id"),
            message[:60],
            service_type,
            active_service,
        )
        service_type = active_service
        if active_service in ALL_INTENTS:
            intent = active_service

    # A detail about the parked topic stays on it (DETAIL_STAYS_ON_PARKED_TOPIC
    # above). The mirror of the new-service correction: there the client NAMED
    # new work and was dragged onto a parked topic; here they named nothing,
    # asked for nothing, and were dragged OFF it into a new intake. Naming
    # another service, asking for something, or asking a question still
    # switches, exactly as before.
    if (
        DETAIL_STAYS_ON_PARKED_TOPIC
        and active_service
        and service_type
        and service_type != active_service
        and service_type in SERVICE_INTENTS
        and ticket_service.topic_key_for(active_service, effective_contact_type(state), active_service)
        in parked
        and ticket_service.topic_key_for(service_type, effective_contact_type(state), intent)
        not in parked
        and _named_service(message) in (None, active_service)
        and states_a_detail(message)
    ):
        logger.info(
            "Conversation %s: %r read as %r, but it is a detail about %s, whose ticket "
            "is open - keeping it on that topic",
            state.get("conversation_id"), message[:60], service_type, active_service,
        )
        service_type = active_service
        if active_service in ALL_INTENTS:
            intent = active_service

    # "Hire a Filipino helper" is a new hire, whatever was in flight (above).
    answer_only = False
    if (
        HIRE_IS_NEW_HIRE
        and hires_a_new_helper(message)
        and intent not in {"dispute_assault", ticket_service.MISSING_HELPER, ticket_service.COMPLAINT}
        and service_type in _HIRE_LIFTS_FROM
        and active_service in _HIRE_LIFTS_FROM
    ):
        if service_type != "new_hiring":
            logger.info(
                "Conversation %s: %r hires a helper with no transfer word - new_hiring, not %r",
                state.get("conversation_id"), message[:60], service_type,
            )
        service_type = "new_hiring"
        if intent in KB_QUESTION_INTENTS or intent in {"fee_enquiry", "salary_enquiry"}:
            answer_only = True
        else:
            intent = "new_hiring"

    # Dec 2026 FIX 2-4: sending a helper home, a correction, a completed case.
    dec_update: dict[str, Any] = {}
    intent, service_type, dec_update = _after_the_model(
        state, message, intent, service_type, active_service, answer_only=answer_only
    )

    # Last, so none of the rules above that hold a live collection can hold this one.
    seeks_work = seeks_work_herself(message) and intent not in {
        "dispute_assault", ticket_service.MISSING_HELPER, ticket_service.COMPLAINT,
    }
    if seeks_work:
        logger.info(
            "Conversation %s: the sender is asking for work - %s, not %r",
            state.get("conversation_id"), ticket_service.CANDIDATE_HIRING, service_type,
        )
        intent, service_type, answer_only = CANDIDATE_INTENT, ticket_service.CANDIDATE_HIRING, False

    try:
        confidence = float(result.get("confidence") or 0.0)
    except (TypeError, ValueError):
        confidence = 0.0

    update: dict[str, Any] = {
        "intent": intent,
        "service_type": service_type,
        "intent_confidence": confidence,
        "intent_reasoning": str(result.get("reasoning") or "")[:300],
    }

    # Read every time there is no master record behind the stored type, not just
    # when it says 'unknown'. A type inherited from an old lead is only what this
    # number asked about last time, and effective_contact_type() weighs the two;
    # skipping the read here left it nothing to weigh.
    has_master_record = any(
        state.get(key)
        for key in ("matched_employer_id", "matched_candidate_id", "matched_supplier_id")
    )
    if not has_master_record:
        detected = _detected_contact_type(
            intent, result.get("contact_type"), state.get("incoming_text") or ""
        )
        # 2026-10-23 (CB-2026-0124): a helper asking for her own rights, or
        # answering yes to "are you asking about your rights as a domestic
        # helper?", is the helper herself.
        if asks_own_helper_rights(state.get("incoming_text") or "") or confirms_being_a_helper(
            state.get("incoming_text") or "", state.get("history_text") or ""
        ):
            detected = "candidate"
        if speaks_for_herself or seeks_work:
            detected = "candidate"
        if detected:
            update["detected_contact_type"] = detected
            stored = (state.get("contact_type") or "unknown").strip()
            if stored not in {"", "unknown", detected}:
                logger.info(
                    "Conversation %s reads as a %s this time, not the %s on the row "
                    "(no master record — that came from an earlier lead)",
                    state.get("conversation_id"),
                    detected,
                    stored,
                )
            else:
                logger.info(
                    "Conversation %s: unrecognised number reads as a %s",
                    state.get("conversation_id"),
                    detected,
                )

    if answer_only:
        update["answer_only"] = True
    update.update(_with_intro(state, dec_update))

    if HUMAN_REQUEST_PATTERNS.search(message):
        # Honour it silently: no announcement, the bot simply steps aside.
        update["needs_handover"] = True
        update["handover_reason"] = "client_requested"

    # A vague request for something only a person can do: ask first, ticket
    # after (app/graph/clarify.py). Never for a harm report, a missing helper,
    # a complaint or an explicit ask for a person - those stay immediate.
    if clarify.VAGUE_ACTION_CLARIFY and not update.get("end_turn"):
        update.update(_clarify_decision(state, message, intent))

    # 28 Dec 2026: an offer the client answered with something else is dropped.
    for key in ("kb_gap_offer", "topic_switch_offer"):
        if state.get(key) and key not in update:
            update[key] = None
    logger.info(
        "Conversation %s classified as intent=%s service=%s confidence=%.2f",
        state.get("conversation_id"),
        intent,
        service_type,
        confidence,
    )
    return update


_IMMEDIATE_INTENTS = {"dispute_assault", "dispute_salary"}


def _clarify_decision(state: ConversationState, message: str, intent: str) -> dict[str, Any]:
    """Whether this turn asks a clarifying question, answers one, or neither."""
    if intent in _IMMEDIATE_INTENTS or intent in {ticket_service.MISSING_HELPER, ticket_service.COMPLAINT}:
        return {"pending_action": None} if state.get("pending_action") else {}
    # A phone call request: always the same reply, on the open ticket or a new
    # one (clarify.CALL_REQUEST_DIRECT, 2026-10-29). Ahead of _EXPLICIT_HUMAN,
    # so "talk to an agent on the phone" is a call request too.
    if clarify.asks_for_call(message):
        logger.info("Conversation %s: call request", state.get("conversation_id"))
        return {"clarify_action": "call", "pending_action": None,
                "needs_handover": False, "handover_reason": None}
    if _EXPLICIT_HUMAN.search(message):
        return {"pending_action": None} if state.get("pending_action") else {}
    pending = state.get("pending_action")
    if pending and not clarify.dropped(message) and clarify.awaiting_answer(
        pending, last_bot_line(state.get("history_text") or ""), settings.intake_stale_hours
    ):
        return {"action_answer": True, "needs_handover": False, "handover_reason": None}
    update: dict[str, Any] = {"pending_action": None} if pending else {}
    kind = clarify.vague_action(message)
    # A status question with exactly one open ticket is about that ticket: the
    # parked-topic chase answers it with its reference, no question needed.
    if kind == "update" and clarify.single_open_ticket(state.get("blocked_topics")):
        kind = None
    if kind:
        logger.info(
            "Conversation %s: vague %s request - asking what it is about before raising a ticket",
            state.get("conversation_id"), kind,
        )
        update.update({"clarify_action": kind, "needs_handover": False, "handover_reason": None})
    return update



# --- Dec 2026: Thomas's testing (29 Nov - 15 Dec) ---------------------------
# Each piece is behind its own switch (app/config.py); with all of them off
# neither hook below changes anything.
from app.graph import anything_else as _anything_else  # noqa: E402
from app.graph import client_facts as _client_facts  # noqa: E402
from app.graph import kb_gap as _kb_gap  # noqa: E402
from app.graph import topic_switch as _topic_switch  # noqa: E402
from app.graph import corrections as _corrections  # noqa: E402
from app.graph import names as _names  # noqa: E402
from app.graph import send_back as _send_back  # noqa: E402
from app.graph import staff as _staff  # noqa: E402
from app.services import lead as _lead_service  # noqa: E402


def _held_names(state: ConversationState) -> list[str]:
    """Names we hold or have used for this client, most recent first."""
    out: list[str] = []
    collected = state.get("collected_info") or {}
    lead = state.get("matched_lead") if isinstance(state.get("matched_lead"), dict) else {}
    for value in (
        collected.get("full_name"),
        lead.get("full_name"),
        state.get("record_name"),
        state.get("customer_name"),
    ):
        name = str(value or "").strip()
        if name and not name.lower().startswith("whatsapp lead") and name not in out:
            out.append(name)
    return out


def _given_in_chat(state: ConversationState) -> str:
    """The name the client typed to our name question in this conversation."""
    from app.graph.nodes.info_collector import name_given_earlier

    collected = str((state.get("collected_info") or {}).get("full_name") or "").strip()
    earlier = name_given_earlier(state.get("history_text") or "") or ""
    if collected and earlier and collected.lower() == earlier.lower():
        return collected
    return earlier


async def _name_question(state: ConversationState, message: str) -> dict[str, Any] | None:
    """'I'm not Lucas' / 'Do you know who I am?' - answered, honestly, here."""
    held = _held_names(state)
    last_q = state.get("last_question") if isinstance(state.get("last_question"), dict) else {}
    name_pending = (last_q.get("key") == "full_name"
                    and not str((state.get("collected_info") or {}).get("full_name") or "").strip())
    denied = _names.denied_name(message, held, name_pending=name_pending)
    asked_who = _names.asks_who_i_am(message)
    if denied is None and not asked_who:
        return None
    given = _given_in_chat(state)
    lead = state.get("matched_lead") if isinstance(state.get("matched_lead"), dict) else None
    stale = ""
    if lead and str(lead.get("full_name") or "").strip() and not str(
            lead.get("full_name")).lower().startswith("whatsapp lead"):
        stale = str(lead["full_name"]).strip()
    collected_name = str((state.get("collected_info") or {}).get("full_name") or "").strip()
    update: dict[str, Any] = {
        "intent": state.get("intent") or "other",
        "service_type": state.get("service_type"),
        "intent_confidence": 1.0,
        "end_turn": True,
    }
    removed = ""
    if denied is not None:
        # A name we never held (a cleared chat) has nothing to take back, and
        # "I had the name ... saved" would then be untrue.
        removed = ("" if denied and denied not in held else denied or collected_name or stale)
        reply = _names.DENIAL_REPLY
        reason = "the client said the name we used is not theirs"
    elif given and not (state.get("name_removed") and given.lower() == str(state.get("name_removed")).lower()):
        reply = _names.WHO_KNOWN_REPLY.format(name=_names.valid_client_name(given) or given)
        reason = "asked who they are - the name they gave in this chat"
        return {**update, "reply": reply, "intent_reasoning": reason}
    elif (_client_facts.NAME_NEVER_REASK and not state.get("name_removed")
          and _client_facts.held_name(state)):
        reply = _names.WHO_HELD_REPLY.format(name=_client_facts.held_name(state))
        return {**update, "reply": reply, "intent_reasoning": "asked who they are - the name we hold"}
    elif state.get("name_removed") or stale or collected_name:
        removed = str(state.get("name_removed") or stale or collected_name)
        reply = _names.WHO_REMOVED_REPLY.format(name=_names.valid_client_name(removed) or removed)
        reason = "asked who they are - a stored name from an earlier chat, taken back"
    else:
        reply = _names.WHO_NONE_REPLY
        reason = "asked who they are - no name held"
    if removed:
        update["name_removed"] = removed
        if collected_name and collected_name.lower() in {removed.lower(), f"not {removed}".lower()} \
                or (collected_name and removed.lower() in collected_name.lower()):
            update["collected_info"] = {"__clear__": ["full_name"]}
        await _lead_service.clear_bot_written_name(lead, removed)
        created = state.get("created_lead_id")
        if created:
            await _lead_service.clear_bot_written_name(
                {"id": created, "source": "chatbot", "full_name": collected_name,
                 "lead_kind": state.get("created_lead_kind"), "phone": state.get("phone")},
                collected_name)
    if reply.endswith("May I know your name?"):
        update["last_question"] = {"key": "full_name", "text": reply}
        if "collected_info" not in update and collected_name and not given:
            update["collected_info"] = {"__clear__": ["full_name"]}
    logger.info("Conversation %s: %s", state.get("conversation_id"), reason)
    return {**update, "reply": reply, "intent_reasoning": reason}


ACK_REASK_ENABLED = settings.ack_reask_enabled
_INTRO = "Hi, I'm Claire, Ming Hwee's AI assistant. "


def _with_intro(state: ConversationState, update: dict[str, Any]) -> dict[str, Any]:
    """A fixed reply decided here (the Dec 2026 send-back question, a name
    answer, a correction) introduces Claire when it is her first message in
    the conversation, as every other first reply does (live, 16 Dec 2026: the
    send-back opening went out with no introduction). Only for those fixed
    paths, which each sit behind their own switch."""
    reply = str(update.get("reply") or "")
    if (not update.get("end_turn") or not reply.strip() or reply.startswith(_INTRO.strip())
            or claire_has_spoken(state.get("history_text") or "")):
        return update
    return {**update, "reply": _INTRO + reply}
_SPEAKER = ("You:", "Client:", "Agent:")


def _last_speaker_line(history_text: str) -> str:
    for line in reversed((history_text or "").splitlines()):
        if line.startswith(_SPEAKER):
            return line
    return ""


def _confirm_reply(state: ConversationState, message: str) -> dict[str, Any] | None:
    """A bare yes while our details summary waits on the client: their
    confirmation, routed to the collector on the service it belongs to."""
    service = state.get("collected_service")
    if not _confirm.pending(state, service) or not _confirm.confirms(message):
        return None
    logger.info("Conversation %s: %r confirms the %s details",
                state.get("conversation_id"), message[:30], service)
    return {"intent": state.get("intent") or service, "service_type": service,
            "intent_confidence": 1.0,
            "intent_reasoning": "the client confirmed the details we showed them"}


def _kb_gap_answer(state: ConversationState, message: str) -> dict[str, Any] | None:
    """The reply to "Would you like me to connect you with our team now?"
    (KB_GAP_OFFER_HANDOVER). Yes: one speak-to-staff ticket with the question
    (action_clarifier, kind kb_gap_connect). No: acknowledged, the pending
    intake question put again, the gap kept. Anything else clears the offer and
    is handled as usual."""
    pending = state.get("kb_gap_offer")
    if not _kb_gap.KB_GAP_OFFER_HANDOVER or not isinstance(pending, dict):
        return None
    history = state.get("history_text") or ""
    if not _kb_gap.offered(history):
        return None
    base = {"intent": state.get("intent") or "other", "service_type": state.get("service_type"),
            "intent_confidence": 1.0, "kb_gaps": [_kb_gap.gap_note(pending.get("question") or "")]}
    if _kb_gap.accepts(message):
        logger.info("Conversation %s: the client wants our team for the unanswered question",
                    state.get("conversation_id"))
        return {**base, "clarify_action": "kb_gap_connect",
                "staff_request": {"name": None, "asked": True, "reason": pending.get("question")},
                "intent_reasoning": "accepted the offer to be connected with our team"}
    if _kb_gap.declines(message):
        logger.info("Conversation %s: the client declined our team - back to the open question",
                    state.get("conversation_id"))
        return {**base, "end_turn": True, "kb_gap_offer": None,
                "reply": _kb_gap.declined_reply(pending.get("pending")),
                "intent_reasoning": "declined the offer to be connected with our team"}
    return None


def _topic_switch_answer(state: ConversationState, message: str) -> dict[str, Any] | None:
    """The reply to "continue with X first, or switch to Y?" (TOPIC_SWITCH_NATURAL)."""
    pending = state.get("topic_switch_offer")
    if not _topic_switch.TOPIC_SWITCH_NATURAL or not isinstance(pending, dict):
        return None
    history = state.get("history_text") or ""
    if not _topic_switch.asked(history):
        return None
    current, new = pending.get("current"), pending.get("new")
    picked = _topic_switch.choice(message, ticket_service.service_label(current),
                                  ticket_service.service_label(new), current=current, new=new)
    if picked == "switch" and new:
        logger.info("Conversation %s: switching from %s to %s at the client's choice",
                    state.get("conversation_id"), current, new)
        asked = str(pending.get("message") or "").strip()
        return {"intent": new if new in ALL_INTENTS else "other", "service_type": new,
                "intent_confidence": 1.0, "topic_switch_offer": None,
                # The request that raised the question is answered now ("how
                # does it go about?"), and what it said is not asked again.
                **({"incoming_text": f"{asked}\n{message}"} if asked else {}),
                "intent_reasoning": "the client chose to switch service"}
    if picked == "continue":
        last_q = state.get("last_question") if isinstance(state.get("last_question"), dict) else {}
        fields = {f.key: f for f in ticket_service.fields_for(current or "")}
        field = fields.get(last_q.get("key") or "")
        text = field.question if field else str(last_q.get("text") or "").strip().splitlines()[-1:] or ""
        text = text if isinstance(text, str) else (text[0] if text else "")
        logger.info("Conversation %s: continuing with %s at the client's choice",
                    state.get("conversation_id"), current)
        return {"intent": state.get("intent") or current or "other", "service_type": current,
                "intent_confidence": 1.0, "end_turn": True, "topic_switch_offer": None,
                "reply": _topic_switch.CONTINUE.format(question=text).strip(),
                "intent_reasoning": "the client chose to continue the current request"}
    return None


def _anything_else_done(state: ConversationState, message: str) -> dict[str, Any] | None:
    """The client answering "anything else I can help you with?" with no more
    (ANYTHING_ELSE_ONCE): the fixed thank-you with the reference, once; after
    it, a bare thanks, ok or another no-more is silence. A real request, a
    question or a yes is never read here (live, Dec 2026: "nil" went to the
    model and the offer was asked again)."""
    if not _anything_else.ANYTHING_ELSE_ONCE:
        return None
    history = state.get("history_text") or ""
    if _anything_else.thanks_sent(history) and (
            _anything_else.is_no_more(message) or is_pure_acknowledgement(message)):
        logger.info("Conversation %s: %r after the thank-you line - staying silent",
                    state.get("conversation_id"), message[:30])
        return {"suppress_reply": True, "reply": ""}
    if not _anything_else.offer_pending(history) or not _anything_else.is_no_more(message):
        return None
    reply = _anything_else.thanks_reply(history, state.get("blocked_topics"))
    logger.info("Conversation %s: %r answers 'anything else?' - the thank-you line",
                state.get("conversation_id"), message[:30])
    return {"intent": state.get("intent") or "other", "service_type": state.get("service_type"),
            "intent_confidence": 1.0, "end_turn": True, "reply": reply,
            "intent_reasoning": "nothing more after the closing - thanked once"}


def _ack_reask(state: ConversationState, message: str) -> dict[str, Any] | None:
    """A bare acknowledgement ("ok", "sure", "k") while our own question is the
    last thing in the chat: the question again, not silence. It counts as an
    ask, so a second "ok" reaches the collector, where the never-three-times
    rule (CORRECTION_GUARD_ENABLED) passes the question to the team. Silent as
    before after a staff message, a closing or a handover - our pending
    question is then not the last line - and with no question pending."""
    if not ACK_REASK_ENABLED or not is_pure_acknowledgement(message):
        return None
    # A bare yes or no after our question was never silenced: it already goes
    # to the collector as an answer (closure.needs_no_reply), so it is left there.
    if not needs_no_reply(message, history_text=state.get("history_text") or ""):
        return None
    last_q = state.get("last_question") if isinstance(state.get("last_question"), dict) else {}
    key = last_q.get("key")
    service = state.get("service_type")
    if (not key or last_q.get("lines") or not service
            or state.get("collected_service") != service):
        return None
    if str((state.get("collected_info") or {}).get(key) or "").strip():
        return None
    fields = {f.key: f for f in ticket_service.fields_for(service)}
    field = fields.get(key)
    first = str(last_q.get("text") or "").strip().splitlines()
    line = _last_speaker_line(state.get("history_text") or "")
    if (field is None or not first or not line.startswith("You:")
            or first[0].strip()[:60] not in line):
        return None
    base = {"intent": state.get("intent") or service, "service_type": service,
            "intent_confidence": 1.0}
    asked = int((state.get("asked_field_counts") or {}).get(key, 0) or 0)
    if asked >= 2:
        logger.info("Conversation %s: %r to '%s', asked twice already - to the collector",
                    state.get("conversation_id"), message[:30], key)
        return {**base, "intent_reasoning": "an acknowledgement to a question asked twice"}
    partner = fields.get(last_q.get("partner") or "")
    question = f"{field.question} {partner.question}" if partner else field.question
    logger.info("Conversation %s: %r with '%s' pending - asking it again",
                state.get("conversation_id"), message[:30], key)
    counts = {key: 1, **({partner.key: 1} if partner else {})}
    return {**base, "end_turn": True, "reply": question,
            "asked_field_counts": counts,
            "last_question": {**last_q, "text": question},
            "intent_reasoning": "an acknowledgement with our question pending - asked again"}


def _awaiting_staff_reason(state: ConversationState) -> dict[str, Any] | None:
    pending = state.get("staff_request")
    if not isinstance(pending, dict) or not pending.get("asked"):
        return None
    last = last_bot_line(state.get("history_text") or "") or ""
    return pending if "what it's about" in last else None


async def _before_the_model(state: ConversationState, message: str) -> dict[str, Any] | None:
    if _names.NAME_GUARD_ENABLED:
        named = await _name_question(state, message)
        if named is not None:
            return named
    if not _staff.SPEAK_TO_STAFF_ENABLED:
        return None
    if (_COMPLAINT.search(message) or _MISSING_HELPER.search(message)
            or clarify.asks_for_call(message)):
        return None
    base = {"intent": CASE_INTENT, "service_type": state.get("service_type"),
            "intent_confidence": 1.0, "needs_handover": False, "handover_reason": None}
    asked, name = _staff.staff_requested(message)
    pending = _awaiting_staff_reason(state)
    if pending and not asked:
        logger.info("Conversation %s: what the request to speak to %s is about",
                    state.get("conversation_id"), pending.get("name") or "our team")
        return {**base, "clarify_action": "staff_reason",
                "intent_reasoning": "the reason for speaking to a member of staff"}
    if asked:
        logger.info("Conversation %s: asked to speak to %s - no intake",
                    state.get("conversation_id"), name or "a member of our team")
        return {**base, "clarify_action": "staff",
                "staff_request": {"name": name, "asked": True},
                "intent_reasoning": f"asked to speak to {name or 'a person'}"}
    return None


def _enquiry_words(state: ConversationState, message: str) -> str:
    """The client's own lines for the enquiry in hand, this message included."""
    from app.graph.nodes.info_collector import _client_words

    return _client_words({**state, "incoming_text": message})


_NOT_SEND_BACK = {"dispute_assault", ticket_service.MISSING_HELPER, ticket_service.COMPLAINT}


def _after_the_model(
    state: ConversationState, message: str, intent: str, service_type: str | None,
    active_service: str | None, answer_only: bool = False,
) -> tuple[str, str | None, dict[str, Any]]:
    update: dict[str, Any] = {}
    if answer_only:
        update["answer_only"] = True
    last = last_bot_line(state.get("history_text") or "") or ""

    # FIX 2: sending her home, without a replacement.
    if _send_back.SEND_BACK_INTENT_ENABLED and intent not in _NOT_SEND_BACK:
        kind = _send_back.request_kind(message)
        if _send_back.CLARIFY_QUESTION in last:
            kind = "replacement" if _send_back.picks_replacement(message) else "send_back"
        if kind == "no_new":
            kind = ("send_back" if _send_back.SEND_BACK in (active_service, service_type)
                    or "replacement" in (active_service, service_type) else None)
        if kind == "send_back":
            if service_type != _send_back.SEND_BACK:
                logger.info("Conversation %s: %r is sending the helper home - %s, not %r",
                            state.get("conversation_id"), message[:60], _send_back.SEND_BACK, service_type)
            intent = service_type = _send_back.SEND_BACK
        elif kind == "replacement":
            intent = service_type = "replacement"
        elif (kind == "unclear" and _client_facts.ANSWER_ALREADY_GIVEN
              and ("replacement" in (active_service, state.get("collected_service"))
                   or _client_facts.chose_replacement(_enquiry_words(state, message)))):
            # They have already said it: "replace my current helper ... looking
            # for a new helper". Why she is leaving is not a second request.
            logger.info("Conversation %s: already a replacement - not asked again",
                        state.get("conversation_id"))
            intent = service_type = "replacement"
        elif kind == "unclear" and "send_back_asked" not in (state.get("flagged_once") or []):
            update.update({"end_turn": True, "reply": _send_back.CLARIFY_QUESTION,
                           "flagged_once": ["send_back_asked"]})
        elif (_send_back.SEND_BACK in (active_service, state.get("collected_service"))
              and service_type in {"replacement", "new_hiring", "home_leave"}):
            # A send-back in progress is held in the bot's own state
            # (service_type / collected_service on the checkpoint), never the
            # portal's column, which has no send_back value. The model's word
            # alone does not move it: live on eb10b39, "greta" (the client's
            # name) came back home_leave 0.94 and the send-back was cleared.
            switches = (_send_back.changes_to_home_leave(message) if service_type == "home_leave"
                        else _send_back.picks_replacement(message))
            if not switches:
                if service_type != _send_back.SEND_BACK:
                    logger.info("Conversation %s: send-back in progress - model said %r, held",
                                state.get("conversation_id"), service_type)
                intent = service_type = _send_back.SEND_BACK

    # FIX 3: "I don't need X" - X is dropped for the rest of the conversation.
    if _corrections.CORRECTION_GUARD_ENABLED and not update.get("end_turn"):
        dropped = list(state.get("dropped_services") or [])
        targets = _corrections.dropped_by(message)
        named = _named_service(message)
        if (not named and not targets
                and re.search(r"\bhir(?:e|ing)\b|\b(?:a|new)\s+(?:helper|maid)\b", message, re.I)):
            named = "new_hiring"
        # Asked for again by name: back on.
        if named and named in dropped and _WANTS_SERVICE.search(message) and named not in targets:
            dropped = [d for d in dropped if d != named]
            update["dropped_services"] = dropped
        if targets:
            dropped = dropped + [t for t in sorted(targets) if t not in dropped]
            update["dropped_services"] = dropped
            wrong = (active_service in targets) or (service_type in targets)
            if service_type in targets:
                if named and named not in targets:
                    service_type = intent = named
                else:
                    service_type, intent = None, "other"
            if wrong:
                logger.info("Conversation %s: the client does not want %s - dropped",
                            state.get("conversation_id"), ", ".join(sorted(targets)))
                if service_type is None:
                    update.update({"end_turn": True,
                                   "reply": f"{_corrections.APOLOGY} {_corrections.ASK_WHAT}"})
                else:
                    update["apology_prefix"] = True
        elif service_type in dropped and not (named == service_type and _WANTS_SERVICE.search(message)):
            logger.info("Conversation %s: %s was dropped earlier - not asked about again",
                        state.get("conversation_id"), service_type)
            service_type, intent = None, ("other" if intent in SERVICE_INTENTS else intent)

    # FIX 4: a completed case is mentioned only when the message is about it,
    # and never starts an intake.
    completed = state.get("completed_topics") or {}
    if (_staff.SPEAK_TO_STAFF_ENABLED and service_type and service_type in completed
            and service_type != active_service and intent != CASE_INTENT
            and named_service_or_none(message) != service_type
            and not _WANTS_SERVICE.search(message)):
        logger.info("Conversation %s: %s is a completed case and the message is not about "
                    "it - no intake", state.get("conversation_id"), service_type)
        service_type, intent = None, ("other" if intent in SERVICE_INTENTS else intent)

    # 29 Dec 2026 (KB_GAP_NOT_FOR_SERVICES): "I'm looking into hiring a new
    # helper, how do I go about it?" is a request for the service: its flow
    # starts, with the process from the records, never a "I don't have the full
    # details" offer. A specific question about a service is still a question.
    if (_client_facts.KB_GAP_NOT_FOR_SERVICES and not update.get("end_turn")
            and intent in (KB_QUESTION_INTENTS - {"fee_enquiry", "salary_enquiry"}) | {"other", "new_hiring"}):
        wanted = _client_facts.service_request(message)
        if wanted and wanted not in _NOT_SEND_BACK and wanted in SERVICE_INTENTS and (
                _client_facts.asks_how_to(message) or not answer_only):
            asker = effective_contact_type(state)
            resolved = ticket_service.resolve_service(wanted, asker)
            if (ticket_service.topic_key_for(resolved, asker, wanted) not in (state.get("blocked_topics") or {})
                    and not asks_for_documents(message)):
                logger.info("Conversation %s: %r asks for %s - starting that service",
                            state.get("conversation_id"), message[:60], wanted)
                intent = service_type = wanted
                update.pop("answer_only", None)
                update["answer_only"] = False

    # 28 Dec 2026 (TOPIC_SWITCH_NATURAL): a different service named outright
    # while our intake question is pending is asked about once, not jumped to.
    # Only an explicit ask (a service word plus a wanting word); never on a
    # send-back (its own hold), a parked collection, or a question that is
    # being answered (answer_only).
    contact = effective_contact_type(state)
    live = state.get("collected_service")
    if (_topic_switch.TOPIC_SWITCH_NATURAL and not update.get("end_turn") and not answer_only_set(update)
            and active_service and service_type and live == active_service
            and active_service != _send_back.SEND_BACK
            and ticket_service.resolve_service(service_type, contact)
            != ticket_service.resolve_service(active_service, contact)
            and ticket_service.fields_for(active_service)
            and isinstance(state.get("last_question"), dict) and state["last_question"].get("key")
            and service_type in SERVICE_INTENTS and service_type not in _NOT_SEND_BACK
            and service_type not in (ticket_service.COMPLAINT, ticket_service.MISSING_HELPER)
            and (_named_service(message) and _WANTS_SERVICE.search(message)
                 or (_client_facts.KB_GAP_NOT_FOR_SERVICES and _client_facts.service_request(message)))
            and ticket_service.topic_key_for(active_service, contact, active_service)
            not in (state.get("blocked_topics") or {})):
        new = ticket_service.resolve_service(service_type, contact)
        logger.info("Conversation %s: %r names %s while %s is mid-intake - asking continue or switch",
                    state.get("conversation_id"), message[:60], new, active_service)
        update.update({
            "end_turn": True,
            "reply": _topic_switch.question(ticket_service.service_label(active_service),
                                            ticket_service.service_label(new)),
            "topic_switch_offer": {
                "current": active_service, "new": new,
                **({"message": message[:600]} if _client_facts.TOPIC_SWITCH_ANSWER else {}),
            },
        })
        service_type = active_service
        if active_service in ALL_INTENTS:
            intent = active_service
    return intent, service_type, update


def answer_only_set(update: dict[str, Any]) -> bool:
    return bool(update.get("answer_only"))


def named_service_or_none(message: str) -> str | None:
    return _named_service(message)
