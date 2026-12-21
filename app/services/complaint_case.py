"""A helper complaint's ticket: raised, kept up to date, and read by the portal.

cb_tickets is the record (migration 0133 of the portal gave it complaint_level).
What has no column goes on captured_info. COMPLAINT_CASE_TABLE also copies each
case into cb_complaint_cases, which is off until
scripts/sql/cb_complaint_cases_001.sql is applied; nothing reads that copy, so the
flow does not depend on it.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any

from app.config import settings
from app.db.supabase import db
from app.services import assignment as assignment_service
from app.services import monitor_events
from app.services import ticket as ticket_service

logger = logging.getLogger(__name__)

# The portal's rule: a dispute value in service_type is what puts a ticket on the
# Complaints tab. Both values qualify; the choice only tells the agent which kind.
_SAFETY_TYPES = {"physical", "sexual", "self_harm", "medical", "confinement"}
# In the tab's own vocabulary: high | medium | low. There is no "urgent".
PRIORITY_BY_LEVEL = {"P1": "high", "P2": "high", "P3": "medium", "P4": "medium"}
RETRY_ATTEMPTS = 3
RETRY_PAUSE_SECONDS = 2.0
_MAX_FOLLOW_UPS = 20

_COMPLAINT_KEYS = (
    "level", "complaint_type", "owner", "facts_in_her_words", "safe_to_chat", "safe_status",
    "best_time_to_contact", "consent_employer_contact", "employer_contact_status",
    "next_followup_date", "level_history",
)
_TRIAGE_KEYS = (
    "stage", "pending", "asked", "answers", "awaiting", "language", "duration",
    "facts_complete", "p1_signs", "last_reply", "short_ref_sent",
)
# 18 Dec 2026 (complaint_triage): when each safety template last went out, whether the
# short "added to your case" line has, whether what happened was asked, and whether the
# reference message is still to come.
_LATER_TRIAGE_KEYS = ("safety_sent", "safety_added", "wh_step", "ref_due", "ref_short", "ref_in_safety",
                      # complaint_triage.COMPLAINT_NAME_FIRST (21 Dec)
                      "name_first", "name_next", "described", "danger",
                      # COMPLAINT_ASK_WHO (21 Dec, second live test): who is writing
                      "who", "who_asked", "who_next", "who_line", "awaiting_who",
                      # COMPLAINT_SAFETY_FIRST_ALWAYS (21 Dec, order change)
                      "name_v2", "close_v2")
TABLE = "cb_complaint_cases"
# 18 Dec 2026 follow-up: a complaint re-graded to a safety type (physical, sexual...)
# is stored as dispute_assault in place of dispute_salary, not beside it (CB-2026-0349
# showed both labels). False = dispute_assault is added beside it, as before.
SAFETY_LABEL_REPLACES = True
_OPEN = ("open", "in_progress")


def service_for(complaint_type: str | None) -> str:
    return "dispute_assault" if complaint_type in _SAFETY_TYPES else "dispute_salary"


# complaint_triage.COMPLAINT_ASK_WHO: asked who is writing and not (yet) told. The report
# is never held back for the answer (fix on 5706353): it is raised marked so.
ROLE_UNKNOWN = "Role unknown — sender didn't say helper or employer"


def description_for(case: dict[str, Any]) -> str:
    kind = (case.get("complaint_type") or "general").replace("_", " ")
    role = (f"{ROLE_UNKNOWN}\n" if case.get("who_asked")
            and case.get("who") not in {"helper", "employer"} else "")
    return (
        f"{role}Helper complaint - {case.get('level')}, {kind}.\n"
        f"In her words: {(case.get('facts_in_her_words') or '').strip()[:1500]}"
    )


def split(case: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """The agent's fields and the flow's fields, as captured_info holds them."""
    complaint = {k: case.get(k) for k in _COMPLAINT_KEYS}
    complaint["owner"] = complaint.get("owner") or "FCC pool"
    triage = {k: case.get(k) for k in _TRIAGE_KEYS}
    # Only once the name question has come up (COMPLAINT_ASK_NAME_ENABLED).
    if case.get("name_step"):
        triage["name_step"] = case["name_step"]
    # 18 Dec 2026: only once a switch has set them, so a case that never touches
    # them is written exactly as before.
    for key in _LATER_TRIAGE_KEYS:
        if key in case:
            triage[key] = case[key]
    return complaint, triage


def _with_name(info: dict[str, Any], case: dict[str, Any]) -> None:
    """Her name where the service flows keep a client's name: captured_info.details."""
    if case.get("full_name"):
        info["details"] = {**(info.get("details") or {}), "full_name": case["full_name"]}


