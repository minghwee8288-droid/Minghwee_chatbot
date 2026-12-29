"""Node 3 — write the reply the client sees."""

from __future__ import annotations

import logging
import re
from typing import Any

from app.config import settings
from app.graph import client_facts
from app.graph import guards
from app.graph import kb_gap as _kb_gap
from app.graph.guards import (
    asks_for_documents,
    COST_DEFERRAL_REPLY,
    _NO_REQUEST_MAX_WORDS,
    asks_about_price,
    asks_again,
    asks_for_process,
    asks_for_rights,
    subject_of_turn,
    clamp_reply,
    claire_has_spoken,
    greeting_only,
    guard_nationality_fee,
    holding_reply,
    is_degenerate,
    last_bot_line,
    leaks_internal_reasoning,
    looks_like_document,
    near_duplicate,
    quotes_hiring_package_cost,
    recent_bot_lines,
    strip_handover_talk,
    strip_meta_commentary,
    strip_repeated_opener,
    ungrounded_figures,
    without_greeting,
)
from app.graph.helper_rights import (
    HELPER_RIGHTS_MESSAGE,
    RIGHTS_ALREADY_SENT,
    rights_already_sent,
)
from app.graph.llm import complete
from app.services import call_context
from app.services import kb_rules
from app.graph.prompts.system import IDENTITY, build_system_prompt, known_helpers_line
from app.graph.prompts.templates import (
    AGENCY_INFO_INSTRUCTION,
    ASKED_AGAIN_NOTE,
    FIRST_CONTACT_INTRO_NOTE,
    CANDIDATE_INSTRUCTION,
    CASE_INSTRUCTION,
    CONTACT_DISCOVERY_INSTRUCTION,
    FEE_ANSWER_NOTE,
    FEE_NEEDS_NATIONALITY_NOTE,
    FEE_NOT_HELD_FOR_NATIONALITY_NOTE,
    PRICE_OPTIONS_NOTE,
    HANDOVER_TOKEN,
    HIRING_DOCUMENTS_NOTE,
    PROCESS_INSTRUCTION,
    RESPONDER_INSTRUCTION,
    RIGHTS_INSTRUCTION,
)
from app.graph.state import (
    AGENCY_INFO_INTENT,
    CANDIDATE_INTENT,
    ENQUIRY_INTENTS,
    KB_QUESTION_INTENTS,
    MEDIA_INTENT,
    TICKET_ONLY_INTENTS,
    ConversationState,
    effective_contact_type,
)

# Eval finding of 2026-12-21 (ddc9b05): a fee question asked mid-intake was answered
# (the money branch of route_after_rag) and the question the collector had pending was
# not asked again, so the intake stalled on the client. Answer, then re-ask: the field's
# own written question is appended when the reply asks nothing. False = as before.
REASK_AFTER_FEE_ANSWER = True


# PENDING THOMAS APPROVAL (29 Dec 2026, PRICE_DIRECT). The replacement line says what
# system.REPLACEMENT_COST_BLOCK has the model say.
_NO_PRICE_LINES = {
    "replacement": (
        "If Ming Hwee placed your current helper less than 6 months ago, the replacement falls "
        "under her package (2 replacements within 6 months), with a replacement and documentation "
        "fee. Otherwise, our agent will confirm the cost with you."),
    "direct_hiring": "Our agent will confirm the exact direct hire fee based on your requirements.",
}


def with_pending_question(state: ConversationState, reply: str, intent: str | None) -> str:
    """The pending collector question after a money answer that asked nothing."""
    if not REASK_AFTER_FEE_ANSWER or intent not in ENQUIRY_INTENTS or "?" in (reply or ""):
        return reply
    last = state.get("last_question") if isinstance(state.get("last_question"), dict) else None
    key = (last or {}).get("key")
    if not key or state.get("info_complete") or (state.get("collected_info") or {}).get(key):
        return reply
    service = state.get("service_type")
    field = next((f for f in ticket_service.fields_for(service) if f.key == key), None)
    if field is None or not getattr(field, "question", ""):
        return reply
    return f"{reply.rstrip()}\n\n{field.question}"
from app.services import handover as handover_service
from app.services import ticket as ticket_service
from app.services.lead import EMPLOYER_LEAD_SERVICES, nationality_for_fee, nationality_in_play

logger = logging.getLogger(__name__)

# The "I'll check" line is no longer a constant — it is drawn per turn from
# guards.HOLDING_REPLIES so the same wording does not go out twice in a row.
PROMPT_FOR_QUESTION = "Sure, go ahead. What would you like to know?"

