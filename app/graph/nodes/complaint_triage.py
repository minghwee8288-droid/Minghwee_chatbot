"""The complaint flow's side effects: the ticket and the message.

The ticket is raised BEFORE the first triage question, so a helper who goes
silent still has a record. It goes to the portal's Complaints tab because its
service_type holds a dispute value (tickets_repo._CB_IS_COMPLAINT, the portal's
rule) and carries the level in complaint_level. Fields with no column live on the
ticket's captured_info, which the portal's drawer shows: "complaint" for the
agent, "triage" for where the flow has got to. Raising a ticket does not pause the
chat, and the ticket has no owner (the FCC pool).

At P1 the message does not wait on the database: 3 seconds, then the template goes
without its reference while the ticket keeps retrying, and the reference follows.
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

from app.config import settings
from app.graph import complaint_templates as templates
from app.graph import complaint_triage as triage
from app.graph import guards
from app.graph.llm import complete
from app.graph.state import ConversationState, conversation_ref, effective_contact_type
from app.services import complaint_case
from app.services import handover as handover_service
from app.services import message as message_service
from app.services import ticket as ticket_service

logger = logging.getLogger(__name__)

P1_TICKET_SECONDS = 3.0
TRANSLATE_SECONDS = 8.0
# An employer's report that the helper hurt them (triage.COMPLAINT_ASK_WHO): its own topic,
# so it is never read as a helper's complaint case.
EMPLOYER_REPORT_TOPIC = "employer_report"
_LATE_TASKS: set[asyncio.Task] = set()
# A P1 ticket still being raised, so her next message waits for it, not a second one.
_RAISING: dict[Any, asyncio.Task] = {}

TRANSLATE_SYSTEM = """Translate this message from a maid agency to a domestic helper into {language}.
Translate only: add nothing, remove nothing and give no advice of your own. Keep these exactly as \
written: the numbers 999 and 995, the letters A&E, any reference like CB-2026-0001, and any phone \
number. Reply with the translation and nothing else."""

P4_SYSTEM = """A domestic helper in Singapore asked a question about herself. Answer it in 1-2 short \
sentences in plain, warm English, from the records below ONLY. Write to her as "you" ("You are \
entitled to at least 1 rest day a week"): the records may be written to an employer, so never write \
"your helper", "the helper", "she" or "her". Give no legal or medical advice, promise no outcome, do \
not tell her to confront anyone, and do not doubt or blame her. If the records do not answer it, \
reply exactly: NO_ANSWER