async def raise_ticket(
    conversation: dict[str, Any],
    case: dict[str, Any],
    message: str,
    *,
    contact_type: str | None,
    whatsapp_number: str | None,
    whatsapp_name: str | None,
    transcript: str = "",
    source: str | None = None,
) -> dict[str, Any] | None:
    """The complaint's ticket, retried: a helper's report must not be lost."""
    complaint, triage = split(case)
    captured = {
        "topic_key": ticket_service.HELPER_COMPLAINT,
        **ticket_service.structure_captured(
            {"contact_type": contact_type, "whatsapp_number": whatsapp_number,
             "whatsapp_name": whatsapp_name},
            detail_keys=set(),
        ),
        "complaint": complaint,
        "triage": triage,
    }
    _with_name(captured, case)
    # A complaint raised from a phone call (app/services/call_context.py).
    if source:
        captured["source"] = source
    # assignment.COMPLAINT_ASSIGN_CSO: a CSO in turn; off (or none found) = no agent.
    agent = None
    if assignment_service.COMPLAINT_ASSIGN_CSO:
        agent = await assignment_service.next_cso_agent()
    for attempt in range(RETRY_ATTEMPTS):
        ticket = await ticket_service.create(
            conversation=conversation,
            service_type=service_for(case.get("complaint_type")),
            captured_info=captured,
            assigned_agent_id=agent,
            assignment_rule="round_robin",  # NOT NULL; with no CSO, no agent is assigned
            description=description_for(case),
            complaint_level=case.get("level"),
            priority=PRIORITY_BY_LEVEL.get(case.get("level") or "", "medium"),
            # So a P1 stands out on the Complaints tab until assignment is decided.
            # status stays open, for the reason given in write_through.
            workflow_status="escalated" if case.get("level") == "P1" else None,
        )
        if ticket:
            await _mirror({**case, "ticket_id": ticket.get("id")}, conversation.get("id"), transcript)
            kind = monitor_events.complaint_type(case.get("level"))
            if kind:
                # ADLC: the event log, by level. Fire-and-forget.
                monitor_events.record(kind, conversation_id=conversation.get("id"),
                                      ticket_ref=ticket.get("ticket_number"), level=case.get("level"),
                                      reason=f"complaint raised ({case.get('complaint_type') or 'unknown type'})",
                                      details={"complaint_type": case.get("complaint_type"),
                                               "source": source or "whatsapp"})
            return ticket
        if attempt + 1 < RETRY_ATTEMPTS:
            await asyncio.sleep(RETRY_PAUSE_SECONDS)
    logger.critical(
        "Conversation %s: no complaint ticket after %d attempts (%s)",
        conversation.get("id"), RETRY_ATTEMPTS, case.get("level"),
    )
    return None