# ...and the same invitation for a GREETING, which is a different message.
#
# `has_no_request` covers two shapes - "Hi" and "can I ask you something?" -
# and until 2026-09-22 both got the string above. Live: a client whose last
# exchange with us was an insurance application months earlier wrote "Hi" and
# was answered "Sure, go ahead. What would you like to know?" The agency: "I
# think this is very weird. The reply from hi results to this? ... Can it greet
# user and ask about user intent?"
#
# "Go ahead" answers a request to ask, which is what _ANNOUNCEMENT matches. To
# a greeting it presupposes the intent and skips the greeting - and clients
# cannot clear their chat history once this is live, so a thread carries its
# whole past forever and this is the shape every returning client meets first.
#
# The name comes from our RECORDS and never from the WhatsApp profile, which is
# the 2026-09-17 rule; the first name alone is the friendlier address, which is
# the 2026-09-10 one. Nothing here reads their file back at them - no dates, no
# counts, no "your last enquiry" (`RETURNING_NOTE`'s rule) - because a greeting
# is not the place to prove we remember them.
GREETING_BACK = "Hi{name}, good to hear from you. How can I help you today?"


async def call_follow_up_greeting(state: ConversationState) -> str:
    """A greeting on a thread with a topic parked, when our team has phoned them
    since: the model carries on from the call, and on any doubt the plain greeting."""
    fallback = greeting_back(state.get("record_name"))
    try:
        raw = await complete(
            build_system_prompt(state),
            f"Client's message:\n{state.get('incoming_text') or ''}",
            temperature=0.3,
            max_tokens=120,
        )
    except Exception:  # noqa: BLE001 - never leave the client without an answer
        logger.exception("Call follow-up failed on conversation %s", state.get("conversation_id"))
        return fallback
    reply = strip_handover_talk(raw or "")
    if (
        not reply
        or is_degenerate(reply)
        or leaks_internal_reasoning(reply)
        or ungrounded_figures(reply, IDENTITY, call_context.client_figures_text(state))
    ):
        return fallback
    return clamp_reply(reply, 2)


def greeting_back(record_name: str | None) -> str:
    """The greeting, with their own name when our records hold one."""
    # Dec 2026 FIX 6 (NAME_GUARD): never a name from our records in a greeting.
    from app.graph.names import NAME_GUARD_ENABLED

    first = ("" if NAME_GUARD_ENABLED else (record_name or "")).strip().split()
    # "Hi Ratna, good to hear from you" - the comma belongs to the sentence,
    # not to the name, or it arrives as "Hi, Ratna, good to hear from you".
    return GREETING_BACK.format(name=(" " + first[0]) if first else "")

# The same invitation for the FIRST message of a conversation, which needs the
# introduction rule 1 requires. Live, 2026-09-03: "Hey" was answered "Sure, go
# ahead. What would you like to know?" and Claire never said who she was — this
# path returns a canned string, so it bypasses the model and the prompt rule
# with it. Fixed wording rather than a time-of-day greeting: "Hi" is correct at
# every hour, and this string is sent verbatim without passing the guards.
FIRST_CONTACT_PROMPT = (
    "Hi, I'm Claire, Ming Hwee's AI assistant. What can I help you with today?"
)

# Turns with no reason to match the knowledge base, exempt from the weak-
# retrieval guard. agency_info is answered from the identity block at the top of
# the system prompt; attachments and candidate offers never match anything.
NO_RETRIEVAL_EXPECTED = {
    "greeting",
    "smalltalk",
    "other",
    AGENCY_INFO_INTENT,
    MEDIA_INTENT,
    CANDIDATE_INTENT,
}

# Kept for the weak-retrieval test, which still only applies to real questions.
CHITCHAT_INTENTS = NO_RETRIEVAL_EXPECTED

# A message that announces a question without asking one. Handing these to an
# agent abandons the client before they have said what they want, so the bot
# invites the question instead.
#
# This is a blocklist, not a keyword whitelist: the whitelist it replaced did
# not contain "provide", so "please provide your introduction" was treated as
# nothing-asked and answered with a canned "Sure, go ahead."
_ANNOUNCEMENT = re.compile(
    r"^\W*("
    r"(i\s+)?(have|had|got)\s+(a|one|some)\s+(question|enquiry|inquiry|doubt)|"
    r"(can|may|could)\s+i\s+ask(\s+you)?(\s+(something|a\s+question))?|"
    r"(i\s+)?need\s+(some\s+)?help|"
    r"are\s+you\s+(there|around|online)|"
    r"anyone\s+there"
    r")[\s\W]*$",
    re.IGNORECASE,
)
def has_no_request(text: str) -> bool:
    """Whether the client has greeted or announced a question without asking it."""
    body = (text or "").strip()
    if not body or len(body.split()) > _NO_REQUEST_MAX_WORDS:
        return False
    rest = without_greeting(body)
    if not rest:  # nothing but a greeting
        return True
    return bool(_ANNOUNCEMENT.match(rest))