Records:
{records}"""


_ABOUT_SOMEONE_ELSE = re.compile(
    r"\byour\s+(?:\w+\s+)?(?:helper|maid|fdw|worker)\b|\bthe\s+(?:helper|maid|fdw)\b"
    r"|\b(?:she|her|hers)\b",
    re.IGNORECASE,
)
_AS_AN_AI = re.compile(r"\bas\s+an\s+ai\b", re.IGNORECASE)


def _safe_pending(case: dict[str, Any]) -> bool:
    return bool(triage.P1_PENDING_REPLIES_V2 and case.get("awaiting") == "safe_word")


_WHO_ARE_YOU = re.compile(
    r"\b(?:who\s+are\s+you|are\s+you\s+(?:a\s+)?(?:bot|robot|real|human|person|ai|machine)|"
    r"(?:is\s+this|am\s+i\s+talking\s+to)\s+(?:a\s+)?(?:bot|robot|human|real|person|ai))\b",
    re.IGNORECASE,
)
_WHEN_CONTACT = re.compile(
    r"\b(?:when|will|is|are)\b.{0,40}\b(?:call|contact|reach|help|come|talk|reply|message)\b",
    re.IGNORECASE,
)


def honest_answer(message: str) -> str | None:
    """A short honest answer to a direct question the records do not cover."""
    if _WHO_ARE_YOU.search(message or ""):
        return templates.ANSWER_WHO
    if _WHEN_CONTACT.search(message or ""):
        return templates.ANSWER_WHEN
    return None


def _close_text(case: dict[str, Any], ref: str | None) -> str:
    """The ticket message that goes last. Under COMPLAINT_SAFETY_FIRST_ALWAYS a P2 case
    closes on Thomas's P2 template (its safety questions already asked); otherwise, and
    for P3, the ticket paragraph as before."""
    high = case.get("level") in {"P1", "P2"}
    if (case.get("close_v2") and case.get("level") == "P2"
            and case.get("complaint_type") != "overwork"):
        asked = case.get("asked") or []
        return templates.p2_general(ref, asked_safe=True, asked_chat="Q3" in asked)
    return templates.reference_close(ref, high=high, short=bool(case.get("ref_short")))


def _text_for(kind: str, case: dict[str, Any], ref: str | None) -> str:
    asked = case.get("asked") or []
    if kind == "P1":
        return templates.p1_emergency(ref)
    if kind == "P1_SUICIDE":
        return templates.P1_SUICIDE
    if kind == "P2_SLEEP":
        return templates.p2_sleep(ref, case.get("duration"))
    if kind == "P2_GENERAL":
        return templates.p2_general(ref, asked_safe="Q1" in asked, asked_chat="Q3" in asked)
    if kind == "P3":
        return templates.p3(ref, case.get("complaint_type"), triage.rest_day_span(case))
    if kind == "FOLLOW_BEST_TIME":
        return templates.follow_up(templates.FOLLOW_BEST_TIME, ref)
    if kind == "FOLLOW_SHORT":
        return templates.short_reply(
            ref if case.get("short_with_ref") else None, thanked=bool(case.get("thanked"))
        )
    if kind == "NOT_SAFE":
        return templates.NOT_SAFE_TO_CHAT
    if kind == "FOLLOW_SAFE":
        return templates.follow_up(templates.FOLLOW_SAFE, ref)
    if kind == "FOLLOW_NOT_SAFE":
        return templates.follow_up(templates.FOLLOW_NOT_SAFE, ref)
    if kind == "FOLLOW_SUICIDE_NOW":
        return templates.follow_up(templates.FOLLOW_SUICIDE_NOW, ref)
    if kind == "FOLLOW_OTHER":
        return templates.follow_up(templates.FOLLOW_OTHER, ref)
    if kind == "P3_ADDED":
        return templates.follow_up(templates.P3_ADDED, ref)
    if kind == "P4_TICKET":
        return templates.follow_up(templates.P4_TICKET, ref)
    high = case.get("level") in {"P1", "P2"}
    if kind in {"NAME_SAVED", "PENDING_NAME_SAVED"} and _safe_pending(case):
        thanks = templates.NAME_THANKS.format(name=case.get("full_name") or "")
        return f"{thanks} {templates.SAFE_PENDING_LINE}"
    if kind == "PENDING_NAME_ASK":
        if case.get("full_name"):
            return templates.NAME_HELD.format(name=case["full_name"])
        return templates.NAME_NOT_YET
    if kind == "NAME_SAVED":
        thanks = templates.NAME_THANKS.format(name=case.get("full_name") or "")
        if case.get("ref_closing"):
            return f"{thanks}\n\n{_close_text(case, ref)}"
        return thanks
    # 18 Dec 2026 (complaint_triage.SAFETY_TEMPLATE_ONCE, REFERENCE_LAST, ASK_WHAT_HAPPENED).
    if kind in {"SAFETY_ADDED", "NOT_SAFE_SHORT"}:
        return templates.follow_up(templates.SAFETY_ADDED, ref)
    if kind == "P3_ASK":
        return templates.p3_first(case.get("complaint_type"), triage.rest_day_span(case))
    if kind == "SAFE_ASK_WH":
        lead = (templates.SAFE_LEAD if triage.REFERENCE_LAST
                else templates.follow_up(templates.FOLLOW_SAFE, ref))
        return f"{lead}\n\n{templates.WHAT_HAPPENED}"
    if kind == "SAFE_NAME":
        return templates.SAFE_LEAD
    if kind == "ASK_WH":
        return f"{templates.ASK_WH_LEAD} {templates.WHAT_HAPPENED}"
    if kind == "REF_CLOSE":
        return _close_text(case, ref)
    if kind == "WH_DONE":
        if case.get("ask_name_now"):
            return f"{templates.THANKS_FOR_TELLING} {templates.NAME_QUESTION}"
        if case.get("ref_closing"):
            return f"{templates.THANKS_FOR_TELLING}\n\n{_close_text(case, ref)}"
        return templates.follow_up(templates.FOLLOW_OTHER if high else templates.P3_ADDED, ref)
    # 21 Dec 2026, complaint order change (triage.COMPLAINT_SAFETY_FIRST_ALWAYS): her name
    # (and who is writing) after the safety and hurt questions; what happened after it.
    if kind == "ASK_NAME_V2":
        return templates.NAME_V2_WHO_QUESTION if case.get("who_with_name") else templates.NAME_V2_QUESTION
    if kind == "NAME_THEN_WH":
        name = case.get("full_name")
        lead = f"Thank you, {name}." if name else templates.NAME_V2_LEAD
        if case.get("level") == "P3":
            return f"{lead} {templates.p3_first(case.get('complaint_type'), triage.rest_day_span(case))}"
        return f"{lead} {templates.WHAT_HAPPENED}"
    # 21 Dec 2026 (triage.COMPLAINT_NAME_FIRST).
    if kind == "NAME_FIRST":
        return f"{templates.FIRST_QUESTION_LEAD} {templates.NAME_FIRST_QUESTION}"
    if kind == "NAME_THEN_Q":
        name = case.get("full_name")
        lead = f"Thank you, {name}." if name else "Thank you."
        return f"{lead} {templates.BARE_QUESTIONS.get(case.get('pending') or '', '')}".strip()
    if kind in {"SAFE_DESCRIBED", "P3_DESCRIBED"}:
        lead = templates.SAFE_LEAD if kind == "SAFE_DESCRIBED" else templates.P3.split("\n\n")[0]
        return f"{lead}\n\n{_text_for('WH_DONE', case, ref)}"
    # Second live test, 21 Dec (triage.COMPLAINT_ASK_WHO).
    if kind == "ASK_WHO":
        return templates.ASK_WHO
    if kind == "WHO_HELPER_Q":
        return templates.WHO_HELPER_SAFE
    if kind == "WHO_HELPER_ACK":
        # She said she is the helper (and gave no name): what is still open, asked again.
        if case.get("awaiting") == "safe_word":
            return f"Thank you. {templates.SAFE_PENDING_LINE}"
        pending = templates.BARE_QUESTIONS.get(case.get("pending") or "", "")
        return f"Thank you. {pending}".strip()
    if kind == "QUESTION":
        return templates.question(
            case.get("pending"),
            first=len(asked) <= 1,
            sexual=case.get("complaint_type") == "sexual",
        )
    return ""


def translated_ok(english: str, translated: str) -> bool:
    """999, 995, A&E and any reference survived, or the English goes instead."""
    if not translated.strip():
        return False
    for token in ("999", "995", "A&E"):
        if token in english and token not in translated:
            return False
    return all(ref in translated for ref in guards.TICKET_REFERENCE.findall(english))


async def _in_her_language(text: str, language: str | None) -> str:
    if not text or not language or language.lower() in {"english", "en"}:
        return text
    try:
        translated = await asyncio.wait_for(
            complete(TRANSLATE_SYSTEM.format(language=language), text, temperature=0.0, max_tokens=700),
            TRANSLATE_SECONDS,
        )
    except Exception as exc:  # noqa: BLE001 - the English still gets through
        logger.warning("Could not translate a complaint message (%s) - sending English", type(exc).__name__)
        return text
    translated = (translated or "").strip().strip('"')
    if not translated_ok(text, translated):
        logger.warning("A complaint translation lost a number or the reference - sending English")
        return text
    return translated


async def _kb_answer(state: ConversationState) -> str | None:
    """1-2 short sentences from the records, or None when they do not answer it."""
    from app.graph.nodes.rag_retriever import rag_retriever

    message = state.get("incoming_text") or ""
    found = await rag_retriever({
        **state, "intent": "general_question", "service_type": None,
        "contact_type": "candidate", "detected_contact_type": "candidate",
    })
    records = found.get("rag_context") or ""
    if not found.get("rag_matches") or (found.get("rag_best_score") or 0) < settings.rag_soft_floor:
        return None
    try:
        answer = (await complete(
            P4_SYSTEM.format(records=records), message, temperature=0.2, max_tokens=160
        )).strip().strip('"')
        # The records are often written to an employer. One more try, then a ticket.
        if _ABOUT_SOMEONE_ELSE.search(answer):
            answer = (await complete(
                P4_SYSTEM.format(records=records)
                + '\n\nYou wrote about "her" or "your helper". She is the one asking: write to her as "you".',
                message, temperature=0.2, max_tokens=160,
            )).strip().strip('"')
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not write a P4 answer (%s)", type(exc).__name__)
        return None
    # This reply goes out with no reply guards, and the records are often in bold (replay).
    answer = guards.clamp_reply(re.sub(r"\*+", "", answer), max_sentences=2)
    if _ABOUT_SOMEONE_ELSE.search(answer) or _AS_AN_AI.search(answer):
        return None
    if (not answer or "NO_ANSWER" in answer or templates.FORBIDDEN.search(answer)
            or guards.ungrounded_figures(answer, records, message)):
        return None
    return answer


async def _late_reference(
    create: asyncio.Task, conversation: dict[str, Any], language: str | None
) -> None:
    """A P1 sent without its reference: the follow-up, once the ticket exists."""
    ticket = await create
    number = (ticket or {}).get("ticket_number")
    if not number:
        logger.critical("P1 complaint on conversation %s has no ticket after retries", conversation.get("id"))
        return
    text = guards.references_as_code(templates.REFERENCE_ONLY.format(ref=number))
    try:
        await message_service.send_bot_reply(
            conversation, await _in_her_language(text, language)
        )
    except Exception:  # noqa: BLE001 - the ticket exists; only the reference line was lost
        logger.exception("Could not send the late P1 reference on %s", conversation.get("id"))


def _in_background(coro: Any) -> None:
    task = asyncio.ensure_future(coro)
    _LATE_TASKS.add(task)
    task.add_done_callback(_LATE_TASKS.discard)


async def _ticket_for(
    state: ConversationState, case: dict[str, Any], kind: str, message: str
) -> tuple[str | None, str | None]:
    """(ticket id, number), both None while a P1's is still being raised. An existing
    ticket is written through."""
    if case.get("ticket_id"):
        await complaint_case.write_through(case, message, _transcript(state, message))
        return case["ticket_id"], case.get("ticket_number")

    conversation_id = state.get("conversation_id")
    raising = _RAISING.get(conversation_id)
    if raising is not None:
        ticket = await asyncio.wait_for(asyncio.shield(raising), P1_TICKET_SECONDS)
        if ticket:
            case.update(ticket_id=ticket.get("id"), ticket_number=ticket.get("ticket_number"))
            await complaint_case.write_through(case, message, _transcript(state, message))
            return ticket.get("id"), ticket.get("ticket_number")
        return None, None

    create = asyncio.ensure_future(complaint_case.raise_ticket(
        conversation_ref(state), case, message,
        contact_type=effective_contact_type(state),
        whatsapp_number=state.get("phone"),
        whatsapp_name=state.get("customer_name"),
        transcript=_transcript(state, message),
    ))
    is_p1 = case.get("level") == "P1"
    try:
        ticket = await (asyncio.wait_for(asyncio.shield(create), P1_TICKET_SECONDS) if is_p1 else create)
    except asyncio.TimeoutError:
        _RAISING[conversation_id] = create
        create.add_done_callback(lambda _task: _RAISING.pop(conversation_id, None))
        _in_background(_late_reference(create, conversation_ref(state), case.get("language")))
        return None, None
    ticket = ticket or {}
    return ticket.get("id"), ticket.get("ticket_number")


def _transcript(state: ConversationState, message: str) -> str:
    history = state.get("history_text") or ""
    return f"{history}\nClient: {message}".strip()


async def complaint_triage_node(state: ConversationState) -> dict[str, Any]:
    step = state.get("complaint_step") or {}
    kind = step.get("kind")
    message = step.get("message") or state.get("incoming_text") or ""
    case = dict(step.get("case") or {})
    update: dict[str, Any] = {"complaint_step": None, "reply_is_fixed": True}

    if kind == "P4":
        answer = await _kb_answer(state)
        if answer:
            language = (step.get("assessment") or {}).get("language")
            text = templates.p4(answer)
            # The existing rule: Claire says who she is in her first message.
            if not guards.claire_has_spoken(state.get("history_text") or ""):
                text = f"{templates.INTRO}\n\n{text}"
            return {
                **update,
                "reply": await _in_her_language(text, language),
                "complaint_p4": {"question": message[:500], "answer": answer[:500]},
                "detected_contact_type": "candidate",
            }
        # The records hold no answer: a P4 ticket, as the guidelines say.
        case, _ = triage.open_case(triage.Assessment(
            **{**step.get("assessment", {}), "level": "P4",
               "complaint_type": (step.get("assessment") or {}).get("complaint_type") or "general"}
        ))
        kind = "P4_TICKET"

    if kind == "EMPLOYER_HANDOVER":
        return await _employer_handover(state, case, message, update)
    # Fix on 5706353: a danger opener from an unknown number had safety first; her next
    # reply, whatever it says, gets who is writing (and her name) as its own line, once.
    # Never stacked on the emergency template itself: the reply after it.
    who_line = bool(case.get("who_next") and not step.get("new") and kind
                    and kind not in {"SILENT", "P1", "P1_SUICIDE"})
    if who_line and triage.safety_first_always() and case.get("level") != "P1":
        # Safety first always: who is writing goes with her name (ASK_NAME_V2), unless
        # the case went to P1, where her next reply after that message carries it.
        who_line = False
    who_line_text = None
    if kind == "ASK_NAME_V2" and case.get("who_next"):
        case["who_next"] = None
        case["who_line"] = True
        case["awaiting_who"] = True
        case["who_with_name"] = True
    if who_line:
        case["who_next"] = None
        case["who_line"] = True
        case["awaiting_who"] = True
        if triage.ask_name_enabled() and not case.get("full_name") and not case.get("name_step"):
            case["name_step"] = "asked"
            who_line_text = templates.ASK_WHO_NAME_LINE
        else:
            who_line_text = templates.ASK_WHO_LINE

    # Decided before the ticket is written, so the ticket records that it was asked.
    ask_name = triage.name_due(case, kind, step.get("previous_reply"))
    if ask_name:
        case["name_step"] = "asked"
    # Follow-up on c1750d3 (triage.REFERENCE_LAST_ALL_PATHS): the P1 and P2 templates and
    # the P4 ticket go without their reference, which follows her name or her next
    # message. P2 and P4 only when her name is asked now; the suicide path as before.
    # The P1 message keeps its reference (its closing names it), and the reference
    # message still goes last, after her name.
    hold_reference = triage.REFERENCE_LAST_ALL_PATHS and kind in {"P2_GENERAL", "P4_TICKET"} and ask_name
    if triage.P1_REFERENCE_ONCE and kind == "P1":
        # Decision of 18 Dec 2026: the P1 message carries the reference, and nothing
        # after it does (triage.P1_REFERENCE_ONCE).
        case["ref_in_safety"] = True
        case["ref_due"] = False
    elif hold_reference or (triage.REFERENCE_LAST_ALL_PATHS and kind == "P1"):
        case["ref_due"] = True
        case["ref_short"] = kind != "P4_TICKET"
    # A danger report: safety first, then her name as its own short line after her
    # answer to the safety question (triage.COMPLAINT_NAME_FIRST).
    name_next = (triage.COMPLAINT_NAME_FIRST and case.get("name_next") and kind == "QUESTION"
                 and not step.get("new")
                 and not case.get("full_name") and not case.get("name_step"))
    if name_next:
        case["name_next"] = None
        case["name_step"] = "asked"
    # The danger path (triage.NAME_AFTER_P1): her next reply after the P1 message, whatever
    # it says, gets the name question as its own short line, once.
    name_after_p1 = (triage.NAME_AFTER_P1 and triage.ask_name_enabled()
                     and step.get("previous_reply") == "P1"
                     and kind not in {"P1", "P1_SUICIDE", "PENDING_NAME_ASK", "PENDING_NAME_SAVED",
                                      "NAME_SAVED", "SILENT", None}
                     and not ask_name and not name_next and not who_line
                     and not case.get("full_name") and not case.get("name_step"))
    if name_after_p1:
        case["name_next"] = None
        case["name_step"] = "asked"
    if kind in {"WH_DONE", "SAFE_DESCRIBED", "P3_DESCRIBED"}:
        # The name question, or else the reference message, in this reply.
        case["ask_name_now"] = ask_name
        if not ask_name and case.get("ref_due"):
            case["ref_due"] = False
            case["ref_closing"] = True

    ref_sent_before = bool(case.get("short_ref_sent"))
    if (triage.P2_REFERENCE_ONCE and not hold_reference
            and (kind in triage.CLOSING_KINDS or case.get("ref_closing"))):
        # This reply is the closing message with the reference: recorded BEFORE the
        # ticket is written through, so the next turn's follow-up reads it (the eval's
        # P2 physical case got the number again in "added to your case").
        case["short_ref_sent"] = True
    had_ticket = bool(case.get("ticket_id"))
    ticket_id, number = await _ticket_for(state, case, kind, message)
    case["ticket_id"] = ticket_id or case.get("ticket_id")
    case["ticket_number"] = number or case.get("ticket_number")
    new_ticket = bool(step.get("new") or kind == "P4_TICKET"
                      or (case.get("who_asked") and not had_ticket)) and ticket_id
    if new_ticket:
        await handover_service._log(
            state.get("conversation_id"),
            handover_service.BOT_TO_HUMAN,
            handover_service.REASON_DISPUTE,
            ticket_id=ticket_id,
        )

    # Decision of 18 Dec 2026: after a P1 message, no reply carries the number again.
    later_ref = None if (triage.reference_shown_in_safety(case) and kind != "P1") else number
    if (triage.P2_REFERENCE_ONCE and ref_sent_before and later_ref
            and kind not in triage.CLOSING_KINDS and not case.get("ref_closing")):
        # The closing message has carried the reference (the eval's P2 physical case got
        # it again in the "added to your case" follow-up): a later follow-up says
        # "your case" without the number, as the P1 path does.
        later_ref = None
    if kind == "PENDING_QUESTION":
        # A direct question while "safe" is awaited: the records, else a short honest
        # answer; the "safe" line always follows (P1_PENDING_REPLIES_V2).
        answer = honest_answer(message) or await _kb_answer(state) or templates.ANSWER_NONE
        text = f"{answer} {templates.SAFE_PENDING_LINE}"
        if case.get("pending_danger"):
            # The model read it as a new P1: the 999 line goes with the answer.
            text += " If you are in danger, call 999."
    elif kind == "SAFETY_KB":
        # Her question while "safe" / "not safe" is open: the records, then the safety
        # question again. No answer in the records: the follow-up as before.
        answer = await _kb_answer(state)
        text = (f"{answer}\n\n{templates.SAFETY_REASK}" if answer
                else _text_for("FOLLOW_OTHER", case, later_ref))
    elif kind == "P3_KB":
        # A rights question on an open P3 case: answered from the records.
        answer = await _kb_answer(state)
        text = templates.p4(answer) if answer else _text_for("P3_ADDED", case, later_ref)
    elif hold_reference and kind == "P4_TICKET":
        # Its ticket paragraph is the reference message, after her name.
        text = templates.NAME_QUESTION
    else:
        text = _text_for(kind, case, None if hold_reference else later_ref)
    if case.get("unwell_line"):
        # Hunger or illness alone, very unwell: the 995 line, not the police message.
        text = f"{templates.UNWELL_ONLY}\n\n{text}" if text else templates.UNWELL_ONLY
    for transient in ("ask_name_now", "ref_closing", "pending_danger", "unwell_line", "who_with_name"):
        case.pop(transient, None)
    if triage.P1_PENDING_REPLIES_V2:
        # Never the identical line twice in a row while "safe" is awaited: the second
        # time, "We're here." (the checkpoint's case holds the last line sent).
        before = (state.get("complaint_case") or {}).get("last_text")
        if (text and text == before and _safe_pending(case)
                and kind not in {"P1", "P1_SUICIDE"}):
            text = templates.PENDING_REPEAT
        case["last_text"] = text
    reply = await _in_her_language(text, case.get("language"))

    extra: list[str] = []
    if kind == "P1_SUICIDE" and later_ref:
        extra.append(await _in_her_language(
            templates.REFERENCE_ONLY.format(ref=later_ref), case.get("language")
        ))
    if who_line_text:
        extra.append(await _in_her_language(who_line_text, case.get("language")))
    if name_next or name_after_p1:
        extra.append(await _in_her_language(templates.NAME_FIRST_QUESTION, case.get("language")))
    if (ask_name and kind not in {"WH_DONE", "SAFE_DESCRIBED", "P3_DESCRIBED"}
            and not (hold_reference and kind == "P4_TICKET")):
        # Its own message, after the safe line or the template, which stay as they are.
        extra.append(await _in_her_language(templates.NAME_QUESTION, case.get("language")))

    return {
        **update,
        "reply": reply,
        "extra_replies": extra,
        "reply_must_send": kind in {"P1", "P1_SUICIDE", "FOLLOW_NOT_SAFE", "FOLLOW_SUICIDE_NOW", "NOT_SAFE",
                                    "SAFETY_ADDED", "NOT_SAFE_SHORT"},
        "complaint_case": case,
        "complaint_p4": None,
        "ticket_id": ticket_id or case.get("ticket_id"),
        "ticket_number": number or case.get("ticket_number"),
        "handover_done": bool(ticket_id),
        "detected_contact_type": "candidate",
    }


async def _employer_handover(
    state: ConversationState, case: dict[str, Any], message: str, update: dict[str, Any]
) -> dict[str, Any]:
    """An employer reporting that the helper hurt them (triage.COMPLAINT_ASK_WHO): one
    urgent ticket, no helper templates, the 999/995 line unless they said they are safe."""
    from app.services import assignment as assignment_service

    agent, rule = await assignment_service.resolve_agent(
        intent="dispute_assault", contact_type="employer",
        conversation_id=state.get("conversation_id"),
    )
    captured = {
        "topic_key": EMPLOYER_REPORT_TOPIC,
        **ticket_service.structure_captured(
            {"contact_type": "employer", "whatsapp_number": state.get("phone"),
             "whatsapp_name": state.get("customer_name")},
            detail_keys=set(),
        ),
        "report": {"words": [m for m in (case.get("facts_in_her_words"), message) if m][:2],
                   "safe_status": case.get("safe_status")},
    }
    if case.get("ticket_id"):
        # The report was raised before we knew who was writing (never held back): that
        # ticket becomes the employer's report, so there is still one ticket.
        ticket = {"id": case["ticket_id"], "ticket_number": case.get("ticket_number")}
        try:
            row = await complaint_case.db.select_one(ticket_service.TABLE, "captured_info", id=case["ticket_id"])
            info = {**((row or {}).get("captured_info") or {}), **captured}
            info.pop("triage", None)
            await complaint_case.db.update(ticket_service.TABLE, {
                "captured_info": info, "description": templates.EMPLOYER_REPORT_DESCRIPTION,
                "priority": "high", "service_type": ["dispute_assault"], "complaint_level": None,
            }, id=case["ticket_id"])
        except Exception:  # noqa: BLE001 - the ticket stands; only its relabelling was lost
            logger.exception("Could not relabel complaint %s as an employer report", case["ticket_id"])
    else:
        ticket = await ticket_service.create(
            conversation=conversation_ref(state), service_type="dispute_assault",
            captured_info=captured, assigned_agent_id=agent, assignment_rule=rule,
            description=templates.EMPLOYER_REPORT_DESCRIPTION, priority="high",
        ) or {}
    if ticket.get("id") and not case.get("ticket_id"):  # a converted one was logged when raised
        await handover_service._log(
            state.get("conversation_id"), handover_service.BOT_TO_HUMAN,
            handover_service.REASON_DISPUTE, ticket_id=ticket["id"],
        )
    parts = []
    if case.get("safe_status") != "safe":
        parts.append(templates.EMPLOYER_SAFETY_LINE)
    parts.append(templates.EMPLOYER_HANDOVER)
    if ticket.get("ticket_number"):
        parts.append(f"Your reference number is {ticket['ticket_number']}.")
    text = guards.references_as_code(" ".join(parts))
    return {
        **update,
        "reply": await _in_her_language(text, case.get("language")),
        "extra_replies": [],
        "reply_must_send": True,
        "complaint_case": None,
        "complaint_p4": None,
        "ticket_id": ticket.get("id"),
        "ticket_number": ticket.get("ticket_number"),
        "handover_done": bool(ticket.get("id")),
        "detected_contact_type": "employer",
    }


async def emergency_reply(conversation: dict[str, Any], text: str) -> str | None:
    """A chat a human holds, and a report of harm from a helper or unknown sender.

    One safety message and a complaint ticket, the same words as any other hour.
    No triage: a person has this chat. None for an employer's chat, whose safety
    reply stays what it was.
    """
    if not triage.enabled() or (conversation.get("contact_type") or "").lower() in {
        "employer", "supplier", "partner"
    } or conversation.get("matched_employer_id"):
        return None
    a = await triage.assess(text)
    level = a.level if a.level in {"P1", "P2"} else "P2"
    a.level, a.complaint_type = level, a.complaint_type or "general"
    case, _ = triage.open_case(a)
    case["stage"], case["pending"], case["asked"] = "open", None, []
    ticket = await complaint_case.raise_ticket(
        conversation, case, text,
        contact_type=conversation.get("contact_type") or "unknown",
        whatsapp_number=conversation.get("customer_number"),
        whatsapp_name=conversation.get("customer_name"),
        transcript=f"Client: {text}",
    )
    number = (ticket or {}).get("ticket_number")
    if level == "P1":
        kind = triage._p1_kind(case)
    else:
        kind = "P2_GENERAL"
    english = _text_for(kind, case, number)
    if kind == "P1_SUICIDE" and number:
        english = f"{english}\n\n{templates.REFERENCE_ONLY.format(ref=number)}"
    return guards.references_as_code(await _in_her_language(english, case.get("language")))