async def write_through(case: dict[str, Any], message: str, transcript: str = "") -> None:
    """This message and the case's new state on its ticket. Never raises: the
    message to a helper must not depend on it."""
    ticket_id = case.get("ticket_id")
    if not ticket_id:
        return
    try:
        row = await db.select_one(ticket_service.TABLE, "captured_info, service_type", id=ticket_id)
        if row is None:
            return
        info = dict(row.get("captured_info") or {})
        was_p1 = (info.get("complaint") or {}).get("level") == "P1"
        info["complaint"], info["triage"] = split(case)
        _with_name(info, case)
        if (message or "").strip():
            info["follow_ups"] = [
                *(info.get("follow_ups") or []),
                {"at": datetime.now(timezone.utc).isoformat(), "message": message.strip()[:500]},
            ][-_MAX_FOLLOW_UPS:]
        patch: dict[str, Any] = {
            "captured_info": info,
            "complaint_level": case.get("level"),
            "description": description_for(case),
            "priority": PRIORITY_BY_LEVEL.get(case.get("level") or "", "medium"),
        }
        # Reaching P1 escalates once. Not on every message: an agent may have moved
        # the ticket on since.
        if case.get("urgent") or (case.get("level") == "P1" and not was_p1):
            # "Urgent" in the tab's terms: top priority and the Escalated status.
            # status stays open: in_progress reads as an agent picking it up, which
            # would pause the bot (TICKET_PICKUP_PAUSES).
            patch["priority"] = "high"
            patch["workflow_status"] = "escalated"
        if case.get("level") == "P1" and not was_p1:
            # ADLC: a case that reaches P1 after it was raised is logged like a new P1.
            monitor_events.record("complaint_p1", ticket_ref=case.get("ticket_number"), level="P1",
                                  reason=f"complaint raised to P1 ({case.get('complaint_type') or 'unknown type'})",
                                  details={"complaint_type": case.get("complaint_type"), "raised": True})
        await db.update(ticket_service.TABLE, patch, id=ticket_id)
        service = service_for(case.get("complaint_type"))
        current = list(row.get("service_type") or [])
        if (SAFETY_LABEL_REPLACES and service == "dispute_assault"
                and "dispute_salary" in current):
            relabelled: list[str] = []
            for value in current:
                value = "dispute_assault" if value == "dispute_salary" else value
                if value not in relabelled:
                    relabelled.append(value)
            await db.update(ticket_service.TABLE, {"service_type": relabelled}, id=ticket_id)
        elif service not in current:
            await ticket_service.add_service_type(ticket_id, service)
        await _mirror(case, None, transcript)
    except Exception:  # noqa: BLE001
        logger.exception("Could not update complaint ticket %s", ticket_id)


async def open_ticket(conversation_id: Any) -> dict[str, Any] | None:
    """The open complaint ticket on this conversation, newest first, or None."""
    if conversation_id is None:
        return None
    try:
        rows = await db.select_many(
            ticket_service.TABLE,
            "id, ticket_number, service_type, status, captured_info, created_at",
            limit=50, conversation_id=conversation_id,
        )
    except Exception:  # noqa: BLE001 - nothing found is the old behaviour
        logger.exception("Could not re-read complaint tickets on %s", conversation_id)
        return None
    open_rows = [r for r in rows or [] if r.get("status") in _OPEN
                 and (r.get("captured_info") or {}).get("topic_key") == ticket_service.HELPER_COMPLAINT]
    open_rows.sort(key=lambda r: str(r.get("created_at") or ""))
    return open_rows[-1] if open_rows else None


async def ticket_if_open(ticket_id: Any) -> dict[str, Any] | None:
    """This complaint ticket, while it is still open."""
    try:
        row = await db.select_one(
            ticket_service.TABLE,
            "id, ticket_number, service_type, status, captured_info, created_at", id=ticket_id,
        )
    except Exception:  # noqa: BLE001
        logger.exception("Could not re-read complaint ticket %s", ticket_id)
        return None
    if row and row.get("status") in _OPEN and (
            (row.get("captured_info") or {}).get("topic_key") == ticket_service.HELPER_COMPLAINT):
        return row
    return None


async def _mirror(case: dict[str, Any], conversation_id: Any, transcript: str) -> None:
    """The queryable copy, once its table exists. Off by default."""
    if not settings.complaint_case_table or not case.get("ticket_id"):
        return
    payload = {
        "ticket_id": case["ticket_id"],
        "complaint_type": case.get("complaint_type"),
        "facts_in_her_words": case.get("facts_in_her_words"),
        "safe_to_chat": case.get("safe_to_chat"),
        "safe_status": case.get("safe_status"),
        "best_time_to_contact": case.get("best_time_to_contact"),
        "consent_employer_contact": case.get("consent_employer_contact") or "unknown",
        "employer_contact_status": case.get("employer_contact_status") or "none",
        "next_followup_date": case.get("next_followup_date"),
        "level_history": case.get("level_history") or [],
        "triage_stage": case.get("stage"),
        "triage_pending": case.get("pending"),
        "triage_answers": case.get("answers") or {},
        "transcript": transcript[-20000:],
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    if settings.tenant_id:
        payload["tenant_id"] = settings.tenant_id
    if conversation_id is not None:
        payload["conversation_id"] = conversation_id
    try:
        await db.execute(db.table(TABLE).upsert(payload, on_conflict="ticket_id"))
    except Exception:  # noqa: BLE001 - nothing reads this copy
        logger.exception("Could not copy complaint case %s to %s", case.get("ticket_id"), TABLE)