def asks_something(text: str) -> bool:
    """Whether the client has actually put something to us."""
    return bool((text or "").strip()) and not has_no_request(text)


# Turns where establishing the contact type would be intrusive or beside the
# point — somebody reporting harm is not asked whether they are an employer.
_DISCOVERY_EXEMPT = {"dispute_assault", "dispute_salary", MEDIA_INTENT, AGENCY_INFO_INTENT}


def needs_contact_discovery(state: ConversationState, intent: str) -> bool:
    """Unrecognised number whose contact type is still unreadable."""
    if intent in _DISCOVERY_EXEMPT:
        return False
    if (state.get("contact_type") or "unknown") != "unknown":
        return False  # the database already told us
    if state.get("detected_contact_type"):
        return False  # this turn read it well enough to proceed
    # The REQUEST can settle it as well as the message. A work permit renewal,
    # a replacement, a home leave or a passport renewal is something only an
    # employer asks for - a helper does not renew her own permit, the employer
    # applies - so asking who we are speaking to is asking something the
    # service already answered. Live 2026-09-18, 3 runs of 3: "hello, what is
    # the fees for work permit renewal" was answered with the fee and then "Is
    # this for your current helper?", two questions before `helper_name`
    # established the same thing. `transfer` is deliberately in neither lead
    # set - it is the one service both sides of the desk ask about - so it is
    # not covered here and still gets the question.
    if (state.get("service_type") or "") in EMPLOYER_LEAD_SERVICES:
        return False
    # Nothing said yet is handled by the ordinary greeting path.
    return asks_something(state.get("incoming_text", ""))


def _clean(reply: str) -> tuple[str, bool]:
    """Strip the handover token and report whether it was present."""
    text = (reply or "").strip()
    needs_human = HANDOVER_TOKEN in text
    if needs_human:
        text = text.replace(HANDOVER_TOKEN, "").strip()
    # The model occasionally wraps WhatsApp text in quotes or markdown.
    text = text.strip('"').strip()
    if text.startswith("**") and text.endswith("**"):
        text = text.strip("*").strip()
    # "(Note: This is a helper/candidate registration request which requires
    # human handling...)" was sent to a client verbatim.
    text = strip_meta_commentary(text)
    # Collapse the email-style paragraph breaks it sometimes falls back into.
    text = re.sub(r"\n{2,}", "\n", text).strip()
    # Handovers are silent — the client must never be told someone else is coming.
    text = strip_handover_talk(text)
    return text, needs_human


# A status question about work our team has already finished. Live,
# conversation 3766, 2026-10-08: with Yoyo's home leave resolved in the
# dashboard, "is there any update on yoyos home leave" restarted the intake and
# raised a duplicate ticket, and asked again it was told "I'll check the latest
# update with our team and come back to you" - which nobody would. The bot has
# no access to WHAT was done, only that it is finished, so that is all it says.
COMPLETED_REQUEST_INSTRUCTION = (
    "The client is asking for an update on their {service} request ({ticket}). "
    "Our team has marked that request as completed. Tell them so plainly, in one "
    "or two sentences: our team has completed it, and if anything about it is "
    "still outstanding or has changed, they can tell you what and you will pass "
    "it on. Do not say you will check or come back to them, do not start asking "
    "questions about it, and do not describe what was done - you do not know."
)


def completed_request(state: ConversationState) -> dict[str, Any] | None:
    """The finished ticket a STATUS question is about, if its topic's latest
    ticket is resolved/closed and nothing on it is open. Read by the router
    (answer it, do not collect) and by this node (say it is finished)."""
    if (state.get("intent") or "") != "case_enquiry":
        return None
    # "hello" came back case_enquiry on a thread full of status questions, and
    # was answered "Our team has completed Yoyo's home leave request" (live,
    # 3766, 2026-10-08). A greeting is greeted back, never given a status.
    if greeting_only(state.get("incoming_text") or ""):
        return None
    key = ticket_service.topic_key_for(
        state.get("service_type"), effective_contact_type(state), state.get("intent")
    )
    if not key or key in (state.get("blocked_topics") or {}):
        return None
    done = (state.get("completed_topics") or {}).get(key)
    return {**done, "topic": key} if isinstance(done, dict) else None


