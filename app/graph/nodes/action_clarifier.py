"""Node — ask what a vague action request is about, then raise the ticket.

See app/graph/clarify.py for why (conversation 4443, 2026-10-28). Two turns:

  1. "please send the video here" -> one short message with the one or two
     questions an agent would ask first. Nothing is ticketed yet.
  2. Their answer -> the ticket, with the request, our question and their
     answer on it. If the answer quotes an open ticket's reference, or the
     request is a status question with exactly one open ticket, that ticket
     gets the summary instead and keeps its reference - never a duplicate.
"""

from __future__ import annotations

import logging
from typing import Any

from app.graph import clarify, staff
from app.graph import kb_gap as _kb_gap
from app.graph.guards import claire_has_spoken
from app.graph.reference import add_reference
from app.graph.state import ConversationState, effective_contact_type
from app.services import ticket as ticket_service

logger = logging.getLogger(__name__)

# The topic a clarified request is filed under: a request about their case,
# which is a modifier topic, so with one open ticket it lands on that ticket
# (pick_ticket_to_update) rather than raising a second one.
ACTION_TOPIC = "case_enquiry"

_INTRO = "Hi, I'm Claire, Ming Hwee's AI assistant. "


async def action_clarifier(state: ConversationState) -> dict[str, Any]:
    message = (state.get("incoming_text") or "").strip()
    history = state.get("history_text") or ""

    if state.get("action_answer"):
        pending = state.get("pending_action") or {}
        summary = clarify.summary(pending, message)
        open_tickets = state.get("blocked_topics") or {}
        existing = clarify.ticket_named(message, open_tickets) or (
            clarify.single_open_ticket(open_tickets) if pending.get("kind") == "update" else None
        )
        if existing:
            await ticket_service.add_follow_up(existing["id"], summary)
            logger.info(
                "Conversation %s: clarified %s request added to open ticket %s",
                state.get("conversation_id"), pending.get("kind"), existing.get("ticket_number"),
            )
            return {
                "pending_action": None,
                "needs_handover": False,
                "reply": add_reference(
                    clarify.ADDED_TO_TICKET_REPLY, existing.get("ticket_number"), history
                ),
            }
        logger.info(
            "Conversation %s: clarified %s request - raising a ticket with the answers on it",
            state.get("conversation_id"), pending.get("kind"),
        )
        return {
            "pending_action": None,
            "action_summary": summary,
            "needs_handover": True,
            "handover_reason": "client_requested",
            "reply": clarify.PASSED_ON_REPLY,
        }

    kind = state.get("clarify_action") or "document"
    # 28 Dec 2026 (KB_GAP_OFFER_HANDOVER): the client said yes to our team for
    # a question the records do not answer. One speak-to-staff ticket with the
    # question on it - or the staff ticket already open, never a second one.
    if kind == "kb_gap_connect":
        question = str((state.get("staff_request") or {}).get("reason") or message)
        pending = (state.get("kb_gap_offer") or {}).get("pending")
        existing = (state.get("blocked_topics") or {}).get(ticket_service.SPEAK_TO_STAFF) or {}
        if existing.get("id"):
            await ticket_service.add_follow_up(existing["id"], _kb_gap.summary(question))
            logger.info("Conversation %s: unanswered question added to the open staff ticket %s",
                        state.get("conversation_id"), existing.get("ticket_number"))
            return {"pending_action": None, "kb_gap_offer": None, "staff_request": None,
                    "needs_handover": False,
                    "reply": add_reference(_kb_gap.connected_reply(pending),
                                           existing.get("ticket_number"), history)}
        logger.info("Conversation %s: unanswered question - raising a speak-to-staff ticket",
                    state.get("conversation_id"))
        return {"pending_action": None, "kb_gap_offer": None,
                "action_summary": _kb_gap.summary(question),
                "needs_handover": True, "handover_reason": "client_requested",
                "reply": _kb_gap.connected_reply(pending)}
    # Dec 2026 FIX 4: "I need to talk to Shirley" - one question, one ticket,
    # no intake; then what it is about goes on that ticket (app/graph/staff.py).
    if kind == "staff":
        pending = state.get("staff_request") or {}
        name = pending.get("name")
        intro = "" if claire_has_spoken(history) else _INTRO
        logger.info("Conversation %s: request to speak to %s - raising a ticket",
                    state.get("conversation_id"), name or "our team")
        return {"pending_action": None, "action_summary": staff.summary(name, message),
                "needs_handover": True, "handover_reason": "client_requested",
                "reply": intro + staff.ask_reply(name)}
    if kind == "staff_reason":
        pending = dict(state.get("staff_request") or {})
        name = pending.get("name")
        ticket_id, number = pending.get("ticket_id"), pending.get("ticket_number")
        reply = staff.noted_reply(name)
        if ticket_id:
            await ticket_service.set_captured_fields(ticket_id, {"reason": message[:500]})
            # The description says who and why (live, 16 Dec 2026: it said
            # "asking about their existing case" on a number with no case).
            if ticket_service.SPEAK_TO_STAFF in ticket_service.TICKET_SERVICE_FALLBACK:
                await ticket_service.set_description(
                    ticket_id, ticket_service.staff_description(name, message))
            await ticket_service.add_follow_up(ticket_id, f"What it is about: {message}")
            logger.info("Conversation %s: the reason for speaking to %s saved on %s",
                        state.get("conversation_id"), name or "our team", number)
            return {"staff_request": None, "needs_handover": False,
                    "reply": add_reference(reply, number, history)}
        # The first ticket did not go in: raise it now, with the reason on it.
        return {"staff_request": {**pending, "reason": message[:500]},
                "action_summary": staff.summary(name, message),
                "needs_handover": True, "handover_reason": "client_requested", "reply": reply}
    if kind == "call" and clarify.CALL_REQUEST_DIRECT:
        # A call request (clarify.CALL_REQUEST_DIRECT, 2026-10-29): never a
        # question first, never a topic name. On the open ticket when there is
        # one, else a ticket of its own - handover_executor then writes
        # call_reply with the new number.
        intro = "" if claire_has_spoken(history) else _INTRO
        existing = clarify.latest_open_ticket(state.get("blocked_topics"))
        if existing:
            await ticket_service.add_follow_up(existing["id"], clarify.call_summary(message))
            logger.info("Conversation %s: call request added to open ticket %s",
                        state.get("conversation_id"), existing.get("ticket_number"))
            return {"pending_action": None, "needs_handover": False,
                    "reply": intro + clarify.call_reply(existing.get("ticket_number"))}
        logger.info("Conversation %s: call request - raising a ticket", state.get("conversation_id"))
        return {"pending_action": None, "action_summary": clarify.call_summary(message),
                "needs_handover": True, "handover_reason": "client_requested",
                "reply": intro + clarify.call_reply(None)}
    question = clarify.question(kind, effective_contact_type(state))
    reply = question if claire_has_spoken(history) else _INTRO + question
    return {
        "reply": reply,
        "pending_action": clarify.pending(kind, message, question),
        "needs_handover": False,
    }