# 2026-10-28: a new-hire documents answer is grouped "From you / From the
# helper / We prepare for you to sign". False = PROCESS_INSTRUCTION alone.
HIRING_DOCUMENTS_GROUPED = True


async def response_generator(state: ConversationState) -> dict[str, Any]:
    intent = state.get("intent") or "other"
    # Varied, so the four separate ways this turn can end up saying "I'll check"
    # do not all say it in the same words twice running.
    fallback = holding_reply(state.get("history_text") or "")
    instruction_template = {
        "case_enquiry": CASE_INSTRUCTION,
        AGENCY_INFO_INTENT: AGENCY_INFO_INSTRUCTION,
        CANDIDATE_INTENT: CANDIDATE_INSTRUCTION,
    }.get(intent, RESPONDER_INSTRUCTION)

    # "What is the process?" and "what documents do I need?" are the two
    # questions whose honest answer does not fit in two sentences. Both halves
    # are required: without retrieved records there is nothing to lay out in
    # steps, and a long reply improvised from nothing is the worst outcome of
    # the three. RESPONDER_INSTRUCTION's own closing line ("one or two sentences
    # - answer the question and stop") is what the swap is for; leaving it in
    # place and only widening the clamp would tell the model one thing and the
    # guard another, which is how the 2026-09-07 languages defect happened.
    process_question = bool(
        (state.get("rag_context") or "").strip()
        and asks_for_process(state.get("incoming_text") or "")
    )
    if process_question:
        logger.info(
            "Conversation %s: process question with records - answering in steps",
            state.get("conversation_id"),
        )
        instruction_template = PROCESS_INSTRUCTION
    # A helper's rights as a whole: ten of them, as a list (2026-10-12). Rides
    # on the stepped answer's length and formatting allowances below.
    # The subject is the previous message when this one only says yes to our
    # clarifying question (2026-10-23, guards.CONFIRMATION_IS_FOLLOW_UP).
    rights_subject = subject_of_turn(
        state.get("incoming_text") or "", state.get("history_text") or ""
    )
    rights_question = bool(
        (state.get("rag_context") or "").strip()
        and asks_for_rights(rights_subject)
    )
    if rights_question:
        logger.info(
            "Conversation %s: rights question with records - answering as a list",
            state.get("conversation_id"),
        )
        instruction_template = RIGHTS_INSTRUCTION
        process_question = True

    # ...and when we know it is a HELPER asking, she gets the detailed message
    # word for word (app/graph/helper_rights.py) - the agency asked for the
    # detail of Module 27 (2026-10-13), which a model reply would drop. An
    # unknown sender stays on the model path above: "what are my rights" may be
    # an employer's question.
    if (
        asks_for_rights(rights_subject)
        and effective_contact_type(state) == "candidate"
    ):
        logger.info(
            "Conversation %s: helper asked for her rights - sending the detailed list",
            state.get("conversation_id"),
        )
        reply = HELPER_RIGHTS_MESSAGE
        if rights_already_sent(last_bot_line(state.get("history_text") or "")):
            reply = RIGHTS_ALREADY_SENT
        elif not claire_has_spoken(state.get("history_text") or ""):
            reply = "Hi, I'm Claire, Ming Hwee's AI assistant.\n\n" + reply
        return {"reply": reply, "needs_handover": False}

    # An unrecognised number whose type we still cannot read: find out who they
    # are before running any workflow, since the workflow depends on it.
    price_direct = client_facts.PRICE_DIRECT and (
        intent in ENQUIRY_INTENTS or asks_about_price(state.get("incoming_text") or ""))
    if needs_contact_discovery(state, intent) and not price_direct:
        instruction_template = CONTACT_DISCOVERY_INSTRUCTION
        logger.info(
            "Conversation %s: contact type still unclear — asking rather than guessing",
            state.get("conversation_id"),
        )

    # "hello" came back case_enquiry on a thread full of status questions, and
    # the status instruction then wrote "I'm checking the latest update on
    # Yoyo's home leave" - a second time, so the repeat guard handed it over and
    # raised a ticket (replayed, 3766, 2026-10-08). A greeting with no question
    # in it is greeted back, whatever the classifier called it.
    incoming_text = state.get("incoming_text") or ""
    if (
        intent == "case_enquiry"
        and greeting_only(incoming_text)
        and claire_has_spoken(state.get("history_text") or "")
        and not call_context.follow_up_due(state)
    ):
        return {"reply": greeting_back(state.get("record_name")), "needs_handover": False}

    instruction = instruction_template.format(handover_token=HANDOVER_TOKEN)
    # A new-hire documents question: three groups, numbered, no fee (2026-10-28).
    if (
        HIRING_DOCUMENTS_GROUPED
        and process_question
        and state.get("service_type") == "new_hiring"
        and asks_for_documents(incoming_text)
    ):
        instruction += HIRING_DOCUMENTS_NOTE
    finished = completed_request(state)
    if finished:
        instruction = COMPLETED_REQUEST_INSTRUCTION.format(
            service=ticket_service.service_label(finished["topic"]),
            ticket=finished.get("ticket_number") or "on file",
        )
        logger.info(
            "Conversation %s: status question about %s, which our team has completed (%s)",
            state.get("conversation_id"),
            finished["topic"],
            finished.get("ticket_number"),
        )

    # Rule 1, on the one turn it applies to. Appended AFTER the template is
    # chosen, so it survives whichever specialised instruction won above -
    # PROCESS_INSTRUCTION is the one that dropped it (2026-09-17).
    if not claire_has_spoken(state.get("history_text") or ""):
        instruction += FIRST_CONTACT_INTRO_NOTE

    # A second attempt at a question we did not answer. Appended after the
    # template for the same reason as the note above - whichever instruction
    # won the turn, none of them knows this is a REPEAT, and that is the fact
    # that decides whether acknowledging is reasonable or the worst possible
    # reply. Required alongside the retrieval fix rather than instead of it:
    # with the records recovered but nothing said about the repeat, the fee
    # went out in 1-2 runs of 4 and the other runs sent "I'll check the fees
    # and come back to you shortly" - the exact line the client was objecting
    # to. Gated on having something to answer WITH, so this can never turn a
    # genuine "I don't know" into an invented figure.
    if asks_again(state.get("incoming_text") or "") and state.get("rag_matches"):
        instruction += ASKED_AGAIN_NOTE
        logger.info(
            "Conversation %s: client is re-asking something we did not answer "
            "— answering from the records rather than acknowledging again",
            state.get("conversation_id"),
        )

    # A price question about a service we price PER NATIONALITY, where the
    # nationality is either unknown or one we hold no figure for. Appended
    # after the template for the same reason as the two notes above: whichever
    # instruction won the turn, none of them knows this, and it is the fact
    # that decides whether a figure may be given at all.
    #
    # The agency's rules 8 and 12, 2026-09-22: never combine fees from
    # different nationalities, and identify the service AND the nationality
    # before answering an ambiguous fee question. Until this commit the two
    # hiring services had no price to give at all, so the question could not
    # arise; now the records hold three, nine thousandths apart.
    #
    # Gated on a PRICE question, not on money generally - "how much time does a
    # transfer take" is not a fee question and must not be told the fee depends
    # on her nationality. `asks_about_price` is the same test retrieval uses to
    # decide whether to widen, deliberately (section 9.8).
    _fee_turn = state.get("intent") == "fee_enquiry" or asks_about_price(
        state.get("incoming_text") or ""
    )
    _service = state.get("service_type")
    # Rules 9, 10 and 15: one figure per part, never a total nobody stated.
    # Gated on having records, so it can never dress up an "I don't know" as a
    # breakdown - the same gate ASKED_AGAIN_NOTE has for the same reason.
    if _fee_turn and state.get("rag_matches"):
        instruction += FEE_ANSWER_NOTE
    if _fee_turn and ticket_service.fee_varies_by_nationality(_service):
        _nat = nationality_in_play(state.get("collected_info"), state.get("incoming_text"))
        if not _nat:
            instruction += PRICE_OPTIONS_NOTE if price_direct else FEE_NEEDS_NATIONALITY_NOTE
            logger.info(
                "Conversation %s: fee question on %s with no nationality settled "
                "\u2014 the records hold one fee per nationality, so the reply may "
                "not pick one",
                state.get("conversation_id"),
                _service,
            )
        elif not ticket_service.fee_is_known_for(_service, _nat):
            instruction += FEE_NOT_HELD_FOR_NATIONALITY_NOTE
            logger.info(
                "Conversation %s: no fee on record for %s/%s \u2014 deferring the "
                "figure rather than quoting another nationality's",
                state.get("conversation_id"),
                _service,
                _nat,
            )

    # 29 Dec 2026 (PRICE_DIRECT): a price with no service named, or a salary -
    # every option the records state, in one reply, nothing asked first.
    options_reply = price_direct and not nationality_in_play(
        state.get("collected_info"), state.get("incoming_text")) and (
        _service in ENQUIRY_INTENTS or not _service
        or ticket_service.fee_varies_by_nationality(_service))
    if options_reply and state.get("rag_matches") and PRICE_OPTIONS_NOTE not in instruction:
        instruction += PRICE_OPTIONS_NOTE

    # Step 5 Batch E item 2: "why this much?" is told what the fee covers.
    if guards.WHY_THE_PRICE_EVERY_PATH and guards.asks_why_the_price(
        state.get("incoming_text") or ""
    ):
        instruction += guards.PRICE_WHY_NOTE

    # What the client has told us about their helpers, to answer from when they
    # ask ("can you tell me the nationality of choral" - 3766, 2026-10-08).
    helpers = known_helpers_line(state.get("known_helpers"))
    if helpers:
        instruction += f"{chr(10)}{chr(10)}{helpers}"

    system_prompt = build_system_prompt(
        dict(state),
        rag_context=state.get("rag_context", ""),
        extra_instructions=instruction,
    )
    user_prompt = (
        f"Conversation so far:\n{state.get('history_text') or '(this is the first message)'}\n\n"
        f"Client's latest message(s):\n{state.get('incoming_text', '')}\n\n"
        "Your reply:"
    )

    try:
        # Not lower than this: at 0.2 the model degenerated into repeating its
        # own instructions. Figures are kept honest by the grounding guard
        # below, not by a low temperature.
        # 120 tokens is roughly two sentences, which is the whole point of it -
        # except on a stepped answer, where it would truncate the list mid-item
        # and the clamp would then have nothing whole to keep.
        raw = await complete(
            system_prompt,
            user_prompt,
            temperature=0.45,
            # Ten rights, several with two sentences, need more than eight steps.
            max_tokens=700 if rights_question else 420 if process_question
            else 260 if options_reply else 120,
        )
    except Exception:  # noqa: BLE001 - never leave the client without an answer
        logger.exception("Response generation failed on conversation %s", state.get("conversation_id"))
        return {
            "reply": fallback,
            "needs_handover": True,
            "handover_reason": handover_service.REASON_CONFUSED,
        }

    reply, token_present = _clean(raw)
    cost_deferred = False

    # Never send a reply that has collapsed into repetition or is echoing the
    # prompt back at the client.
    if is_degenerate(reply):
        logger.error(
            "Conversation %s: discarded degenerate reply (%d chars): %r",
            state.get("conversation_id"),
            len(reply),
            reply[:200],
        )
        reply = ""
    elif leaks_internal_reasoning(reply):
        # The model narrated its own reasoning to the client instead of answering
        # — e.g. reading the empty-records instruction back at them. Drop it; the
        # holding line below says the same thing in a way meant for a person.
        logger.error(
            "Conversation %s: discarded reply that leaked internal reasoning: %r",
            state.get("conversation_id"),
            reply[:200],
        )
        reply = ""
    elif (
        state.get("service_type") in kb_rules.cost_withheld_services()
        # A price question with no service named is answered from the rows of
        # the services whose price we state (PRICE_DIRECT); every figure is
        # still grounded below. Direct hire and a replacement stay withheld.
        and not (options_reply and state.get("service_type") in ENQUIRY_INTENTS and any(
            m.get("service_type") in kb_rules.fee_stated_services()
            for m in state.get("rag_matches") or []))
        and quotes_hiring_package_cost(reply)
    ):
        # Grounded, and still not to be sent. The knowledge base holds the
        # S$14,000-17,500 first-year figure and Form A's $1,568 service fee, so
        # ungrounded_figures waves them through — but a new hire's cost is not
        # put in front of a client before a salesperson has spoken to them
        # (client instruction, 2026-09-04). Salary, levy and the security bond
        # are deliberately not caught; see quotes_hiring_package_cost.
        logger.info(
            "Conversation %s: reply priced the hire — deferring the cost to a consultant",
            state.get("conversation_id"),
        )
        reply = COST_DEFERRAL_REPLY
        token_present = True
        cost_deferred = True
    else:
        # Two sentences. A third almost always turns out to be padding — the
        # explanation after the answer, or the offer of further help — and it is
        # what makes the thread read as a chatbot rather than a consultant.
        #
        # Except on the first message, where the introduction ("I'm Claire, Ming
        # Hwee's AI assistant") is a required sentence that the answer would
        # otherwise push off the end. A first enquiry can arrive here rather than
        # at the collector, and it was going out with no introduction at all.
        first_message = not claire_has_spoken(state.get("history_text") or "")
        # Eight steps plus an opening line and a closing offer. clamp_reply no
        # longer counts a "1." marker as a sentence of its own, so this is eight
        # actual steps rather than four.
        # The rights list: ten lines (four of them two sentences), an opening
        # line, the contact sentences and, on first contact, the introduction.
        reply = clamp_reply(
            reply,
            max_sentences=22
            if rights_question
            else 10
            if process_question
            else 6
            if options_reply
            else 3
            if first_message
            else 2,
        )

    if not reply:
        reply = fallback
        token_present = True

    # The client has not asked anything yet — invite them to, rather than
    # handing an empty enquiry to an agent and going silent. An attachment or a
    # candidate offer is not "nothing asked": a human still has to act on it.
    if (
        token_present
        and intent not in TICKET_ONLY_INTENTS
        and not asks_something(state.get("incoming_text", ""))
    ):
        logger.info(
            "Conversation %s: nothing asked yet, inviting the question instead of handing over",
            state.get("conversation_id"),
        )
        first_contact = not claire_has_spoken(state.get("history_text") or "")
        incoming = state.get("incoming_text", "")
        if first_contact:
            # Rule 1's introduction, which a returning client has already had.
            reply = FIRST_CONTACT_PROMPT
        elif greeting_only(incoming):
            reply = greeting_back(state.get("record_name"))
        else:
            # They announced a question rather than asking one.
            reply = PROMPT_FOR_QUESTION
        return {"reply": reply, "needs_handover": False}

    # Refuse to send a figure that is not in the records, whatever the model says.
    #
    # IDENTITY counts as a record: the licence number and the years in business
    # are our own facts, stated in the prompt. Without it the guard read the
    # 6072 in "MOM Licence 12C6072" as an invented figure and replaced a correct
    # answer to "what services do you provide" with a handover.
    context = state.get("rag_context", "")
    invented = ungrounded_figures(
        reply, context, IDENTITY, state.get("incoming_text", ""),
        call_context.client_figures_text(state),
    )
    if invented:
        logger.warning(
            "Conversation %s: reply quoted ungrounded figure(s) %s — replaced with a handover",
            state.get("conversation_id"),
            invented,
        )
        reply = fallback
        token_present = True
    else:
        # Grounded, and still another nationality's price - or a price where we
        # hold none for hers (guards.guard_nationality_fee, Phase 3 Step 4).
        # Only the cost sentence goes; the rest of the answer stands.
        reply, cut = guard_nationality_fee(
            reply,
            state.get("service_type"),
            nationality_for_fee(
                state.get("collected_info"), state.get("incoming_text"),
                state.get("blocked_topics"), state.get("service_type"),
            ),
            context,
            state.get("history_text", ""),
            matches=state.get("rag_matches") or (),
        )
        if cut:
            logger.warning(
                "Conversation %s: reply quoted another nationality's fee (%r) - "
                "deferring that sentence",
                state.get("conversation_id"),
                cut,
            )

    # A markdown-formatted answer is the model writing from its own knowledge
    # rather than from the records — it produced a plumber directory complete
    # with headings during testing.
    if options_reply:
        # One option per line is how a price list reads on WhatsApp.
        reply = re.sub(r"(?m)^\s*[-*\u2022]\s+", "", reply).replace("**", "")
    if looks_like_document(reply, allow_steps=process_question or options_reply):
        logger.warning(
            "Conversation %s: reply was formatted like a document — replaced with a handover",
            state.get("conversation_id"),
        )
        reply = fallback
        token_present = True

    # Nothing relevant in the knowledge base at all — do not let the model
    # improvise. The bar here is rag_soft_floor, not rag_confidence_floor: a
    # partial match is still our own material and should be used, which is the
    # whole point of having a knowledge base. Conversational turns are exempt:
    # "ok thanks", "are you a bot" and similar never match anything, and handing
    # those to an agent would push most conversations to a human within a
    # message or two. Real unanswered questions are still caught by the handover
    # token, and no figure survives the grounding guard above regardless.
    weak_retrieval = (
        intent not in CHITCHAT_INTENTS
        and asks_something(state.get("incoming_text", ""))
        and not state.get("case_summary")
        # A finished request is answered from the ticket, not the records.
        and not finished
        and float(state.get("rag_best_score") or 0.0) < settings.rag_soft_floor
    )
    # Acknowledged, then passed to a person: the bot cannot open an attachment,
    # and registering a helper needs documents and verification.
    ticket_only = intent in TICKET_ONLY_INTENTS
    needs_handover = (
        bool(state.get("needs_handover")) or token_present or weak_retrieval or ticket_only
    )

    # 29 Dec 2026: what we say about a price we do not state on its own. An
    # answer we hold, so neither a gap offer nor a holding line; the pending
    # intake question follows.
    own_line = _NO_PRICE_LINES.get(state.get("service_type") or "") if price_direct else None
    if (own_line and not state.get("needs_handover")
            and not (cost_deferred and state.get("service_type") == "direct_hiring")
            and (weak_retrieval or token_present or _kb_gap.PROMISES_TO_COME_BACK.search(reply or "")
                 # half the rule ("if she was not placed by us...") is not the rule
                 or (state.get("service_type") == "replacement" and "6 months" not in (reply or "")))):
        return {"reply": with_pending_question(state, own_line, "fee_enquiry"), "needs_handover": False}

    # 28 Dec 2026 (KB_GAP_OFFER_HANDOVER): a question the records do not answer
    # gets the offer to connect them with our team, not a holding line and a
    # bot_confused ticket. A yes raises the one ticket (intent_classifier).
    kb_gap_offer = None
    if (_kb_gap.KB_GAP_OFFER_HANDOVER and not ticket_only and not state.get("needs_handover")
            and not cost_deferred
            and not state.get("case_summary") and not finished and intent not in CHITCHAT_INTENTS
            and intent in KB_QUESTION_INTENTS | {"other"}
            and asks_something(state.get("incoming_text", ""))
            # 29 Dec 2026: a request or a how-to about one of our services is
            # never "I don't have the full details" (KB_GAP_NOT_FOR_SERVICES).
            and not (client_facts.KB_GAP_NOT_FOR_SERVICES
                     and client_facts.service_request(state.get("incoming_text") or ""))
            and (weak_retrieval or token_present or _kb_gap.PROMISES_TO_COME_BACK.search(reply or ""))):
        logger.info("Conversation %s: the records do not answer this - offering our team",
                    state.get("conversation_id"))
        kb_gap_offer = {"question": (state.get("incoming_text") or "").strip()[:500], "pending": None}
        return {"reply": _kb_gap.OFFER, "needs_handover": False, "kb_gap_offer": kb_gap_offer,
                "kb_gaps": [_kb_gap.gap_note(kb_gap_offer["question"])]}

    if weak_retrieval:
        # Nothing in the records supported this, so whatever the model wrote came
        # from its own knowledge. Handing over while still sending that answer
        # would defeat the point of handing over.
        logger.info(
            "Weak retrieval (best=%.2f) on conversation %s — replacing the reply and handing over",
            float(state.get("rag_best_score") or 0.0),
            state.get("conversation_id"),
        )
        reply = fallback

    reply = strip_repeated_opener(reply, *recent_bot_lines(state.get("history_text", "")))

    # Saying the same thing twice running is the clearest sign we are stuck, and
    # the client reads it as not being listened to. Live, 2026-09-03: a job
    # seeker was told "I'll check with the team and come back to you shortly."
    # twice, word for word, and answered "what is something to check with your
    # team". info_collector has guarded against this for a while; this node
    # never did. If we have nothing new to say, vary the wording AND put a
    # person on it — a second identical holding line is not a reply.
    previous = last_bot_line(state.get("history_text") or "")
    if previous and near_duplicate(reply, previous):
        logger.warning(
            "Conversation %s: reply repeated the previous message (%r) — varying it "
            "and handing over",
            state.get("conversation_id"),
            reply[:120],
        )
        reply = holding_reply(state.get("history_text") or "")
        needs_handover = True

    if not needs_handover:
        reply = with_pending_question(state, reply, intent)

    update: dict[str, Any] = {"reply": reply, "needs_handover": needs_handover}
    if needs_handover and not state.get("handover_reason"):
        update["handover_reason"] = {
            MEDIA_INTENT: handover_service.REASON_MEDIA,
            CANDIDATE_INTENT: handover_service.REASON_CANDIDATE,
        }.get(intent, handover_service.REASON_CONFUSED)
    return update
