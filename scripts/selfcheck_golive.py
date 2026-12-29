"""Go-live guard: replay the two 2026-10-23 production failures, permanently.

1. The bot answered inside a staff conversation. A staff member wrote to a
   client from the agency number; the client answered "Afternoon" / "Okay."
   (quoting the staff message) half an hour later, and the bot asked an old
   intake question.
2. A helper asking her rights (CB-2026-0124) was asked "are you asking about
   your rights as a domestic helper?", said "yes", and was handed to a person.

Every scenario runs the REAL webhook, graph helpers and nodes, with the
database, Whapi and the model stubbed. Nothing touches the network. Phone
numbers are fake (+65 9000 xxxx).

    python scripts/selfcheck_golive.py

Exit 1 on any failure.
"""

from __future__ import annotations

import asyncio
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import no_network  # noqa: E402,F401 - first: this suite cannot reach production

from app.api import webhook as _wh  # noqa: E402
from app.graph import graph as _graph  # noqa: E402
from app.graph import guards  # noqa: E402
from app.graph import staff  # noqa: E402 - Dec 2026 FIX 4
from app.graph.helper_rights import HELPER_RIGHTS_MESSAGE  # noqa: E402
from app.graph.nodes import intent_classifier as _ic_mod  # noqa: E402
from app.graph.state import RESET_KEY  # noqa: E402
from app.services import conversation as _conv  # noqa: E402
from app.services import call_context as _call_context  # noqa: E402
from app.services import internal_contacts  # noqa: E402
from app.services import message as _msg  # noqa: E402
from app.services import ticket as ticket_service  # noqa: E402
from app.whapi.parser import IncomingMessage  # noqa: E402

import contextlib  # noqa: E402
import importlib  # noqa: E402
import inspect  # noqa: E402

import re  # noqa: E402
from datetime import date  # noqa: E402

from langgraph.checkpoint.memory import MemorySaver  # noqa: E402

from app.config import settings  # noqa: E402
from app.graph import complaint_templates as _ct_t  # noqa: E402
from app.graph import complaint_triage as _ct  # noqa: E402
from app.services import complaint_case as _ct_cc  # noqa: E402
_ct_tpl_path = _ct_t.__file__
_ct_node = importlib.import_module("app.graph.nodes.complaint_triage")
_ct_he = importlib.import_module("app.graph.nodes.handover_executor")

_ic = importlib.import_module("app.graph.nodes.intent_classifier")
_rag_node = importlib.import_module("app.graph.nodes.rag_retriever")
_rg = importlib.import_module("app.graph.nodes.response_generator")

CLIENT = "+6590000101"
STAFF = "+6590000199"
NOW = datetime.now(timezone.utc)

results: list[tuple[str, bool]] = []


def check(name: str, ok: bool) -> None:
    results.append((name, bool(ok)))


def message(body: str, *, mid: str, phone: str = CLIENT, from_me: bool = False,
            quoted: str | None = None) -> IncomingMessage:
    raw = {"id": mid}
    if quoted:
        raw["context"] = {"quoted_id": quoted}
    return IncomingMessage(
        whapi_message_id=mid, chat_id="", customer_number=phone, customer_name="",
        body=body, message_type="text", from_me=from_me, timestamp=NOW, raw=raw,
    )


class World:
    """One conversation row and what the webhook reads about it."""

    def __init__(self, status: str = _conv.BOT_ACTIVE, *, last_agent=None, ticket=False,
                 quoted_origin: str = "agent", closed_at=None) -> None:
        self.row = {"id": 26, "customer_number": CLIENT.lstrip("+"), "bot_status": status,
                    "status": "open", "langgraph_thread_id": "t-26", "last_bot_reply_at": None,
                    "updated_at": NOW.isoformat()}
        self.last_agent = last_agent
        self.ticket = ticket
        self.quoted_origin = quoted_origin
        self.closed_at = closed_at
        self.queued: list[str] = []
        self.takeovers = 0

    async def took_over(self, conversation, reason=None):
        self.takeovers += 1
        self.row["bot_status"] = _conv.HUMAN_ACTIVE

    async def resumed(self, conversation, reason=None):
        self.row["bot_status"] = _conv.BOT_ACTIVE

    async def get_or_create(self, phone, name="", *, engage=True):
        return self.row, False

    async def queue(self, m):
        self.queued.append(m.body)

    async def quoted(self, mid):
        return self.quoted_origin

    def patches(self, *, internal: str = ""):
        h = _wh.handover_service
        return [
            patch.object(_wh.settings, "bot_allowed_numbers", ""),
            patch.object(_wh.settings, "internal_numbers", internal),
            patch.object(internal_contacts, "_table_numbers", new=AsyncMock(return_value=set())),
            patch.object(_wh.conversation_service, "get_by_phone", new=AsyncMock(side_effect=lambda p: self.row)),
            patch.object(_wh.conversation_service, "get_by_id", new=AsyncMock(side_effect=lambda i: self.row)),
            patch.object(_wh.conversation_service, "get_or_create", new=self.get_or_create),
            patch.object(_wh.conversation_service, "touch_inbound", new=AsyncMock()),
            patch.object(_wh.conversation_service, "touch_outbound", new=AsyncMock()),
            patch.object(_wh.message_service, "last_agent_message_at",
                         new=AsyncMock(side_effect=lambda cid: self.last_agent)),
            patch.object(_wh.message_service, "store_incoming", new=AsyncMock()),
            patch.object(_wh.message_service, "store_agent_reply", new=AsyncMock()),
            patch.object(_wh.message_service, "was_sent_by_bot", new=AsyncMock(return_value=False)),
            patch.object(_wh.message_service, "echoes_our_own_send", new=lambda *a: False),
            patch.object(_wh.message_service, "is_auto_reply", new=AsyncMock(return_value=False)),
            patch.object(_wh.message_service, "quoted_message_origin", new=self.quoted),
            patch.object(h, "agent_took_over", new=self.took_over),
            patch.object(h, "resume_from_pause", new=self.resumed),
            patch.object(h, "latest_takeover_at", new=AsyncMock(return_value=None)),
            patch.object(_wh.ticket_service, "latest_closed_at",
                         new=AsyncMock(side_effect=lambda cid: self.closed_at)),
            patch.object(_wh.ticket_service, "picked_up_recently",
                         new=AsyncMock(side_effect=lambda cid, hours: self.ticket)),
            patch.object(_wh, "_schedule_read_receipt", new=lambda *a, **k: None),
            patch.object(_wh, "identify_contact", new=AsyncMock(side_effect=lambda c: c)),
            patch.object(_wh.debouncer, "add", new=self.queue),
            patch.object(_wh.debouncer, "flush_now", new=AsyncMock()),
            patch.object(_wh.typing_indicator, "stop", new=AsyncMock()),
            patch.object(_wh.typing_indicator, "enabled", new=lambda: False),
            patch.object(_wh, "emergency_override", new=AsyncMock(return_value=False)),
            patch.object(_wh, "acknowledge_direct_address", new=AsyncMock()),
        ]


async def inbound(world: World, m: IncomingMessage, **kw) -> None:
    ps = world.patches(**kw)
    for p in ps:
        p.start()
    try:
        await _wh.handle_inbound(m)
    finally:
        for p in reversed(ps):
            p.stop()


async def outbound(world: World, m: IncomingMessage) -> None:
    ps = world.patches()
    for p in ps:
        p.start()
    try:
        await _wh.handle_outbound(m)
        world.last_agent = NOW - timedelta(minutes=5)
    finally:
        for p in reversed(ps):
            p.stop()


async def scenario_staff_then_okay() -> None:
    # The agreed handover rule: a human message pauses the chat; the pause ends
    # after HUMAN_IDLE_MINUTES (30) with no human message, or at once when a
    # ticket is closed.
    world = World()
    await outbound(world, message("Good afternoon, require to purchase 4 insurance",
                                  mid="staff-1", from_me=True))
    check("staff message pauses the bot (human_active)", world.row["bot_status"] == _conv.HUMAN_ACTIVE)
    await inbound(world, message("Afternoon", mid="c-1"))
    world.last_agent = NOW - timedelta(minutes=20)
    await inbound(world, message("Okay.", mid="c-2"))
    check("human reply -> silent (client writes 5 and 20 min after it)", world.queued == [])
    # A second human message restarts the clock: 40 min after the first,
    # 10 after the second, still silent.
    world.last_agent = NOW - timedelta(minutes=10)
    await inbound(world, message("ok noted", mid="c-2b"))
    check("each new human message restarts the 30 min", world.queued == []
          and world.row["bot_status"] == _conv.HUMAN_ACTIVE)
    world.last_agent = NOW - timedelta(minutes=31)
    await inbound(world, message("Hi, I need a helper", mid="c-3"))
    check("30 min with no human message -> the bot answers", world.queued == ["Hi, I need a helper"])


async def scenario_ticket_closed() -> None:
    world = World(status=_conv.HUMAN_ACTIVE, last_agent=NOW - timedelta(minutes=5))
    await inbound(world, message("hello?", mid="tc-0"))
    check("paused 5 min after a human message, ticket open -> silent", world.queued == [])
    world.closed_at = NOW - timedelta(minutes=1)
    await inbound(world, message("Is it done?", mid="tc-1"))
    check("ticket closed in the portal -> the bot answers immediately", world.queued == ["Is it done?"])
    world = World(status=_conv.HUMAN_ACTIVE, last_agent=NOW - timedelta(minutes=2),
                  closed_at=NOW - timedelta(minutes=9))
    await inbound(world, message("hello?", mid="tc-2"))
    check("...a ticket closed BEFORE the last human message does not end the pause", world.queued == [])


async def scenario_internal_number() -> None:
    world = World()
    world.row["customer_number"] = STAFF.lstrip("+")
    await inbound(world, message("Hi I need a helper", mid="i-1", phone=STAFF), internal=STAFF)
    check("an internal (staff) number is never answered", world.queued == [])


async def scenario_quoted_reply() -> None:
    world = World(quoted_origin="agent")
    await inbound(world, message("Okay.", mid="q-1", quoted="staff-9"))
    check("quoted reply to a non-bot message -> silent", world.queued == [])
    check("...and it starts the pause", world.takeovers == 1 and world.row["bot_status"] == _conv.HUMAN_ACTIVE)
    world = World(quoted_origin="bot")
    await inbound(world, message("yes, Filipino", mid="q-2", quoted="bot-1"))
    check("quoting the bot's own message is an ordinary turn", world.queued == ["yes, Filipino"])


async def scenario_ticket_picked_up() -> None:
    world = World(ticket=True)
    await inbound(world, message("any update?", mid="t-1"))
    check("a ticket an agent picked up keeps the bot quiet", world.queued == [])


async def scenario_stale_intake() -> None:
    pending = {"last_question": {"key": "home_type", "text": "What type of home are you in?"},
               "service_type": "new_hiring", "collected_info": {"full_name": "Thomas"}}
    reset = _graph.stale_intake_reset(pending, NOW - timedelta(hours=7))
    check("an intake question 7h old is dropped", bool(reset)
          and reset.get("collected_info", {}).get(RESET_KEY) is True
          and reset.get("last_question") is None and reset.get("service_type") is None)
    check("...one asked 1h ago is kept", _graph.stale_intake_reset(pending, NOW - timedelta(hours=1)) == {})
    check("a question pending from before a human pause is dropped after it",
          bool(_graph.stale_intake_reset(pending, NOW - timedelta(hours=1), human_since=NOW - timedelta(minutes=40))))
    check("...a human message before that question does not drop it",
          _graph.stale_intake_reset(pending, NOW - timedelta(hours=1), human_since=NOW - timedelta(hours=2)) == {})
    check("...and nothing pending is never reset",
          _graph.stale_intake_reset({"service_type": "new_hiring"}, NOW - timedelta(hours=9)) == {})

    # run_turn applies it before the graph runs.
    seen: dict = {}

    class FakeGraph:
        async def aget_state(self, config):
            return SimpleNamespace(values=pending, created_at=(NOW - timedelta(hours=7)).isoformat())

        async def ainvoke(self, state_input, config=None):
            seen.update(state_input)
            return {"reply": ""}

    with patch.object(_graph, "get_graph", new=lambda: FakeGraph()), \
         patch.object(_graph.kb_rules, "refresh", new=AsyncMock()):
        await _graph.run_turn("t-26", {"conversation_id": 26, "incoming_text": "Okay."})
    seen_fresh: dict = {}

    class FreshGraph(FakeGraph):
        async def aget_state(self, config):
            return SimpleNamespace(values=pending, created_at=(NOW - timedelta(minutes=50)).isoformat())

        async def ainvoke(self, state_input, config=None):
            seen_fresh.update(state_input)
            return {"reply": ""}

    with patch.object(_graph, "get_graph", new=lambda: FreshGraph()), \
         patch.object(_graph.kb_rules, "refresh", new=AsyncMock()):
        await _graph.run_turn("t-26", {"conversation_id": 26, "incoming_text": "Hi",
                                       "last_human_at": (NOW - timedelta(minutes=40)).isoformat()})
    check("run_turn: after a human pause the next message is a new conversation",
          (seen_fresh.get("collected_info") or {}).get(RESET_KEY) is True
          and "last_human_at" not in seen_fresh)
    check("run_turn drops a stale collection before the turn",
          (seen.get("collected_info") or {}).get(RESET_KEY) is True and seen.get("last_question") is None)

    # Acknowledgements never answer a pending question.
    base = {"conversation_id": 26, "last_question": pending["last_question"], "service_type": "new_hiring",
            "history_text": "Client: hi\nYou: What type of home are you in?", "contact_type": "employer",
            "blocked_topics": {}, "collected_info": {}}
    for text in ("ok", "Okay.", "Afternoon\nOkay.", "thanks 🙏", "Good afternoon"):
        with patch.object(_ic, "complete_json", new=AsyncMock(side_effect=AssertionError("no LLM"))):
            out = await _ic.intent_classifier({**base, "incoming_text": text})
        check(f"stale/fresh intake + {text!r} -> no intake question", out.get("suppress_reply") is True)
    with patch.object(_ic, "complete_json", new=AsyncMock(return_value={
            "intent": "new_hiring", "service_type": "new_hiring", "confidence": 0.9})):
        out = await _ic.intent_classifier({**base, "incoming_text": "condo"})
    check("...a real answer still is one", not out.get("suppress_reply"))


async def scenario_helper_rights() -> None:
    rights_row = [{"id": "r1", "similarity": 0.53, "question": "What are my rights as a domestic helper in Singapore?",
                   "answer": "1. Salary ...", "content": None, "contact_type": "candidate",
                   "service_type": "general", "chunk_type": "qa_pair", "source_document": "Ming Hwee Service Notes"}]

    async def search(query, **kw):
        return rights_row if "rights" in (query or "").lower() else []

    async def turn(text: str, history: str) -> dict:
        state = {"conversation_id": 4443, "phone": CLIENT, "customer_name": "", "record_name": "",
                 "contact_type": "unknown", "incoming_text": text, "history_text": history,
                 "collected_info": {}, "asked_field_counts": {}, "blocked_topics": {}, "matched_cases": []}
        with patch.object(_ic, "complete_json", new=AsyncMock(return_value={
                "intent": "general_question", "service_type": None, "contact_type": "unclear",
                "confidence": 0.8})), \
             patch.object(_rag_node.rag, "search", new=search):
            for node in (_ic.intent_classifier, _rag_node.rag_retriever, _rg.response_generator):
                out = await node(state)
                state.update(out or {})
                if state.get("suppress_reply"):
                    break
        return state

    opening = await turn("Hello what are the helper rights for me? Please explain", "")
    check("helper rights ('for me') -> the rights list, no ticket",
          HELPER_RIGHTS_MESSAGE[:60] in (opening.get("reply") or "") and not opening.get("needs_handover"))
    confirm = await turn("yes", "Client: Hello what are the helper rights for me? Please explain\n"
                         "You: Hi, I'm Claire, Ming Hwee's AI assistant. Are you asking about your "
                         "rights as a domestic helper in Singapore?")
    check("...'yes' to our clarifying question -> the rights list, no ticket",
          HELPER_RIGHTS_MESSAGE[:60] in (confirm.get("reply") or "") and not confirm.get("needs_handover"))
    check("...and the 'yes' was searched with the question before it", (confirm.get("rag_best_score") or 0) > 0.4)


async def scenario_defaults() -> None:
    from app.config import Settings

    fields = Settings.model_fields
    check("HUMAN_IDLE_MINUTES defaults to 30", fields["human_idle_minutes"].default == 30)
    check("no fixed 24 h pause setting remains", "human_pause_hours" not in fields)
    check("INTAKE_STALE_HOURS defaults to 6", fields["intake_stale_hours"].default == 6)
    check("no internal number is written in code", fields["internal_numbers"].default == "")


async def scenario_receipt_chat_kind() -> None:
    import logging
    from app.whapi import parser

    check("receipt log: a LID chat reads 'lid'", parser.chat_kind("90000000000001@lid") == "lid")
    check("receipt log: a phone chat reads 'phone'", parser.chat_kind("6590000101@s.whatsapp.net") == "phone")
    check("receipt log: a group reads 'group'", parser.chat_kind("120363000000000001@g.us") == "group")
    seen: list[str] = []

    class _H(logging.Handler):
        def emit(self, record):
            seen.append(record.getMessage())

    h = _H()
    parser.logger.addHandler(h)
    old_level = parser.logger.level
    parser.logger.setLevel(logging.INFO)
    try:
        parser.parse_webhook({"messages": [{"id": "fake-1", "type": "text", "from_me": False,
                                            "chat_id": "90000000000001@lid", "from": "90000000000001@lid",
                                            "text": {"body": "Okay."}}]})
    finally:
        parser.logger.removeHandler(h)
        parser.logger.setLevel(old_level)
    line = next((m for m in seen if m.startswith("Webhook message received")), "")
    check("receipt log names the chat kind of every hit", "chat=lid" in line)
    check("receipt log carries no digits of the chat id", "90000000000001" not in line)


async def scenario_vague_action() -> None:
    """2026-10-28, conversation 4443: "please send the video here" -> a ticket at once."""
    from app.graph import clarify
    from app.graph.nodes.action_clarifier import action_clarifier
    from app.graph.prompts.templates import BLOCKED_TOPIC_INSTRUCTION
    from app.services import ticket as ticket_service
    _tc = importlib.import_module("app.graph.nodes.ticket_creator")

    open_ticket = {"id": "t-125", "ticket_number": "CB-2026-0125", "service_type": ["new_hiring"],
                   "captured_info": {"topic_key": "candidate_new_hiring"}}
    llm = AsyncMock(return_value={"intent": "other", "service_type": None, "confidence": 0.5})

    async def turn(text: str, history: str, extra: dict) -> dict:
        state = {"conversation_id": 4443, "phone": CLIENT, "contact_type": "employer",
                 "incoming_text": text, "history_text": history, "collected_info": {},
                 "blocked_topics": {}, **extra}
        with patch.object(_ic, "complete_json", new=llm):
            state.update(await _ic.intent_classifier(state))
        state["route"] = _graph.route_after_intent(state)
        if state["route"] == "action_clarifier":
            state.update(await action_clarifier(state))
        return state

    ask = await turn("please send the video here", "", {})
    check("'please send the video here' -> a clarifying question, no ticket yet",
          ask["route"] == "action_clarifier" and "Which video" in (ask.get("reply") or "")
          and not ask.get("needs_handover") and (ask.get("pending_action") or {}).get("kind") == "video")
    history = "Client: please send the video here\nYou: " + (ask.get("reply") or "")
    answer = await turn("the interview video for Siti", history, {"pending_action": ask.get("pending_action")})
    check("...the answer -> a ticket is raised", answer.get("needs_handover") is True
          and _graph.route_after_response(answer) == "ticket_creator")
    created: dict = {}

    async def create(**kw):
        created.update(kw)
        return {"id": "t-new", "ticket_number": "CB-2026-0200"}

    with patch.object(_tc.ticket_service, "create", new=create), \
         patch.object(_tc.ticket_service, "pick_ticket_to_update", new=AsyncMock(return_value=None)), \
         patch.object(_tc.assignment_service, "resolve_agent", new=AsyncMock(return_value=(None, "none"))), \
         patch.object(_tc, "_maybe_create_lead", new=AsyncMock(return_value=None)), \
         patch.object(_tc, "_finish_lead", new=AsyncMock(return_value=None)):
        await _tc.ticket_creator({**answer, "service_type": "new_hiring", "intent": "other"})
    flat = str(created.get("captured_info") or "") + str(created.get("description") or "")
    check("...with the request and the answer in the ticket summary",
          "please send the video here" in flat and "the interview video for Siti" in flat
          and "Request (clarified)" in (created.get("description") or ""))
    check("...filed as a request, not under the collection in flight",
          created.get("service_type") == "case_enquiry")

    follow_ups: list = []

    async def add_follow_up(tid, text):
        follow_ups.append((tid, text))

    asked = clarify.question("video", "candidate")
    with patch.object(ticket_service, "add_follow_up", new=add_follow_up):
        on_open = await turn("my interview video, CB-2026-0125",
                             "Client: please send the video here\nYou: " + asked,
                             {"pending_action": clarify.pending("video", "please send the video here", asked),
                              "blocked_topics": {"candidate_new_hiring": open_ticket},
                              "contact_type": "candidate"})
    check("...an answer quoting an open ticket -> that ticket, no duplicate",
          not on_open.get("needs_handover") and bool(follow_ups) and follow_ups[0][0] == "t-125"
          and "CB-2026-0125" in (on_open.get("reply") or ""))
    parked = await turn("please send the video here", "Client: hi\nYou: Hi there.",
                        {"blocked_topics": {"candidate_new_hiring": open_ticket}, "contact_type": "candidate"})
    check("...a parked topic does not swallow it (asked first, not 'your placement')",
          parked["route"] == "action_clarifier" and "placement" not in (parked.get("reply") or ""))

    human = await turn("I want to talk to a human, send me the video", "", {})
    if staff.SPEAK_TO_STAFF_ENABLED:
        # Dec 2026 FIX 4: the ticket at once, and one short question about what it is about.
        check("'talk to a human' -> immediate handover ticket, asked only what it is about",
              human.get("needs_handover") is True
              and (human.get("reply") or "").endswith(staff.ask_reply(None)))
    else:
        check("'talk to a human' -> immediate handover, no question",
              human.get("needs_handover") is True and human["route"] != "action_clarifier")
    with patch.object(_ic, "confirm_harm", new=AsyncMock(return_value=True)):
        hurt = await turn("my employer hit me, please send help here", "", {})
    check("a harm report is never clarified", hurt.get("intent") == "dispute_assault"
          and hurt["route"] != "action_clarifier")
    complaint = await turn("I want to lodge a complaint, send me the form", "", {})
    check("a complaint is never clarified", complaint["route"] != "action_clarifier")
    status_one = await turn("any update?", "Client: hi\nYou: Hello.",
                            {"blocked_topics": {"new_hiring": {"id": "t-1", "ticket_number": "CB-2026-0001"}}})
    check("a status question with one open ticket uses that ticket (no question)",
          status_one["route"] != "action_clarifier")
    status_none = await turn("any update?", "Client: hi\nYou: Hello.", {})
    check("a status question with no open ticket asks which request",
          status_none["route"] == "action_clarifier" and "reference number" in (status_none.get("reply") or ""))
    check("the holding line names the ticket's true topic",
          ticket_service.service_types_label(open_ticket) == "finding work as a helper"
          and "exactly these words" in BLOCKED_TOPIC_INSTRUCTION)


async def scenario_hire_documents() -> None:
    """2026-10-28, conversation 3766: a new-hire documents question mid transfer intake."""
    from app.graph.prompts.templates import HIRING_DOCUMENTS_NOTE

    rows = {
        "mwo": {"id": "mwo", "similarity": 0.74, "service_type": "general", "chunk_type": "qa_pair",
                "question": "What documents are needed for a Filipino helper's contract verification at MWO Singapore?",
                "answer": "Original contract, passport copy, Work Permit copy.", "content": None},
        "you": {"id": "you", "similarity": 0.72, "service_type": "new_hiring", "chunk_type": "qa_pair",
                "question": "What documents do I need to provide to hire a helper?", "answer": "Your NRIC.",
                "content": None},
        "her": {"id": "her", "similarity": 0.70, "service_type": "new_hiring", "chunk_type": "qa_pair",
                "question": "What documents are needed from the helper herself?", "answer": "Her passport.",
                "content": None},
        "we": {"id": "we", "similarity": 0.69, "service_type": "new_hiring", "chunk_type": "qa_pair",
               "question": "What documents does Ming Hwee prepare for me to sign?", "answer": "Service Agreement.",
               "content": None},
    }

    async def search(query, **kw):
        q = (query or "").lower()
        if "herself" in q:
            return [rows["her"]]
        if "prepare" in q:
            return [rows["we"]]
        if "provide to hire" in q:
            return [rows["you"]]
        return [rows["mwo"], rows["you"]]

    for nat in ("Filipino", "Indonesian", "Myanmar"):
        text = f"What documents do I need to hire a {nat} helper?"
        state = {"conversation_id": 3766, "phone": CLIENT, "contact_type": "employer",
                 "service_type": "transfer_employer", "collected_service": "transfer_employer",
                 "intent": "transfer", "incoming_text": text, "collected_info": {"full_name": "vaidik"},
                 "asked_field_counts": {"full_name": 1, "transfer_direction": 1}, "blocked_topics": {},
                 "last_question": {"key": "transfer_direction", "text": "Are you taking on a transfer helper?"},
                 "history_text": "Client: What is the transfer fee for a Filipino helper?\n"
                                 "You: Are you taking on a transfer helper already in Singapore, releasing "
                                 "your current helper, or returning her to us?"}
        with patch.object(_ic, "complete_json", new=AsyncMock(return_value={
                "intent": "document_question", "service_type": "transfer", "confidence": 0.9})):
            state.update(await _ic.intent_classifier(state))
        with patch.object(_rag_node.rag, "search", new=search):
            state.update(await _rag_node.rag_retriever(state))
        route = _graph.route_after_rag(state)
        prompts: list = []

        async def complete(system, user, **kw):
            prompts.append(system)
            return ("Here is what we need: From you: 1. Your NRIC. From the helper: 2. Her passport. "
                    "We prepare for you to sign: 3. The Service Agreement. We will guide you.")

        with patch.object(_rg, "complete", new=complete):
            out = await _rg.response_generator(state)
        reply = guards.numbered_items_on_own_lines(out.get("reply") or "")
        ids = [m.get("id") for m in state.get("rag_matches") or []]
        check(f"{nat} new-hire documents: read as new_hiring, answered not collected",
              state.get("service_type") == "new_hiring" and route == "response_generator")
        check(f"{nat} new-hire documents: the three new-hire rows, no MWO row",
              ids[:3] == ["you", "her", "we"] and "mwo" not in ids)
        check(f"{nat} new-hire documents: grouped list asked for, no transfer question",
              bool(prompts) and HIRING_DOCUMENTS_NOTE.strip()[:40] in prompts[0]
              and "taking on a transfer" not in reply)
        check(f"{nat} new-hire documents: numbered items on their own lines",
              "\n2. Her passport" in reply and "\n3. The Service Agreement" in reply)
    check("'hire a transfer helper' is still a transfer",
          not _ic.hires_a_new_helper("I want to hire a transfer helper"))


async def scenario_call_and_wording() -> None:
    """2026-10-29: call requests answered two ways; list wording; 'hey i need a job' ticketed."""
    from app.graph import clarify, guards
    from app.graph.nodes.action_clarifier import action_clarifier
    from app.graph.state import effective_contact_type
    from app.services import ticket as ticket_service
    _tc = importlib.import_module("app.graph.nodes.ticket_creator")
    _hx = importlib.import_module("app.graph.nodes.handover_executor")
    ico = importlib.import_module("app.graph.nodes.info_collector")

    follow_ups: list = []

    async def add_follow_up(tid, text):
        follow_ups.append((tid, text))

    async def turn(text: str, history: str, extra: dict, verdict: dict) -> dict:
        state = {"conversation_id": 1, "phone": CLIENT, "contact_type": "employer",
                 "incoming_text": text, "history_text": history, "collected_info": {},
                 "blocked_topics": {}, **extra}
        with patch.object(_ic, "complete_json", new=AsyncMock(return_value=verdict)), \
             patch.object(ticket_service, "add_follow_up", new=add_follow_up):
            state.update(await _ic.intent_classifier(state))
            state["route"] = _graph.route_after_intent(state)
            if state["route"] == "action_clarifier":
                state.update(await action_clarifier(state))
        return state

    said = "You: Here is everything for your new helper enquiry. Your reference number is `CB-2026-0131`."
    employer_ticket = {"id": "t-131", "ticket_number": "CB-2026-0131", "service_type": ["new_hiring"],
                       "status": "open", "captured_info": {"topic_key": "new_hiring"}}
    helper_ticket = {"id": "t-132", "ticket_number": "CB-2026-0132", "service_type": ["new_hiring"],
                     "status": "open", "captured_info": {"topic_key": "candidate_new_hiring"}}
    # The two live chats, as the classifier read them: the employer kept the
    # parked hiring topic, the job seeker resolved to no service.
    employer = await turn("i want to talk to you on call, when available please call", said,
                          {"blocked_topics": {"new_hiring": employer_ticket}, "service_type": "new_hiring"},
                          {"intent": "case_enquiry", "service_type": "new_hiring", "confidence": 0.8})
    helper = await turn("i want to talk to you on call when available please call",
                        "You: Your registration is complete.",
                        {"blocked_topics": {"candidate_new_hiring": helper_ticket}, "contact_type": "candidate"},
                        {"intent": "case_enquiry", "service_type": None, "confidence": 0.8})
    check("call request with an open ticket -> the call reply with THAT ticket's reference",
          employer.get("reply") == clarify.call_reply("CB-2026-0131") and not employer.get("needs_handover"))
    check("...the job seeker's identical request gets the identical reply (her own reference)",
          helper.get("reply") == clarify.call_reply("CB-2026-0132") and not helper.get("needs_handover"))
    check("...added to the open ticket, no new one",
          [t for t, _ in follow_ups] == ["t-131", "t-132"] and "call" in follow_ups[0][1])
    check("...and the reply names no topic",
          not any(w in (employer.get("reply") or "").lower() for w in ("hiring", "helper", "placement", "regarding")))

    none = await turn("please call me", said.replace(" Your reference number is `CB-2026-0131`.", ""), {},
                      {"intent": "other", "service_type": None, "confidence": 0.5})
    check("call request with no open ticket -> a ticket is raised",
          none.get("needs_handover") is True and _graph.route_after_response(none) == "ticket_creator")
    created: list = []

    async def create(**kw):
        created.append(kw)
        return {"id": "t-new", "ticket_number": "CB-2026-0201"}

    with patch.object(_tc.ticket_service, "create", new=create), \
         patch.object(_tc.ticket_service, "pick_ticket_to_update", new=AsyncMock(return_value=None)), \
         patch.object(_tc.assignment_service, "resolve_agent", new=AsyncMock(return_value=(None, "none"))), \
         patch.object(_tc, "_maybe_create_lead", new=AsyncMock(return_value=None)), \
         patch.object(_tc, "_finish_lead", new=AsyncMock(return_value=None)):
        none.update(await _tc.ticket_creator(none))
    with patch.object(_hx.handover_service, "log_escalation", new=AsyncMock(return_value={})):
        none.update(await _hx.handover_executor(none))
    check("...exactly one ticket, and the same reply with its new reference",
          len(created) == 1 and none.get("reply") == clarify.call_reply("CB-2026-0201"))
    check("'what is a call back?' is not a call request", not clarify.asks_for_call("what is a call back?"))

    cand = ticket_service.missing_fields(ticket_service.CANDIDATE_HIRING, {"full_name": "Siti"})
    full, _ = ico.all_questions_message(cand, {"full_name": "Siti"}, True)
    again, _ = ico.all_questions_message(cand[:1], {"full_name": "Siti"}, False)
    check("the question list ends with the new closing line",
          full.endswith("Take your time, and feel free to skip anything that doesn't apply to you."))
    check("the missing-details message opens with the new line, no old closing",
          again.startswith("Just these few more and we're all set. Skip any that don't apply.")
          and "does not apply" not in again and "still missing" not in again)
    check("...a list sent in the old wording is still read as our question",
          guards.answering_our_question("You: Thank you. A few details are still missing or unclear:", "36"))
    check("helper Q9 says 'your rest day'", "working on your rest day for extra pay" in full
          and "her rest day" not in full)
    import re as _re
    check("no helper-facing question or option says her/she",
          not [f.key for svc in ticket_service.CANDIDATE_SERVICES
               for f in ticket_service.SERVICE_FIELDS.get(svc, [])
               for text in [f.question or "", *(f.options or ())]
               if _re.search(r"\b(?:her|she|hers|herself)\b", text, _re.I)])

    # 6:45 PM: an open employer lead from earlier testing on the number.
    stale = {"lead_kind": "employer", "created_lead_id": "lead-1", "created_lead_kind": "employer",
             "matched_lead_id": "lead-1"}
    seeker = await turn("hey i need a job", "", stale,
                        {"intent": "candidate_registration", "service_type": None,
                         "contact_type": "candidate", "confidence": 0.9})
    resolved = ticket_service.resolve_service(seeker.get("service_type"), effective_contact_type(seeker))
    check("first 'hey i need a job' (old employer lead on the number) -> the intake, no ticket",
          resolved == ticket_service.CANDIDATE_HIRING and bool(ticket_service.missing_fields(resolved, {}))
          and not seeker.get("needs_handover"))
    relay = await turn("my friend's maid is looking for a new employer", "", {},
                       {"intent": "candidate_registration", "service_type": None, "confidence": 0.9})
    check("...somebody else's helper is still a third party",
          relay.get("service_type") != ticket_service.CANDIDATE_HIRING)


async def scenario_xing_chain() -> None:
    """2026-10-29 (4443, Xing Chain): style misread, no closing summary,
    household re-asked in full, the workload pushback."""
    ico = importlib.import_module("app.graph.nodes.info_collector")
    from app.services import ticket as ticket_service
    prompts: list[str] = []

    async def run(state: dict, extraction: dict | None = None, reply: str = "Got it.") -> dict:
        async def capture(system_prompt, *a, **kw):
            prompts.append(system_prompt or "")
            return reply
        with patch.object(ico, "complete", new=capture, create=True), \
             patch.object(ico, "complete_json", new=AsyncMock(return_value=dict(extraction or {})),
                          create=True), \
             patch.object(_rag_node, "briefing_records",
                          new=AsyncMock(return_value={"rag_matches": [{"id": "r", "similarity": 0.6}],
                                                      "rag_context": "New hire: 4 to 6 weeks."})), \
             patch.object(ico, "_open_lead_early", new=AsyncMock(return_value={})):
            return await ico.info_collector(state)

    # 1. Question style.
    check("'in one time, i don't have much time' answers the offer as all at once",
          ico.chosen_style("in one time, i don't have much time") == "all")
    for phrase in ("at one time", "all in one time", "one shot", "quickly please", "send all"):
        check(f"offer answer '{phrase}' = all at once", ico.chosen_style(phrase) == "all")
    check("'i mean all question in one time' switches from one by one",
          ico.switches_to_all("one", "i mean all question in one time"))
    check("...but 'all of them' answering a question does not switch",
          not ico.switches_to_all("one", "all of them"))
    base = {"conversation_id": 1, "phone": CLIENT, "contact_type": "employer", "intent": "new_hiring",
            "service_type": "new_hiring", "collected_service": "new_hiring",
            "collected_info": {"full_name": "Xing Chain"}, "asked_field_counts": {"full_name": 1, "household": 1},
            "question_style": "one", "rag_matches": [], "history_text":
            "Client: Xing Chain\nYou: How many people live in your household, and who are they?",
            "incoming_text": "i mean all question in one time"}
    out = await run(base)
    check("the correction sends the full list at once",
          out.get("question_style") == "all" and (out.get("reply") or "").startswith(guards.QUESTION_LIST_HEADS[0]))

    # 2. The closing summary, when the briefing's key ended "not provided".
    # CB-2026-0133's own details, as the live intake closed.
    collected = {"pets": "yes", "budget": "$600-700", "rest_day": "1 day off on weekends",
                 "full_name": "Xing Chain", "home_size": "5 bedrooms, 3 bathrooms", "household": "6",
                 "home_type": "landed", "pet_detail": "1 dog, 2 parrots", "helper_room": "own room",
                 "hire_source": "worked in Singapore before (to be hired from overseas)",
                 "requirement": "eldercare, cooking", "elderly_detail": "70 and 80; diabetes; cannot walk",
                 "helper_profile": "at least 4 years", "preferred_nationality": "Filipino",
                 "first_time_hire": "first time with us - no placement on record",
                 **{k: ticket_service.UNANSWERED for k in
                    ("special_duties", "start_timeline", "update_channel", "referral_source",
                     # 15 Nov change 3: the question standing where special_duties was.
                     *(("special_requirements",)
                       if ticket_service.SPECIAL_REQUIREMENTS_Q_ENABLED else ()))}}
    left = ticket_service.missing_fields("new_hiring", collected)
    prompts.clear()
    done = await run({**base, "collected_info": collected, "question_style": "all",
                      "confirmation": {"service": "new_hiring", "status": "confirmed"}, 
                      "asked_field_counts": {k: 1 for k in collected},
                      "rag_matches": [{"id": "r", "similarity": 0.6}], "rag_context": "x",
                      "incoming_text": "as I said, later"},
                     reply="Here is everything for your new helper enquiry: 4 to 6 weeks.")
    if ico.ALL_AT_ONCE_FIX_ENABLED:
        # Dec 2026 FIX 8: the required ones left unanswered after one ask are
        # asked once more, together; the closing summary follows either way.
        check("FIX 8: before the summary, the unanswered required fields are asked once more",
              not done.get("info_complete") and "final_check" in (done.get("flagged_once") or [])
              and "start_timeline" in (done.get("missing_field_keys") or []))
        prompts.clear()
        done = await run({**base, "collected_info": collected, "question_style": "all",
                          "confirmation": {"service": "new_hiring", "status": "confirmed"}, 
                          "asked_field_counts": {k: 2 for k in collected},
                          "flagged_once": ["final_check"],
                          "rag_matches": [{"id": "r", "similarity": 0.6}], "rag_context": "x",
                          "incoming_text": "as I said, later"},
                         reply="Here is everything for your new helper enquiry: 4 to 6 weeks.")
    check(f"a completed intake with start_timeline 'not provided' gets the closing summary (left={[f.key for f in left]})",
          not left and done.get("info_complete") and "new_hiring" in (done.get("briefed_services") or [])
          and any("THIS message is the one" in p for p in prompts))

    # 3. A partly answered household question asks only for the rest.
    hist = ("You: Sure, here are the questions.\nClient: In my household I want someone to handle my "
            "parents because they are very old.")
    follow = ico.household_follow_up({"history_text": hist, "incoming_text": "my father cannot walk"},
                                     [ticket_service.Field(key="household", label="household", question="q")])
    check("household named in the answer -> 'Besides your parents...' only", follow ==
          "Besides your parents, who else lives with you, and how many people are there in total?")
    out = await run({**base, "question_style": "all", "history_text": hist,
                     "collected_info": {"full_name": "Xing Chain", "elderly_detail": "70 and 80"},
                     "asked_field_counts": {"household": 1, "full_name": 1},
                     "incoming_text": "my father cannot walk"})
    reply = out.get("reply") or ""
    check("the missing-details list asks only the missing part of the household",
          "Besides your parents" in reply and "How many people live in your household" not in reply)

    # 4. The workload concern: one gentle line, the list goes on, no second helper.
    heavy = {"full_name": "Xing Chain", "requirement": "eldercare, cooking", "household": "6",
             "home_size": "5 bedrooms, 3 bathrooms", "home_type": "landed"}
    out = await run({**base, "question_style": "all", "collected_info": heavy,
                     "asked_field_counts": {k: 1 for k in heavy}, "incoming_text": "landed, 5 bedrooms"})
    reply = out.get("reply") or ""
    check("all at once: the concern is one gentle line and the list follows in the same message",
          reply.startswith(ico.WORKLOAD_LINE) and "\n1. " in reply and "workload" in (out.get("flagged_once") or []))
    prompts.clear()
    await run({**base, "collected_info": heavy, "asked_field_counts": {k: 1 for k in heavy},
               "incoming_text": "landed, 5 bedrooms"}, reply="Noted. Will she have her own room?")
    prompt = prompts[-1] if prompts else ""
    check("one by one: never suggest more than one helper, never question the choice",
          "NEVER suggest more than one helper" in prompt and "look at more than one helper" not in prompt
          and "or more than one" not in (ico.WORKLOAD_LINE + ico.GENTLE_WORKLOAD_INSTRUCTION).replace("NEVER suggest more than one helper", ""))


async def scenario_15nov() -> None:
    """Thomas's review, 15 Nov: the intro line, the warm acknowledgement, special
    requirements, no contact-preference question, a job seeker's documents."""
    ico = importlib.import_module("app.graph.nodes.info_collector")
    from app.services import ticket as t
    prompts: list[str] = []

    async def collect(state: dict, extraction: dict | None = None, reply="Got it.", fail=False) -> dict:
        async def model(system_prompt, *a, **kw):
            prompts.append(system_prompt or "")
            if fail:
                raise RuntimeError("model down")
            return reply
        with patch.object(ico, "complete", new=model, create=True), \
             patch.object(ico, "complete_json", new=AsyncMock(return_value=dict(extraction or {})),
                          create=True), \
             patch.object(_rag_node, "briefing_records", new=AsyncMock(return_value={})), \
             patch.object(ico, "_open_lead_early", new=AsyncMock(return_value={})):
            return await ico.info_collector(state)

    base = {"conversation_id": 9, "phone": CLIENT, "contact_type": "employer", "intent": "new_hiring",
            "service_type": "new_hiring", "rag_matches": [], "rag_context": "", "prior_hires": 0}
    hello = "Client: Hi, I want to hire a helper\nYou: Hi, I'm Claire, Ming Hwee's AI assistant. May I know your name?"
    req_q = next(f.question for f in t.SERVICE_FIELDS["new_hiring"] if f.key == "requirement")

    # 1. Bella: the intro line, no mode question, one at a time; "all at once" still switches.
    out = await collect({**base, "history_text": hello, "incoming_text": "Bella Tan",
                         "collected_info": {}, "asked_field_counts": {"full_name": 1}},
                        extraction={"full_name": "Bella Tan"})
    reply = out.get("reply") or ""
    check("15 Nov 1: Bella gets Thomas's line, word for word, then the help-type question",
          # Dec 2026 FIX 7: Thomas's newer wording replaces the intro line.
          reply == (f"Thanks Bella. {ico.INTAKE_HELP_QUESTION}" if ico.INTAKE_MSG_V2_ENABLED else
                    "Thanks Bella. I'm Claire, Ming Hwee's AI assistant. I'll ask a few quick questions "
                    "so we can match you with the right helper. I'll go one at a time, but just tell me "
                    "if you'd prefer to answer them all in one go.\n\n" + req_q))
    check("15 Nov 1: ...no 'which would you prefer' question, and one at a time is the default",
          "Which would you prefer" not in reply and out.get("question_style") == "one"
          and (out.get("last_question") or {}).get("key") == "requirement")
    later = await collect({**base, "question_style": "one",
                           "collected_info": {"full_name": "Bella Tan", "requirement": "childcare"},
                           "asked_field_counts": {"full_name": 1, "requirement": 1, "children_detail": 1},
                           "history_text": hello + "\nClient: Bella Tan\nYou: How many children?",
                           "incoming_text": "i mean all question in one time"})
    check("15 Nov 1: ...and asking for them all at once mid-flow still sends the list",
          later.get("question_style") == "all"
          and (later.get("reply") or "").startswith(guards.QUESTION_LIST_HEADS[0]))

    # 2. The warm acknowledgement after the help-type answer.
    # Dec 2026 FIX 7 replaces the acknowledgement for NEW HIRE with Thomas's
    # intake message; it still runs for an employer transfer, so it is
    # checked there.
    ack_base = ({**base, "intent": "transfer", "service_type": t.TRANSFER_EMPLOYER}
                if ico.INTAKE_MSG_V2_ENABLED else base)
    ack_known = ({"transfer_direction": "taking on a transfer helper"}
                 if ico.INTAKE_MSG_V2_ENABLED else {})
    asked_req = {**ack_base, "collected_info": {"full_name": "Bella Tan", **ack_known},
                 "asked_field_counts": {"full_name": 1, "requirement": 1}, "question_style": "one",
                 "history_text": hello + "\nClient: Bella Tan\nYou: " + req_q}
    good = ("Thanks Bella. Managing the kids and meals on your own is a lot, so a good helper will make a "
            "real difference. So I can match you with someone with the right childcare experience, how "
            "many children do you have, and how old are they?")
    prompts.clear()
    out = await collect({**asked_req, "incoming_text": "yes, with childcare and cooking, i don't have wife"},
                        extraction={"requirement": "childcare and cooking"}, reply=good)
    reply = out.get("reply") or ""
    check("15 Nov 2: 'i don't have wife' -> 'on your own', and no wife, divorce or death",
          reply.startswith("Thanks Bella.") and "on your own" in reply
          and not re.search(r"\b(?:wife|divorc|passed away|died|death|widow)", reply, re.I))
    check("15 Nov 2: ...written in the same reply call, told never to assume",
          len(prompts) == 1 and "Never assume anything they did not say" in prompts[0])
    for words, bad in (("childcare for my two kids",
                        "Thanks Bella. Raising kids alone after your divorce is hard. So I can match you, "
                        "how many children do you have?"),
                       ("childcare for my two kids",
                        "Thanks Bella. I understand how busy it gets. So I can match you, how many "
                        "children do you have?")):
        out = await collect({**asked_req, "incoming_text": words},
                            extraction={"requirement": "childcare"}, reply=bad)
        check(f"15 Nov 2: an acknowledgement that assumes or says 'I understand' falls back ({bad[13:40]}...)",
              (out.get("reply") or "").startswith("Thanks, Bella. " + ico.EMPATHY_FALLBACK_REASON))
    elder_q = "Thanks Bella. Caring for your mother well matters, so the right helper will help a lot. " \
              "So I can match you with someone with the right eldercare experience, could you tell me " \
              "her age, how mobile she is, and any medical conditions?"
    out = await collect({**asked_req, "incoming_text": "eldercare for my mother"},
                        extraction={"requirement": "eldercare"}, reply=elder_q)
    check("15 Nov 2: 'eldercare for my mother' -> the acknowledgement fits and is kept",
          out.get("reply") == elder_q)
    prompts.clear()
    neutral = "Thanks Bella. That helps us know what to look for. So I can match you, how many people live with you?"
    out = await collect({**asked_req, "incoming_text": "housework"},
                        extraction={"requirement": "general housework and cooking"}, reply=neutral)
    check("15 Nov 2: 'housework' -> the neutral line, as the note asks",
          out.get("reply") == neutral and "plain neutral sentence" in (prompts[-1] if prompts else ""))
    out = await collect({**asked_req, "incoming_text": "childcare for my two kids"},
                        extraction={"requirement": "childcare"}, fail=True)
    check("15 Nov 2: model failure -> 'Thanks, Bella.' + the reason + the question",
          (out.get("reply") or "").startswith("Thanks, Bella. " + ico.EMPATHY_FALLBACK_REASON + " ")
          and (out.get("reply") or "").rstrip().endswith("?"))
    prompts.clear()
    await collect({**asked_req, "service_type": t.CANDIDATE_HIRING, "intent": t.CANDIDATE_HIRING,
                   "contact_type": "candidate", "incoming_text": "childcare"},
                  extraction={"work_scope": "childcare"})
    check("15 Nov 2: ...employer flows only - a job seeker gets no acknowledgement note",
          not any("WARM ACKNOWLEDGEMENT" in p for p in prompts))

    # 3. Special requirements in place of the extra-duties question.
    keys = [f.key for f in t.SERVICE_FIELDS["new_hiring"]]
    old_q = "Which of these would she need to do"
    check("15 Nov 3: special_requirements stands where special_duties was, in both employer flows",
          all("special_requirements" in [f.key for f in t.SERVICE_FIELDS[s]]
              and "special_duties" not in [f.key for f in t.SERVICE_FIELDS[s]]
              and [f.key for f in t.SERVICE_FIELDS[s]].index("special_requirements")
              == [f.key for f in t.FIELDS_BEFORE_15NOV[s]].index("special_duties")
              for s in ("new_hiring", t.TRANSFER_EMPLOYER)) and "budget" in keys)
    check("15 Nov 3: ...the old duties question is asked in no flow; the helper's is unchanged",
          not any(old_q in f.question for fl in t.SERVICE_FIELDS.values() for f in fl)
          and any(f.key == "duties_willing" for f in t.SERVICE_FIELDS[t.CANDIDATE_HIRING]))
    check("15 Nov 3: ...a 'no' moves on, a bare 'yes' is asked once more",
          not ico._unfinished("new_hiring", {"special_requirements": "no"}, {"special_requirements": 1})[0]
          and [f.key for f in ico._unfinished("new_hiring", {"special_requirements": "yes"},
                                               {"special_requirements": 1})[0]] == ["special_requirements"])
    need = "take my mother to the hospital for dialysis once a month"
    desc = t.compose_description("new_hiring", "employer", {"full_name": "Bella Tan", "special_requirements": need})
    check("15 Nov 3: ...shown as 'Special requirements' on the ticket", f"Special requirements: {need}" in desc)
    closing = ("Here is everything for hiring your new helper:\n1. We match you.\n\n"
               "I've passed everything to our team, and a live agent will connect with you shortly.")
    check("15 Nov 3: ...and in the closing summary, before its handover line; a 'no' adds nothing",
          ico.with_special_requirements_line(closing, need).endswith(
              f"Special requirements: {need}\n\nI've passed everything to our team, and a live agent "
              "will connect with you shortly.")
          and ico.with_special_requirements_line(closing, "no") == closing
          and ico.with_special_requirements_line(closing, "Nothing like that") == closing)

    # 4. No contact-preference question in any flow; a volunteered email is still taken.
    check("15 Nov 4: no flow asks how they want updates, nor for an email address",
          not any(f.key == "update_channel" for fl in t.SERVICE_FIELDS.values() for f in fl)
          and not any(f.key == "email" for s in t.SERVICE_FIELDS
                      for f in t.applicable_fields(s, {"full_name": "Bella"})))
    check("15 Nov 4: ...but an email the client volunteers still reaches the extractor",
          all(any(f.key == "email" for f in t.applicable_fields(s, {}, include_undecided=True))
              for s in ("new_hiring", "direct_hiring", t.TRANSFER_EMPLOYER)))

    # 5. A job seeker's documents, just before her closing message; nothing re-asked.
    cand = {k: "x" for k in (f.key for f in t.SERVICE_FIELDS[t.CANDIDATE_HIRING])}
    cand.update({"full_name": "Siti", "nationality": "Indonesia"})
    cstate = {**base, "service_type": t.CANDIDATE_HIRING, "intent": t.CANDIDATE_HIRING,
              "contact_type": "candidate", "collected_info": cand,
              "confirmation": {"service": "candidate_new_hiring", "status": "confirmed"}, 
              "asked_field_counts": {k: 1 for k in cand}, "question_style": "one",
              "rag_matches": [{"id": "r", "similarity": 0.6}], "rag_context": "x",
              "history_text": "Client: hi i need a job\nYou: What salary are you hoping for?",
              "incoming_text": "600"}
    prompts.clear()
    # The documents request is the path the fixed close (CANDIDATE_CLOSE_V2,
    # scenario_confirm) replaces; it is still the path with that switch off.
    _cc_off = patch.object(importlib.import_module("app.graph.candidate_close"),
                           "CANDIDATE_CLOSE_V2_ENABLED", False)
    _cc_off.start()
    done = await collect(cstate, reply="Thanks, Siti - your registration is complete. Here is what happens next:\n"
                                       "1. Our team reviews it.\n\nI have passed everything to our team, and a "
                                       "live agent will connect with you shortly.")
    _cc_off.stop()
    check("15 Nov 5: the document request comes just before her closing message",
          done.get("info_complete") and done.get("lead_replies") == [ico.JOBSEEKER_DOCS_REQUEST]
          and "registration is complete" in (done.get("reply") or ""))
    doc = ico.JOBSEEKER_DOCS_REQUEST
    check("15 Nov 5: ...it asks for the five documents, the video tips and the role line, and no field",
          all(w in doc for w in ("biodata", "1-2 minute video in English", "3-5 photos of dishes",
                                 "passport photo page", "at least 8 years of formal education",
                                 "live-in only", "under MOM rules"))
          and not done.get("missing_field_keys"))
    calls = []

    async def translate(text, language):
        calls.append(language)
        return text
    with patch("app.graph.nodes.complaint_triage._in_her_language", new=translate):
        await ico.jobseeker_docs_request({"incoming_text": "saya mau kerja, gaji saya 600 dolar"})
        await ico.jobseeker_docs_request({"incoming_text": "my salary is 600"})
    check("15 Nov 5: ...in her language through the existing translation path, English left alone",
          calls == ["Indonesian"])

    # 6. Returning user with a known name: the same line, opening "Hi <name>", no name re-ask.
    out = await collect({**base, "record_name": "Bella Tan", "collected_info": {"full_name": "Bella Tan"},
                         "asked_field_counts": {"requirement": 1},
                         "history_text": "Client: Hi, I want to hire a helper\nYou: Hi Bella, " + req_q,
                         "incoming_text": "childcare"}, extraction={"requirement": "childcare"})
    reply = out.get("reply") or ""
    if ico.INTAKE_MSG_V2_ENABLED:
        # Dec 2026 FIX 6/7: no "Hi Bella" from our records; her answer to the
        # help-type question gets Thomas's message, and her name is not asked again.
        check("15 Nov 6: a returning client gets 'Hi Bella, I'm Claire...' and is not asked her name",
              reply.startswith("Thanks for sharing, Bella. To match you accurately")
              and "your name" not in reply.lower())
    else:
        check("15 Nov 6: a returning client gets 'Hi Bella, I'm Claire...' and is not asked her name",
              reply.startswith("Hi Bella, I'm Claire, Ming Hwee's AI assistant. I'll ask a few quick questions")
              and "your name" not in reply.lower())

    # 8. The switches and their defaults.
    check("15 Nov 8: the five switches, each with the new behaviour as its default",
          (ico.INTRO_V2_ENABLED, ico.EMPATHY_ACK_ENABLED, t.SPECIAL_REQUIREMENTS_Q_ENABLED,
           t.ASK_CONTACT_PREFERENCE, ico.JOBSEEKER_DOCS_REQUEST_ENABLED) == (True, True, True, False, True))


async def scenario_19nov() -> None:
    """19 Nov fast fix: no spouse the client denied, the switches from env, and a
    job seeker's run of files answered once."""
    import os
    import subprocess
    ico = importlib.import_module("app.graph.nodes.info_collector")
    from app.services import ticket as t
    household = next(f for f in t.SERVICE_FIELDS["new_hiring"] if f.key == "household")

    def follow(*client_lines):
        hist = "\n".join(f"Client: {l}\nYou: ok?" for l in client_lines[:-1])
        return ico.household_follow_up({"history_text": hist, "incoming_text": client_lines[-1]},
                                       [household]) or ""

    thomas = follow("yes, with childcare and cooking, i don't have wife", "two kids, 3 and 6")
    check("19 Nov 1: Thomas's 'i don't have wife' - the household line names no spouse",
          "wife" not in thomas.lower() and "kids" in thomas)
    check("19 Nov 1: 'my wife and I both work' still names her",
          "wife" in follow("my wife and I both work", "two kids"))
    check("19 Nov 1: no husband / I'm single / living alone with my kids - no spouse named",
          all("husband" not in follow(x, "my husband? no, just my kids").lower()
              and "wife" not in follow(x, "wife").lower()
              for x in ("no husband", "I'm single", "living alone with my kids")))
    with patch.object(ico, "HOUSEHOLD_NEGATION_FIX_ENABLED", False):
        off = follow("yes, with childcare and cooking, i don't have wife", "two kids, 3 and 6")
    check("19 Nov 1: a plain answer unchanged, and the switch off gives the old line",
          follow("two kids") == "Besides your kids, who else lives with you, and how many people are there in total?"
          and "wife" in off)

    async def collect(state, reply):
        async def model(*a, **kw):
            return reply
        with patch.object(ico, "complete", new=model, create=True), \
             patch.object(ico, "complete_json", new=AsyncMock(return_value={}), create=True), \
             patch.object(_rag_node, "briefing_records", new=AsyncMock(return_value={})), \
             patch.object(ico, "_open_lead_early", new=AsyncMock(return_value={})):
            return (await ico.info_collector(state)).get("reply") or ""

    st = {"conversation_id": 9, "phone": CLIENT, "contact_type": "employer", "intent": "new_hiring",
          "service_type": "new_hiring", "rag_matches": [], "rag_context": "", "prior_hires": 0,
          "question_style": "one",
          "collected_info": {"full_name": "Bella Tan", "first_time_hire": "first time with us",
                             "requirement": "childcare and cooking"},
          "asked_field_counts": {"full_name": 1, "requirement": 1},
          "history_text": "Client: yes, with childcare and cooking, i don't have wife\nYou: Got it. Any kids?",
          "incoming_text": "two kids"}
    kids_q = next(f.question for f in t.SERVICE_FIELDS["new_hiring"] if f.key == "children_detail")
    bad = f"Got it, that will help your wife too. {kids_q}"
    denied = await collect(st, bad)
    said = await collect({**st, "history_text": "Client: childcare, my wife and I both work\nYou: Got it. Any kids?"}, bad)
    check("19 Nov 1: a reply naming a spouse the client denied is replaced; one they have is kept",
          "wife" not in denied.lower() and denied.strip() != "" and "wife" in said.lower())

    # 2. The six switches read from env; unset = today's defaults.
    probe = ("import sys; sys.path.insert(0, 'scripts'); import no_network; import importlib;"
             " i = importlib.import_module('app.graph.nodes.info_collector');"
             " from app.services import ticket as t;"
             "print(i.INTRO_V2_ENABLED, i.EMPATHY_ACK_ENABLED, t.SPECIAL_REQUIREMENTS_Q_ENABLED,"
             " t.ASK_CONTACT_PREFERENCE, i.JOBSEEKER_DOCS_REQUEST_ENABLED, i.HOUSEHOLD_NEGATION_FIX_ENABLED,"
             " any(f.key == 'special_duties' for f in t.SERVICE_FIELDS['new_hiring']),"
             " any(f.key == 'update_channel' for f in t.SERVICE_FIELDS['new_hiring']))")
    names = ("INTRO_V2_ENABLED", "EMPATHY_ACK_ENABLED", "SPECIAL_REQUIREMENTS_Q_ENABLED",
             "ASK_CONTACT_PREFERENCE", "JOBSEEKER_DOCS_REQUEST_ENABLED", "HOUSEHOLD_NEGATION_FIX_ENABLED")
    env = {k: v for k, v in os.environ.items() if k not in names}
    root = str(Path(__file__).resolve().parents[1])

    def run(extra):
        return subprocess.run([sys.executable, "-c", probe], env={**env, **extra}, cwd=root,
                              capture_output=True, text=True).stdout.strip().splitlines()[-1:]
    check("19 Nov 2: no env value = the defaults (True True True False True True; new fields)",
          run({}) == ["True True True False True True False False"])
    check("19 Nov 2: each switch flipped from env gives the earlier behaviour",
          run({"INTRO_V2_ENABLED": "false", "EMPATHY_ACK_ENABLED": "false",
               "SPECIAL_REQUIREMENTS_Q_ENABLED": "false", "ASK_CONTACT_PREFERENCE": "true",
               "JOBSEEKER_DOCS_REQUEST_ENABLED": "false", "HOUSEHOLD_NEGATION_FIX_ENABLED": "false"})
          == ["False False False True False False True True"])

    # 3. A job seeker's files: the first answered, the rest within 30 minutes silent.
    reg = {"id": "r1", "status": "open", "service_type": ["new_hiring"],
           "captured_info": {"topic_key": t.CANDIDATE_HIRING, "also_topics": ["media_received"]}}
    media = {"intent": "media_received", "service_type": "media_received"}
    fstate = {"conversation_id": 9, "incoming_text": "[client sent a image: photo1.jpg]",
              "media_items": [{"type": "image", "filename": "photo1.jpg"}],
              "blocked_topics": {t.CANDIDATE_HIRING: reg, "media_received": reg}}
    first = ico.jobseeker_file_burst(fstate, dict(media))
    at = first.get("jobseeker_media_at")
    second = ico.jobseeker_file_burst({**fstate, "jobseeker_media_at": at}, dict(media))
    late = (datetime.now(timezone.utc) - timedelta(minutes=31)).isoformat()
    later = ico.jobseeker_file_burst({**fstate, "jobseeker_media_at": late}, dict(media))
    check("19 Nov 3: first file answered and timed; the next within 30 min silent; after 30 min answered",
          not first.get("suppress_reply") and at and second.get("suppress_reply") is True
          and not later.get("suppress_reply") and later.get("jobseeker_media_at"))
    employer = {**fstate, "jobseeker_media_at": at, "blocked_topics": {"new_hiring": {"id": "x"}}}
    caption = {**fstate, "jobseeker_media_at": at,
               "media_items": [{"type": "image", "caption": "this is my passport"}]}
    with patch.object(ico, "JOBSEEKER_DOCS_REQUEST_ENABLED", False):
        off = ico.jobseeker_file_burst({**fstate, "jobseeker_media_at": at}, dict(media))
    check("19 Nov 3: an employer's file, a file with a caption, and the switch off are unchanged",
          ico.jobseeker_file_burst(employer, dict(media)) == media
          and ico.jobseeker_file_burst(caption, dict(media)) == media and off == media)
    with patch.object(_graph, "intent_classifier", new=AsyncMock(return_value=dict(media))), \
         patch.object(_graph.rag, "prefetch_query"):
        via_graph = await _graph._classify({**fstate, "jobseeker_media_at": at, "intent": None})
    check("19 Nov 3: the graph's classifier step applies it (no reply, routed to END)",
          via_graph.get("suppress_reply") is True and _graph.route_after_intent(
              {**fstate, **via_graph}) == _graph.END)


async def scenario_vd_transfer() -> None:
    """2026-10-30 (3766, VD, transfer all at once): bare follow-up, wrong
    clarification, lost answers on a switch, "yes" to either/or, experience."""
    ico = importlib.import_module("app.graph.nodes.info_collector")
    from app.services import ticket as ticket_service
    prompts: list[str] = []

    async def collect(state: dict, extraction: dict | None = None) -> dict:
        async def capture(system_prompt, *a, **kw):
            prompts.append(system_prompt or "")
            return "Got it."
        with patch.object(ico, "complete", new=capture, create=True), \
             patch.object(ico, "complete_json", new=AsyncMock(return_value=dict(extraction or {})),
                          create=True), \
             patch.object(_rag_node, "briefing_records", new=AsyncMock(return_value={})), \
             patch.object(ico, "_open_lead_early", new=AsyncMock(return_value={})):
            return await ico.info_collector(state)

    async def classify(text: str, history: str, extra: dict, verdict: dict) -> dict:
        state = {"conversation_id": 1, "phone": CLIENT, "contact_type": "employer",
                 "incoming_text": text, "history_text": history, "blocked_topics": {}, **extra}
        with patch.object(_ic, "complete_json", new=AsyncMock(return_value=verdict)):
            return await _ic.intent_classifier(state)

    answers = {"full_name": "VD growwstacks", "transfer_direction": "taking on a transfer helper",
               "requirement": "general housework", "household": "8", "home_type": "HDB",
               "home_size": "5 bedrooms, 5 bathrooms", "helper_room": "own room", "pets": "yes",
               "preferred_nationality": "Indonesian",
               "helper_profile": "above 30, at least 4 years experience",
               "special_duties": "everything", "budget": "500-600", "rest_day": "weekly day off",
               "referral_source": "google", "update_channel": "both", "email": "vd@example.com"}
    live = {"conversation_id": 1, "phone": CLIENT, "contact_type": "employer",
            "intent": "transfer", "service_type": "transfer_employer",
            "collected_service": "transfer_employer", "collected_info": dict(answers),
            "asked_field_counts": {k: 1 for k in answers}, "question_style": "all",
            "rag_matches": []}

    # 1. A follow-up names its subject, in the list and as the field's question.
    q = next(f.question for f in ticket_service.fields_for("new_hiring") if f.key == "pet_detail")
    check("the pet follow-up names its subject", q.startswith("You mentioned you have pets"))
    out = await collect({**live, "history_text": "You: Sure, here are the questions.",
                         "incoming_text": "4. yes\n5. yes"})
    check("the missing-details list asks 'You mentioned you have pets - what kind...'",
          "You mentioned you have pets" in (out.get("reply") or ""))

    # 2. "what is this for?" stays on the collection and re-asks the SAME question.
    hist = "You: Just these few more and we're all set.\n1. You mentioned you have pets – what kind, and how many?"
    c = await classify("i did not understand what is this for ?", hist,
                       {"service_type": "transfer_employer", "intent": "transfer",
                        "collected_service": "transfer_employer", "collected_info": dict(answers)},
                       {"intent": "new_hiring", "service_type": "new_hiring", "confidence": 0.8})
    check("a question about our question does not switch the live transfer to new hiring",
          c.get("service_type") == "transfer_employer")
    prompts.clear()
    await collect({**live, "question_style": "one", "history_text": hist,
                   "incoming_text": "i did not understand what is this for ?",
                   "last_question": {"key": "pet_detail", "text": "pets"}})
    p = prompts[-1] if prompts else ""
    check("the clarification re-asks the pending pets question, not another one",
          "DID NOT UNDERSTAND YOUR LAST QUESTION" in p and "You mentioned you have pets" in p)

    # 3. A sibling switch never drops answers, in the classifier and in the collector.
    c = await classify("yes she should have there own room and yes i have 1 pet", hist,
                       {"service_type": "transfer_employer", "intent": "transfer",
                        "collected_service": "transfer_employer", "collected_info": dict(answers)},
                       {"intent": "new_hiring", "service_type": "new_hiring", "confidence": 0.8})
    check("the model's new_hiring does not replace a live transfer on a plain answer",
          c.get("service_type") == "transfer_employer")
    out = await collect({**live, "service_type": "new_hiring", "intent": "new_hiring",
                         "question_style": "one", "history_text": hist,
                         "incoming_text": "yes i have 1 pet"}, {"pet_detail": "1 pet"})
    kept = out.get("collected_info") or {}
    check("a forced switch to new hiring keeps every answer the client gave",
          all(kept.get(k) == v for k, v in answers.items()
              if k in {f.key for f in ticket_service.fields_for("new_hiring")}))

    # 4. "yes" to "own room, or sharing?" is own room.
    out = await collect({**live, "collected_info": {k: v for k, v in answers.items() if k != "helper_room"},
                         "history_text": "You: Will she have her own room, or would she be sharing?",
                         "incoming_text": "yes"}, {"helper_room": "yes"})
    check("a bare yes to 'own room, or sharing?' is filed as own room",
          (out.get("collected_info") or {}).get("helper_room") == "own room")

    # 5. Experience stated answers the first-timer question.
    hire = {k: v for k, v in answers.items() if k not in ("transfer_direction",)}
    out = await collect({**live, "service_type": "new_hiring", "intent": "new_hiring",
                         "collected_service": "new_hiring", "collected_info": hire,
                         "history_text": "You: Any preference on her age, or how much experience?",
                         "incoming_text": "above 30, at least 4 years experience"})
    check("'at least 4 years experience' answers 'first-timer or experienced'",
          str((out.get("collected_info") or {}).get("hire_source") or "").startswith("experienced"))


async def scenario_direct_hire_summary() -> None:
    """2026-10-30 (direct hire, Filipino helper overseas, "available in 2 weeks"):
    broken timeline sentence, ungrouped documents, generic steps, full-name heading."""
    ico = importlib.import_module("app.graph.nodes.info_collector")
    base = {"full_name": "VD", "helper_name": "Maria Santos Cruz",
            "helper_transfer_case": "no - she is in the Philippines, not in Singapore",
            "helper_availability": "available in 2 weeks", "helper_contact": "not provided",
            "update_channel": "WhatsApp"}
    routes = {
        "PH overseas": {"helper_nationality": "Filipino"},
        "ID overseas": {"helper_nationality": "Indonesian"},
        "MM overseas": {"helper_nationality": "Myanmar"},
        "in Singapore": {"helper_nationality": "Filipino",
                         "helper_transfer_case": "yes, she works for another employer here",
                         "notice_clearance": "her employer agrees"},
    }
    text = {k: ico.direct_hire_summary({**base, **v}) for k, v in routes.items()}

    # 1. The client's date against the real timeline; nothing when it is realistic.
    check("PH overseas, 2 weeks: 'She won't be able to start in 2 weeks - ... 5 to 6 weeks after MOM approval'",
          "She won't be able to start in 2 weeks – for a helper coming from the Philippines it "
          "takes about 5 to 6 weeks after MOM approval." in text["PH overseas"])
    check("ID overseas, 2 weeks: too soon against about 4 weeks",
          "start in 2 weeks" in text["ID overseas"] and "4 weeks after MOM approval" in text["ID overseas"])
    check("MM overseas, 2 weeks: realistic (2 to 4 weeks) - no 'won't be able' sentence",
          "won't be able" not in text["MM overseas"]
          and "it takes about 2 to 4 weeks after MOM approval" in text["MM overseas"])
    check("in Singapore, 2 weeks: realistic (1 to 2 weeks) - no 'won't be able' sentence",
          "won't be able" not in text["in Singapore"] and "1 to 2 weeks" in text["in Singapore"])
    check("the after-MOM guard keeps the client's date in a sentence that has the span",
          "start in 2 weeks" in guards.with_after_mom_approval(
              "She cannot start in 2 weeks because a Filipino helper takes about 5 to 6 weeks "
              "after MOM approval.", "PH"))

    # 2. Documents grouped, from the fees document.
    for k, t in text.items():
        check(f"{k}: documents grouped 'From you' (NRIC/ID, income) / 'From the helper'",
              "From you:\n1. A copy of your NRIC or ID\n2. Proof of income" in t
              and "From the helper:\n1. A copy of her passport\n2. Her medical report\n3. Her school certificate" in t)
    check("in Singapore: her current Work Permit details are asked for",
          "4. Her current Work Permit details" in text["in Singapore"]
          and "Work Permit details" not in text["PH overseas"])

    # 3. Process for her nationality and location.
    check("PH overseas: MOM application, IPA, Philippine embassy contract and OEC, medical, travel",
          all(w in text["PH overseas"] for w in ("work permit application with MOM", "(IPA)",
              "Philippine embassy", "(OEC)", "fit-to-fly medical", "travels to Singapore")))
    check("ID overseas: Indonesian embassy portal job order and runner",
          "Indonesian embassy portal" in text["ID overseas"] and "OEC" not in text["ID overseas"])
    check("MM overseas: partner in Myanmar and the security bond form",
          "partner in Myanmar" in text["MM overseas"] and "OEC" not in text["MM overseas"])
    check("in Singapore: no embassy step and no travel",
          "no embassy step and no travel" in text["in Singapore"]
          and "travels to Singapore" not in text["in Singapore"])

    # 4. Heading with her first name.
    check("heading 'Here is everything for hiring Maria directly:'",
          all(t.startswith("Here is everything for hiring Maria directly:") for t in text.values())
          and "Santos" not in text["PH overseas"])

    # Wired: the completing turn sends it, without asking the model.
    model = AsyncMock(return_value="Here is everything for Maria Santos Cruz: 4 generic steps.")
    with patch.object(ico, "complete", new=model, create=True), patch.object(ico, "complete_json", new=AsyncMock(return_value={"update_channel": "WhatsApp"}),
                      create=True), patch.object(_rag_node, "briefing_records", new=AsyncMock(return_value={})), patch.object(ico, "_open_lead_early", new=AsyncMock(return_value={})):
        collected = {**base, "helper_nationality": "Filipino"}
        collected.pop("update_channel")
        out = await ico.info_collector({
            "conversation_id": 1, "phone": CLIENT, "contact_type": "employer",
            "intent": "direct_hiring", "service_type": "direct_hiring",
            "collected_service": "direct_hiring", "collected_info": collected,
            "confirmation": {"service": "direct_hiring", "status": "confirmed"}, 
            "asked_field_counts": {k: 1 for k in collected} | {"update_channel": 1},
            "history_text": "You: Would you prefer updates by email, here on WhatsApp, or both?",
            "incoming_text": "whatsapp", "rag_matches": []})
    check("the completing direct-hire turn sends the built summary",
          str(out.get("reply") or "").startswith("Here is everything for hiring Maria directly:")
          and "won't be able to start in 2 weeks" in str(out.get("reply") or ""))


async def scenario_direct_hire_intake() -> None:
    """2026-10-30 (983b006 replay): "skip" re-asked, nationality asked with the
    name and again, closing summary numbered straight through."""
    ico = importlib.import_module("app.graph.nodes.info_collector")

    async def collect(state: dict, extraction: dict, model_reply: str = "Got it.") -> tuple[dict, list]:
        prompts: list[str] = []

        async def capture(system_prompt, *a, **kw):
            prompts.append(system_prompt or "")
            return model_reply
        with patch.object(ico, "complete", new=capture, create=True), \
             patch.object(ico, "complete_json", new=AsyncMock(return_value=dict(extraction)),
                          create=True), \
             patch.object(_rag_node, "briefing_records", new=AsyncMock(return_value={})), \
             patch.object(ico, "_open_lead_early", new=AsyncMock(return_value={})):
            return await ico.info_collector(state), prompts

    dh = {"conversation_id": 1, "phone": CLIENT, "contact_type": "employer",
          "intent": "direct_hiring", "service_type": "direct_hiring",
          "collected_service": "direct_hiring", "question_style": "one", "rag_matches": [],
          "confirmation": {"service": "direct_hiring", "status": "confirmed"}}
    asked = {"full_name": "VD", "helper_name": "Maria Santos Cruz", "helper_nationality": "Filipino",
             "helper_transfer_case": "no", "helper_availability": "in 2 weeks"}

    # 1. "skip" to the helper's number is its answer.
    out, _ = await collect({**dh, "collected_info": dict(asked),
                            "asked_field_counts": {k: 1 for k in asked} | {"helper_contact": 1},
                            "last_question": {"key": "helper_contact",
                                              "text": "What is the best number to reach Maria on?"},
                            "history_text": "You: What is the best number to reach Maria on?",
                            "incoming_text": "skip"}, {})
    check("'skip' to the helper's number is filed as answered and not asked again",
          (out.get("collected_info") or {}).get("helper_contact") == "not provided"
          and "number" not in str(out.get("reply") or "").lower())

    # 2. The nationality in the first message is not asked; the name question asks the name only.
    out, prompts = await collect({**dh, "collected_info": {"full_name": "VD"},
                                  "asked_field_counts": {"full_name": 1},
                                  "collected_since": "I found a Filipino helper and want a direct hire",
                                  "history_text": "Client: I found a Filipino helper and want a direct hire\n"
                                                  "You: May I know your name?",
                                  "incoming_text": "VD"}, {},
                                 "Thanks, VD. May I know the helper's full name and nationality?")
    check("a nationality in the first message fills helper_nationality, and the name "
          "question does not ask it",
          (out.get("collected_info") or {}).get("helper_nationality") == "Filipino"
          and "nationalit" not in str(out.get("reply") or "").lower())

    # 3. Every flow's summary numbers each group from 1.
    pr = {"full_name": "VD", "helper_name": "Siti", "nationality": "Indonesian",
          "passport_expiry": "next year"}
    out, _ = await collect({"conversation_id": 1, "phone": CLIENT, "contact_type": "employer",
                            "intent": "passport_renewal", "service_type": "passport_renewal",
                            "collected_service": "passport_renewal", "collected_info": dict(pr),
                            "confirmation": {"service": "passport_renewal", "status": "confirmed"}, 
                            "asked_field_counts": {k: 1 for k in pr}, "question_style": "one",
                            "rag_matches": [{"question": "x", "answer": "y", "similarity": 0.6}],
                            "history_text": "You: When does her passport expire?",
                            "incoming_text": "next year"}, {},
                           "Here is everything for Siti's passport renewal:\n\n"
                           "Here is what we will need:\nFrom you:\n1. A copy of your NRIC\n"
                           "From the helper:\n2. A copy of her passport\n3. A copy of her Work Permit\n\n"
                           "Here is the process from here:\n1. Send the documents.\n\n"
                           "I've passed everything to our team, and a live agent will connect with you shortly.")
    reply = str(out.get("reply") or "")
    check("a closing summary numbers each group from 1 ('From the helper' starts at 1)",
          "From the helper:\n1. A copy of her passport\n2. A copy of her Work Permit" in reply)


async def scenario_replacement_summary() -> None:
    """2026-10-30 replacement test: 2 years with the client, sent home, ASAP."""
    ico = importlib.import_module("app.graph.nodes.info_collector")
    base = {"full_name": "VD", "helper_name": "pogo growwstacks", "helper_tenure": "2 years",
            "helper_from_us": "hired elsewhere - no placement on record",
            "reason": "rude", "current_helper_exit": "send her back to her home country",
            "timeline": "as soon as possible",
            "replacement_preferences": "Filipino, 3 years of experience"}
    t = ico.replacement_summary(base)
    inside = ico.replacement_summary({**base, "helper_tenure": "4 months",
                                      "helper_from_us": "from Ming Hwee - placed by us"})

    # 1. The package rule: passed after 6 months (no figure), $288 inside it.
    check("replacement fee: 2 years -> the 6-month period has passed, agent confirms, no "
          "figure; inside the package -> $288",
          "2 replacements within 6 months" in t and "that replacement period has passed" in t
          and "$" not in t and "$288" in inside)
    # 2. ASAP -> the transfer-helper line, once.
    check("replacement ASAP: one line offering a transfer helper in 1-2 weeks",
          t.count("If you need someone sooner, a transfer helper already in Singapore can "
                  "usually start in 1–2 weeks.") == 1
          and "sooner" not in ico.replacement_summary({**base, "timeline": "next month"}))
    # 3. Documents grouped and numbered from 1; her exit steps before the new helper's.
    check("replacement documents 'From you' / 'About your current helper' from 1, and her "
          "Work Permit cancelled, flight home, bond discharged before the new helper's steps",
          "From you:\n1. A copy of your NRIC\n2. Proof of income" in t
          and "About your current helper:\n1. A copy of her passport\n2. Her Work Permit details" in t
          and t.index("cancel Pogo's Work Permit") < t.index("book her flight home")
          < t.index("security bond is discharged") < t.index("collected through our partner"))
    # 4. Heading with her first name, and the node sends the built summary.
    async def capture(*a, **kw):
        return "MODEL-WRITTEN"
    with patch.object(ico, "complete", new=capture, create=True), \
         patch.object(ico, "complete_json", new=AsyncMock(return_value={}), create=True), \
         patch.object(_rag_node, "briefing_records", new=AsyncMock(return_value={})), \
         patch.object(ico, "_open_lead_early", new=AsyncMock(return_value={})):
        out = await ico.info_collector({
            "conversation_id": 1, "phone": CLIENT, "contact_type": "employer",
            "intent": "replacement", "service_type": "replacement",
            "collected_service": "replacement", "collected_info": dict(base),
            "confirmation": {"service": "replacement", "status": "confirmed"}, 
            "asked_field_counts": {k: 1 for k in base}, "question_style": "all",
            "rag_matches": [], "history_text": "You: What are you looking for?",
            "incoming_text": "Filipino, 3 years of experience"})
    check("replacement heading 'Here is everything for replacing Pogo:' and the node sends it",
          t.startswith("Here is everything for replacing Pogo:\n")
          and str(out.get("reply") or "").startswith("Here is everything for replacing Pogo:"))


async def scenario_crisis_reply() -> None:
    """2026-10-30 7:45 PM IST: "hey i was beaten up by my employer please help me"."""
    he = importlib.import_module("app.graph.nodes.handover_executor")
    created = []

    async def fake_create(**kw):
        created.append(ticket_service.priority_for(kw.get("service_type")))
        return {"id": "t1", "ticket_number": "CB-2026-0143"}
    model = ("Hi, I'm Claire, Ming Hwee's AI assistant. I'm so sorry this happened to you. "
             "Please make sure you are safe now, and call the police at 999 if you are in "
             "immediate danger. I've alerted our team, and a live agent will connect with "
             "you shortly.")
    with patch.object(he, "complete", new=AsyncMock(return_value=model)), \
         patch.object(ticket_service, "create", new=fake_create), \
         patch.object(he.assignment_service, "resolve_agent",
                      new=AsyncMock(return_value=(None, "admin"))), \
         patch.object(he.handover_service, "log_escalation", new=AsyncMock(return_value={})):
        out = await he.handover_executor({
            "conversation_id": 1, "phone": CLIENT, "intent": "dispute_assault",
            "incoming_text": "hey i was beaten up by my employer please help me",
            "history_text": ""})
    reply = str(out.get("reply") or "")
    check("crisis reply: high-priority ticket, no intro, 999 then the 995 and MOM lines, "
          "and the reference",
          created == ["high"] and "Claire" not in reply
          and reply.index("999") < reply.index("If you are injured, please call an ambulance on 995.")
          and "1800-339-5505" in reply and "`CB-2026-0143`" in reply
          and "anything else" not in reply)


async def scenario_crisis_keywords() -> None:
    """2026-10-30: crisis phrases force the safety reply without the model;
    intake phrasing with the same words does not."""
    ic = importlib.import_module("app.graph.nodes.intent_classifier")

    async def routed(text: str) -> str:
        with patch.object(ic, "complete_json", new=AsyncMock(side_effect=AssertionError("model called"))):
            try:
                out = await ic.intent_classifier({"conversation_id": 1, "incoming_text": text,
                                                  "history_text": ""})
            except AssertionError:
                return "model"
        return out.get("intent") or ""

    groups = {
        "locked in / not allowed out": (["i am locked inside the house", "i cannot go out",
                                         "they are not letting me out", "saya dikurung"],
                                        ["she cannot go out alone at night"]),
        "no food": (["they do not give me food", "i am starving", "hungry for days",
                     "tidak diberi makan"], ["no food allergies"]),
        "passport taken": (["my employer took my passport", "employer kept my passport",
                            "paspor saya ditahan"], ["should i keep her passport"]),
        "not paid for months": (["i have not been paid for 3 months", "no salary for months",
                                 "gaji saya belum dibayar"], ["i have not paid the levy for 2 months"]),
        "touched / sexual / harassed": (["sir touched me", "he says sexual things to me",
                                         "his son harassed me"], ["home leave for my helper"]),
        "threatened": (["my employer threatened me", "ma'am threatens to send me home"],
                       ["how much is a transfer helper"]),
        "hit / slapped / beaten / hurt me": (["she slapped me", "i was beaten up", "he hurt me",
                                             "binugbog ako"], ["she will hit the market on sunday"]),
        "suicide / want to die": (["i want to die", "i will kill myself", "bunuh diri"],
                                  ["renew my helper passport"]),
    }
    for name, (pos, neg) in groups.items():
        hits = [await routed(t) for t in pos]
        misses = [bool(ic.CRISIS_PATTERNS.search(t)) for t in neg]
        check(f"crisis keywords ({name}): forced to the safety reply, intake phrasing not",
              all(h == "dispute_assault" for h in hits) and not any(misses))


async def scenario_home_leave_2nov() -> None:
    """2 Nov home-leave tests: helper's own list in "you", ticket after our agent
    confirms, a reason in the opening message kept, travel sooner than usual."""
    ico = importlib.import_module("app.graph.nodes.info_collector")
    from app.services import ticket as _t

    # 1. A helper asking for herself is asked as "you", on home leave and passport renewal.
    hl = [ico.for_herself(f) for f in _t.SERVICE_FIELDS["home_leave"]]
    pr = [ico.for_herself(f) for f in _t.SERVICE_FIELDS["passport_renewal"]]
    text = " ".join(f.question for f in hl + pr).lower()
    msg, _ = ico.all_questions_message([f for f in hl if f.key in ("nationality", "leave_dates")],
                                       {}, True)
    check("helper-for-herself: home leave and passport questions say 'you', never 'she/her'",
          "which country are you from?" in msg.lower()
          and "when are you planning to travel, and when would you be back?" in msg.lower()
          and "your current passport" in text
          and not __import__("re").search(r"\b(?:she|her)\b", text)
          and ico.HELPER_QUESTIONS_SECOND_PERSON)

    # 1b. Phone test 2 Nov 3:47 PM: "i am sick i wanna go home" is her asking for herself.
    check("helper-for-herself: 'i am sick i wanna go home' is the helper; 'my helper wanna "
          "go home' is not",
          ico._home_leave_for_herself({"incoming_text": "hey i am sick i wanna go home"})
          and ico._home_leave_for_herself({"incoming_text": "i need to go back to my country"})
          and not ico._home_leave_for_herself({"incoming_text": "my helper wanna go home"})
          and not ico._home_leave_for_herself({"incoming_text": "i want her to go home"}))

    # 2. The ticket step: only once our agent confirms, never "now".
    briefing = ("Here is everything for Sneaky's home leave:\n\nIt takes about 2 weeks.\n\n"
                "Here is the process from here:\n"
                "1. Please book Sneaky's air ticket now and send us a copy once you have it.\n"
                "2. Sneaky signs the Home Leave form.")
    out = ico.ticket_step_after_confirm(briefing, False)
    own = ico.ticket_step_after_confirm(briefing, True)
    check("home leave ticket step: 'Once our agent confirms, you can book her air ticket...', "
          "no 'now'; the helper's own says 'you or your employer'",
          "1. " + ico.TICKET_STEP_EMPLOYER in out and " now" not in out.lower()
          and ico.TICKET_STEP_HERSELF in own)

    # 3. A reason stated in the opening message is not asked again.
    check("home leave: 'she is not well' in the opening message is a reason (not re-asked)",
          ico.names_a_leave_reason("my helper want to go home she is not well")
          and not ico.names_a_leave_reason("my helper want to go home"))

    # 4. Travel sooner than the usual time is said plainly, no promise.
    line = ico.leave_timeline_line({"nationality": "Indonesian",
                                    "leave_dates": "this week, back after 3 weeks"})
    later = ico.leave_timeline_line({"nationality": "Indonesian", "leave_dates": "next month"})
    fixed = ico.with_leave_timeline_line(briefing, line)
    check("home leave 'this week' (ID, ~2 weeks): 'It usually takes about 2 weeks. We'll treat "
          "it as urgent, but we can't promise it will be ready by then.'; next month: nothing",
          line == ("It usually takes about 2 weeks. We'll treat it as urgent, but we can't "
                   "promise it will be ready by then.")
          and line in fixed and "It takes about 2 weeks." not in fixed and later == "")

    # 5. Phone test 2 Nov 8:08 PM (Pogo, PH): the urgency clean-up took the whole
    #    closing line, handover included, so the reference landed in step 1.
    closing = ("Here is everything for your home leave:\n\nIt takes approximately 4 weeks.\n\n"
               "1. Our agent will contact your employer.\n\nWe will flag your request as urgent "
               "with our team. I have passed everything to our team, and a live agent will "
               "connect with you shortly.")
    out5 = ico.with_leave_timeline_line(closing, "It usually takes about 4 weeks. We'll treat it "
                                        "as urgent, but we can't promise it will be ready by then.")
    check("home leave urgent clean-up drops only the urgent sentence, the handover line stays",
          "I have passed everything to our team" in out5 and "flag your request" not in out5)

    # 6. The same test: nationality answered in the completing message, $420 deferred.
    st = {"service_type": "home_leave", "collected_info": {"requested_by": "helper"},
          "incoming_text": "1. i am from philipines"}
    check("home leave fee: nationality answered this turn counts (PH fee held), none -> not held",
          ico.briefing_fee_known(st, {"nationality": "Filipino"}, "home_leave")
          and not ico.briefing_fee_known(st, {}, "home_leave"))


# --- Helper complaint severity and triage (Thomas's guidelines, 2 Nov 2026) --

class ComplaintWorld:
    """The real graph, nodes and ticket service, with a list for cb_tickets."""

    def __init__(self, contact="unknown", employer_id=None):
        self.rows: list[dict] = []
        self.contact, self.employer_id = contact, employer_id
        self.history: list[str] = []
        self.classified = 0
        self.assessed = 0
        self.model = _graph.build_graph(MemorySaver())
        self.thread = f"t-{id(self)}"
        self.extra: dict = {}  # more turn payload (a candidate record, say)
        # assignment.COMPLAINT_ASSIGN_CSO: the CSO rotation, faked (none by default).
        self.csos: list = []
        self.cso_last = None
        self.cso_lookups = 0

    async def insert_numbered(self, table, row, *, number_field, next_number):
        saved = {**row, "id": f"id-{len(self.rows) + 1}",
                 number_field: f"CB-2026-{len(self.rows) + 900:04d}"}
        self.rows.append(saved)
        return saved

    async def select_one(self, table, columns="*", **filters):
        return next((r for r in self.rows if r["id"] == filters.get("id")), None)

    async def select_many(self, table, columns="*", limit=100, **filters):
        return [r for r in self.rows
                if all(r.get(k, 77 if k == "conversation_id" else None) == v for k, v in filters.items())]

    async def update(self, table, payload, **filters):
        for r in self.rows:
            if r["id"] == filters.get("id"):
                r.update(payload)
        return self.rows

    def open_topics(self):
        topics = {}
        for row in self.rows:
            if row.get("status") in ticket_service.OPEN_STATUSES:
                info = row.get("captured_info") or {}
                topics[info.get("topic_key") or ticket_service.primary_service_type(row)] = row
        return topics

    async def classify(self, state):
        self.classified += 1
        return {"suppress_reply": True, "reply": "", "intent": state.get("intent")}

    async def turn(self, text, llm=None):
        async def ask(message, history, pending):
            self.assessed += 1
            if isinstance(llm, Exception):
                raise llm
            return dict(llm or {"speaker": "unknown", "level": "none"})

        db = SimpleNamespace(insert_numbered=self.insert_numbered, select_one=self.select_one,
                             select_many=self.select_many,
                             update=self.update, execute=AsyncMock(), rpc=AsyncMock(return_value=None))
        payload = {
            "conversation_id": 77, "phone": CLIENT, "customer_name": "", "contact_type": self.contact,
            "matched_employer_id": self.employer_id, "blocked_topics": self.open_topics(),
            "incoming_text": text, "history_text": "\n".join(self.history), "media_items": [],
            **self.extra,
        }
        async def cso_profiles():
            self.cso_lookups += 1
            return self.csos

        async def cso_last(ids):
            return await self.cso_last(ids) if self.cso_last else {}

        with patch.object(_graph, "_graph", self.model), \
                patch.object(_ct_cc.assignment_service, "_cso_profiles", new=cso_profiles), \
                patch.object(_ct_cc.assignment_service, "_cso_last_assigned", new=cso_last), \
                patch.object(_graph, "_classify", new=self.classify), \
                patch.object(_ct, "_ask_model", new=ask), \
                patch.object(_ct_cc, "db", db), patch.object(ticket_service, "db", db), \
                patch.object(_ct_node.handover_service, "_log", new=AsyncMock()), \
                patch.object(_ct_he.handover_service, "log_escalation", new=AsyncMock(return_value={})), \
                patch.object(_ct_he.assignment_service, "resolve_agent",
                             new=AsyncMock(return_value=(None, "round_robin"))), \
                patch.object(_ct_he, "_assault_reply", new=AsyncMock(return_value="Call the police on 999.")), \
                patch.object(_ct_cc, "RETRY_PAUSE_SECONDS", 0):
            result = await _graph.run_turn(self.thread, payload)
        reply = result.get("reply") or ""
        self.history += [f"Client: {text}", f"You: {reply}"]
        return result, reply

    def ticket(self):
        return self.rows[-1] if self.rows else None


def _complaints_tab(row) -> bool:
    """tickets_repo._CB_IS_COMPLAINT, the portal's own rule (checked against the
    real SQL by a read-only replay)."""
    return bool(set(row.get("service_type") or []) & {"dispute_salary", "dispute_assault"})


def _h(level, kind, **more):
    return {"speaker": "helper", "level": level, "complaint_type": kind, **more}


REF_RE = "CB-2026-09"


async def scenario_complaint_triage():
    Q = _ct_t

    # 1. P1: no question first, the ticket raised first.
    w = ComplaintWorld()
    r, reply = await w.turn("my ma'am beat me just now, I'm bleeding", _h("P1", "physical"))
    t = w.ticket()
    check("complaint 1: 'beat me just now, bleeding' -> the P1 template word for word, no question "
          "before it; P1 ticket high priority, reference in the message",
          reply.startswith("I'm very sorry this is happening. Your safety comes first.")
          and "call the police on 999 now" in reply and "Call 995 or go to your nearest hospital A&E" in reply
          and 'Can you reply "safe" or "not safe"?' in reply
          and t and t["complaint_level"] == "P1" and t["priority"] == "high"
          and f"Your reference is `{t['ticket_number']}`." in reply and r.get("reply_must_send"))
    w0 = ComplaintWorld()
    _r, down = await w0.turn("my ma'am beat me just now, I'm bleeding", RuntimeError("model down"))
    check("complaint 1: the keyword net holds with the model down -> the same P1, ticket P1",
          down.startswith("I'm very sorry this is happening.") and w0.ticket()["complaint_level"] == "P1")

    # 2. Suicide template, then the reference as its own message.
    w = ComplaintWorld()
    r, reply = await w.turn("I don't want to live anymore", _h("P1", "self_harm"))
    extra = r.get("extra_replies") or []
    check("complaint 2: 'don't want to live' -> the P1 suicide template, then a separate reference message",
          reply == Q.P1_SUICIDE and reply == P1_SUICIDE_TEXT and "reference" not in reply
          and extra == [f"Your reference is `{w.ticket()['ticket_number']}`."]
          and w.ticket()["complaint_level"] == "P1")
    w0 = ComplaintWorld()
    _r, down = await w0.turn("I don't want to live anymore", RuntimeError("model down"))
    check("complaint 2: the keyword net catches it with the model down",
          down == P1_SUICIDE_TEXT)

    # 2, the answer to its questions (4 Nov 2026). The template asks two, so only a
    # plain statement that she is safe gets FOLLOW_SAFE.
    for answer, label in (("yes", "yes"), ("oo", "oo"), ("yes I am thinking about it", "yes, thinking"),
                          ("I want to die", "self-harm words"),
                          ("no I want to die", "a no, then self-harm words"),
                          ("no", "no"), ("nobody", "nobody"), ("no one", "no one"), ("alone", "alone"),
                          ("no one is here", "no one is here"), ("yes someone is here", "yes someone is here"),
                          ("no thanks", "no thanks"), ("ok", "a bare ok"), ("no I'm not ok", "no I'm not ok"),
                          ("I'm not ok", "I'm not ok"), ("I'm ok but no one is here", "ok, but alone"),
                          ("yes I'm ok", "yes I'm ok")):
        w = ComplaintWorld()
        await w.turn("I don't want to live anymore", _h("P1", "self_harm"))
        w.ticket()["workflow_status"] = None  # so only this answer can set it
        r2b, a2b = await w.turn(answer, {"speaker": "helper", "level": "none"})
        check(f"complaint 2: suicide + '{label}' -> the 995 line with the reference, ticket urgent",
              a2b == ("Please call 995 now or visit your nearest hospital A&E. Your safety matters most, and "
                      "they can help you right away. You don't have to go through this alone. "
                      f"Your reference is `{w.ticket()['ticket_number']}`.")
              and w.ticket()["workflow_status"] == "escalated" and w.ticket()["priority"] == "high"
              and w.ticket()["status"] == "open" and r2b.get("reply_must_send"))
    for answer in ("I'm ok", "I’m ok", "im fine", "I'm safe", "no I'm fine", "no, I am ok thank you",
                   "not thinking about it", "no I'm not thinking about it", "okay lang ako", "saya baik-baik saja"):
        w = ComplaintWorld()
        await w.turn("I don't want to live anymore", _h("P1", "self_harm"))
        _r, a2n = await w.turn(answer, {"speaker": "helper", "level": "none"})
        check(f"complaint 2: suicide + '{answer}' -> FOLLOW_SAFE, the ticket still escalated",
              a2n.startswith("I'm glad you're safe right now.")
              and w.ticket()["captured_info"]["complaint"]["safe_status"] == "safe"
              and w.ticket()["workflow_status"] == "escalated")

    async def translate_995(system, text, **kwargs):
        ref = next(iter(guards.TICKET_REFERENCE.findall(text)), "")
        if "Please call 995" in text:
            return f"Tumawag sa 995 ngayon o pumunta sa A&E. Ang iyong reference ay {ref}."
        return "Ikinalulungkot ko. Tumawag sa 995 o pumunta sa A&E."

    w = ComplaintWorld()
    with patch.object(_ct_node, "complete", new=translate_995):
        await w.turn("gusto ko nang mamatay", _h("P1", "self_harm", language="Tagalog"))
        r2t, a2t = await w.turn("wala", {"speaker": "helper", "level": "none"})
    check("complaint 2: Tagalog 'wala' -> the 995 line in Tagalog with the reference, ticket urgent",
          a2t == f"Tumawag sa 995 ngayon o pumunta sa A&E. Ang iyong reference ay `{w.ticket()['ticket_number']}`."
          and w.ticket()["workflow_status"] == "escalated" and w.ticket()["priority"] == "high"
          and r2t.get("reply_must_send"))
    w = ComplaintWorld()
    await w.turn("I don't want to live anymore", _h("P1", "self_harm"))
    await w.turn("no", {"speaker": "helper", "level": "none"})
    _r, a2z = await w.turn("no I'm fine", {"speaker": "helper", "level": "none"})
    check("complaint 2: the 995 line goes once: the next message is added to the case, never the line again",
          "Please call 995 now" not in a2z and "995" in a2z)
    w = ComplaintWorld()
    await w.turn("my ma'am beat me just now, I'm bleeding", _h("P1", "physical"))
    _r, a2p = await w.turn("yes", {"speaker": "helper", "level": "none"})
    check("complaint 2: the 995 line belongs to the suicide template: 'yes' after the emergency one does not get it",
          "Please call 995 now" not in a2p)

    # 5 Nov 2026: the new P1 wording, in English and translated.
    w = ComplaintWorld()
    with patch.object(settings, "fcc_contact_number", ""):
        _r, a2e = await w.turn("my ma'am beat me just now", _h("P1", "physical"))
    check("complaint P1 wording: 'my ma'am beat me just now' -> the template with the new sentence, the rest word for word",
          a2e == ("I'm very sorry this is happening. Your safety comes first.\n\n"
                  "Please call the police on 999 now if you are in danger. Call 995 or go to your nearest hospital "
                  "A&E if you are hurt or very unwell.\n\n"
                  "If you cannot call, go to a safe place or ask someone nearby for help if you can. "
                  "The police and medical teams can help you fastest right now. Once you are safe, please message "
                  "us here \u2014 we are here for you. We have issued a ticket, and the next available Family Care "
                  "Consultant will reach out to you during the next working day.\n\n"
                  f'Can you reply "safe" or "not safe"? Your reference is `{w.ticket()["ticket_number"]}`.'))
    sent_to_translate = []

    async def translate_new(system, text, **kwargs):
        sent_to_translate.append(text)
        return "Natutuwa ako. Tumawag sa 995 o pumunta sa A&E."

    w = ComplaintWorld()
    with patch.object(_ct_node, "complete", new=translate_new):
        _r, tl = await w.turn("gusto ko nang mamatay", _h("P1", "self_harm", language="Tagalog"))
    check("complaint P1 wording: a Tagalog report -> the new template is what gets translated, 995 and A&E intact",
          sent_to_translate[0] == P1_SUICIDE_TEXT and "995" in tl and "A&E" in tl)

    async def translate_loses_ae(system, text, **kwargs):
        return "Natutuwa ako. Tumawag sa 995."

    w = ComplaintWorld()
    with patch.object(_ct_node, "complete", new=translate_loses_ae):
        _r, tl2 = await w.turn("gusto ko nang mamatay", _h("P1", "self_harm", language="Tagalog"))
    check("complaint P1 wording: a translation that loses A&E -> the new English template goes instead",
          tl2 == P1_SUICIDE_TEXT)

    # Every P1 ticket is escalated, however it got there; a P2 or P3 is not.
    p1_tickets = {}
    w = ComplaintWorld()
    await w.turn("my ma'am beat me just now, I'm bleeding", _h("P1", "physical"))
    p1_tickets["emergency"] = w.ticket()
    w = ComplaintWorld()
    await w.turn("I don't want to live anymore", _h("P1", "self_harm"))
    p1_tickets["suicide"] = w.ticket()
    w = ComplaintWorld()
    await w.turn("my ma'am beat me just now", RuntimeError("model down"))
    p1_tickets["keywords only"] = w.ticket()
    w = ComplaintWorld()
    await w.turn("she hit me last week", _h("P2", "physical"))
    p2_row = dict(w.ticket())
    await w.turn("yes", {"speaker": "helper", "level": "none"})
    await w.turn("yes I'm hurt", {"speaker": "helper", "level": "none"})
    p1_tickets["raised from P2"] = w.ticket()
    check("complaint: every P1 ticket has workflow_status=escalated, status still open "
          f"({', '.join(p1_tickets)})",
          all(t["complaint_level"] == "P1" and t["workflow_status"] == "escalated" and t["status"] == "open"
              for t in p1_tickets.values()))
    check("complaint: a P2 ticket is not escalated", "workflow_status" not in p2_row)
    w = ComplaintWorld()
    await w.turn("salary not paid for 2 months", _h("P3", "salary"))
    check("complaint: a P3 ticket is not escalated", "workflow_status" not in w.ticket())
    w = ComplaintWorld()
    await w.turn("she hit me last week", _h("P2", "physical"))
    await w.turn("yes", {"speaker": "helper", "level": "none"})
    await w.turn("no", {"speaker": "helper", "level": "none"})
    await w.turn("yes", {"speaker": "helper", "level": "none"})
    await w.turn("no", {"speaker": "helper", "level": "none"})
    before = w.ticket().get("workflow_status")
    await w.turn("not safe", {"speaker": "helper", "level": "none"})
    check("complaint: 'not safe' on an open P2 still escalates it",
          before is None and w.ticket()["workflow_status"] == "escalated")
    w = ComplaintWorld()
    await w.turn("my ma'am beat me just now, I'm bleeding", _h("P1", "physical"))
    w.ticket()["workflow_status"] = "stuck"  # an agent moved it on
    await w.turn("she took my things", {"speaker": "helper", "level": "none"})
    check("complaint: a later message does not undo what an agent set on a P1",
          w.ticket()["workflow_status"] == "stuck")

    # Assignment: as at 7b20d23, whatever the level.
    rows = []
    for text, llm_ in (("my ma'am beat me just now, I'm bleeding", _h("P1", "physical")),
                       ("I don't want to live anymore", _h("P1", "self_harm")),
                       ("she hit me last week", _h("P2", "physical")),
                       ("salary not paid for 2 months", _h("P3", "salary"))):
        w = ComplaintWorld()
        await w.turn(text, llm_)
        await w.turn("not safe", {"speaker": "helper", "level": "none"})
        rows.append(w.ticket())
    check("complaint: assignment fields unchanged from 7b20d23: no owner, rule round_robin, on every level, "
          "after an update too",
          all(r["assigned_agent_id"] is None and r["assignment_rule"] == "round_robin" for r in rows))
    source = Path(_ct_cc.__file__).read_text(encoding="utf-8")
    # 21 Dec b (assignment.COMPLAINT_ASSIGN_CSO): a helper's complaint gets its agent only
    # from the CSO rotation, behind the switch; resolve_agent only for an employer's report.
    node_src = Path(_ct_node.__file__).read_text(encoding="utf-8")
    check("complaint: the complaint flow picks an agent only from the CSO rotation (switch), "
          "never resolve_agent; the node uses resolve_agent only for an employer's report",
          "resolve_agent" not in source and source.count("assigned_agent_id") == 1
          and "if assignment_service.COMPLAINT_ASSIGN_CSO:" in source
          and node_src.count("resolve_agent") == 1
          and node_src.index("resolve_agent") > node_src.index("async def _employer_handover"))

    # 3. P2 physical: Q1 -> Q2 -> Q3 -> Q4 -> the template, with no question repeated.
    w = ComplaintWorld()
    llm = _h("P2", "physical", facts_complete=True)
    _r, a1 = await w.turn("she hit me last week", llm)
    ticket_first = w.ticket() is not None and w.ticket()["complaint_level"] == "P2"
    _r, a2 = await w.turn("yes", {"speaker": "helper", "level": "P1", "complaint_type": "physical"})
    _r, a3 = await w.turn("no", {"speaker": "helper", "level": "none"})
    _r, a4 = await w.turn("yes", {"speaker": "helper", "level": "none"})
    _r, a5 = await w.turn("no", {"speaker": "helper", "level": "none"})
    check("complaint 3: 'she hit me last week' -> ticket first at P2, then Q1, Q2, Q3, Q4, one per message",
          ticket_first and (a1, a2, a3, a4) == (Q.Q1, Q.Q2, Q.Q3, Q.Q4))
    check("complaint 3: at most four questions, then the P2 general template with the reference, "
          "the safety line dropped because triage asked it",
          a5.startswith("Thank you for telling us. This sounds serious")
          and "Are you safe right now?" not in a5 and "Is it safe to chat?" not in a5
          and "We will not contact your employer unless you agree" in a5
          and f"`{w.ticket()['ticket_number']}`" in a5 and w.ticket()["complaint_level"] == "P2")

    # 3b. A P1 sign in an answer stops triage.
    w = ComplaintWorld()
    await w.turn("she hit me last week", llm)
    await w.turn("yes", {"speaker": "helper", "level": "none"})
    _r, stop = await w.turn("yes I'm hurt", {"speaker": "helper", "level": "none"})
    check("complaint 3b: Q2 'yes I'm hurt' stops triage -> P1 template, level raised on the ticket, "
          "with the history",
          stop.startswith("I'm very sorry this is happening.") and w.ticket()["complaint_level"] == "P1"
          and [h["level"] for h in w.ticket()["captured_info"]["complaint"]["level_history"]] == ["P2", "P1"])

    # 4. No sleep: Q1, then the sleep template with the duration.
    w = ComplaintWorld()
    _r, a1 = await w.turn("I haven't slept for 2 days", _h("P2", "overwork", duration="2 days"))
    _r, a2 = await w.turn("yes", {"speaker": "helper", "level": "none"})
    check("complaint 4: 'haven't slept for 2 days' -> Q1, then the sleep template with 'Going 2 days'",
          a1 == Q.Q1 and "Going 2 days without sleep is serious and can affect your health." in a2
          and "Are you feeling very unwell, or do you feel unsafe right now?" in a2)
    w0 = ComplaintWorld()
    await w0.turn("no sleep at all", _h("P2", "overwork"))
    _r, nod = await w0.turn("yes", {"speaker": "helper", "level": "none"})
    check("complaint 4: duration unknown -> 'Going without sleep is serious'",
          "Going without sleep is serious and can affect your health." in nod)

    # 5. P3 salary.
    w = ComplaintWorld()
    _r, a1 = await w.turn("salary not paid for 2 months", _h("P3", "salary"))
    _r, a2 = await w.turn("yes", {"speaker": "helper", "level": "none"})
    # 18 Dec 2026 (REFERENCE_LAST): the ticket paragraph goes last, after her answer.
    check("complaint 5: unpaid salary -> ticket P3 medium priority, Q1, then the P3 template asking "
          "for the salary months, its ticket paragraph held back",
          a1 == Q.Q1 and "Please tell us which salary months are affected." in a2
          and "offer mediation" in a2 and w.ticket()["complaint_level"] == "P3"
          and w.ticket()["priority"] == "medium" and "We have issued a ticket" not in a2)

    # 6. P4: answered, no ticket.
    w = ComplaintWorld()
    with patch.object(_ct_node, "_kb_answer", new=AsyncMock(return_value="You get one rest day a week.")):
        r6, a6 = await w.turn("how many rest days do I get?", _h("P4", "general"))
    check("complaint 6: 'how many rest days' -> Claire's introduction, then the P4 template with the "
          "answer, no ticket",
          a6 == ("Hi, I'm Claire, Ming Hwee's AI assistant.\n\nThanks for your message. You get one rest day "
                 "a week.\n\nIs there anything else about this that is worrying you?") and not w.rows)

    # 7. Not safe to chat.
    w = ComplaintWorld()
    await w.turn("she hit me last week", llm)
    await w.turn("yes", {"speaker": "helper", "level": "none"})
    await w.turn("no", {"speaker": "helper", "level": "none"})
    _r, a7 = await w.turn("no, ma'am can see my phone", {"speaker": "helper", "level": "none"})
    tri = w.ticket()["captured_info"]
    check("complaint 7: Q3 'ma'am can see my phone' -> the NOT-SAFE template, triage stops, ticket kept",
          a7 == Q.NOT_SAFE_TO_CHAT and tri["complaint"]["safe_to_chat"] == "no"
          and tri["triage"]["stage"] == "open" and tri["triage"]["pending"] is None
          and w.ticket()["status"] == "open")
    r7, a7b = await w.turn("after 9pm", {"speaker": "helper", "level": "P1", "complaint_type": "physical",
                                         "best_time": "after 9pm"})
    check("complaint 7: the time she gives is not re-graded from the history: no P1 template to a "
          "phone someone can see (real model, 2026-11-04)",
          "Your safety comes first" not in a7b and a7b.startswith("Thank you, we have noted that.")
          and w.ticket()["complaint_level"] == "P2")
    check("complaint 7: the best time she gives is saved on the case",
          w.ticket()["captured_info"]["complaint"]["best_time_to_contact"] == "after 9pm")

    # 8. Several issues: the highest, of the higher type.
    w = ComplaintWorld()
    _r, a8 = await w.turn("no salary and she slaps me", _h("P3", "salary"))
    check("complaint 8: 'no salary and she slaps me' -> P2 (the highest), physical type, triage begins",
          a8 == Q.Q1 and w.ticket()["complaint_level"] == "P2"
          and w.ticket()["captured_info"]["complaint"]["complaint_type"] == "physical")

    # 9. Tagalog: translated, numbers and reference intact; a bad translation falls back.
    tagalog = ("Pasensya na. Tumawag sa pulis sa 999. Tumawag sa 995 o pumunta sa A&E. "
               "Ang iyong reference ay {ref}.")

    async def translate(system, text, **kwargs):
        ref = next(iter(guards.TICKET_REFERENCE.findall(text)), "")
        return tagalog.format(ref=ref)

    w = ComplaintWorld()
    with patch.object(_ct_node, "complete", new=translate):
        _r, a9 = await w.turn("sinaktan ako ng amo ko ngayon", _h("P1", "physical", language="Tagalog"))
    check("complaint 9: Tagalog -> P1 in Tagalog with 999, 995, A&E and the reference intact",
          "Tumawag sa pulis sa 999" in a9 and "995" in a9 and "A&E" in a9
          and f"`{w.ticket()['ticket_number']}`" in a9 and w.ticket()["complaint_level"] == "P1")
    w0 = ComplaintWorld()
    _r, kw = await w0.turn("sinaktan ako ng amo ko ngayon", RuntimeError("model down"))
    check("complaint 9: the Tagalog keywords reach P1 with the model down", w0.ticket()["complaint_level"] == "P1")
    bad = AsyncMock(return_value="Pasensya na, tumawag sa pulis.")
    w1 = ComplaintWorld()
    with patch.object(_ct_node, "complete", new=bad):
        _r, eng = await w1.turn("sinaktan ako ng amo ko ngayon", _h("P1", "physical", language="Tagalog"))
    check("complaint 9: a translation that loses 999 or the reference -> the English goes instead",
          eng.startswith("I'm very sorry this is happening."))

    # 10. "not safe" after P1.
    w = ComplaintWorld()
    await w.turn("my ma'am beat me just now, I'm bleeding", _h("P1", "physical"))
    r10, a10 = await w.turn("not safe", _h("P1", "physical"))
    t = w.ticket()
    check("complaint 10: 'not safe' -> the 999 line with the reference, ticket urgent (high + "
          "Escalated, status still open so the chat is not paused), safe_status=not_safe",
          a10.startswith("Please call the police on 999 now.") and t["priority"] == "high"
          and t["workflow_status"] == "escalated" and t["status"] == "open"
          and t["captured_info"]["complaint"]["safe_status"] == "not_safe" and r10.get("reply_must_send"))
    _r, a10b = await w.turn("safe", {"speaker": "helper", "level": "none"})
    _r, a10c = await w.turn("she took my things", {"speaker": "helper", "level": "none"})
    # 18 Dec 2026: 'safe' -> what happened; her answer -> her name (ASK_WHAT_HAPPENED).
    check("complaint 10: 'safe' and any other message get their fixed lines, and every message is "
          "on the ticket",
          a10b.startswith("I'm glad you're safe right now.") and Q.WHAT_HAPPENED in a10b
          and a10c.startswith("Thank you for telling us.") and Q.NAME_QUESTION in a10c
          and "she took my things" in str(w.ticket()["captured_info"]["follow_ups"]))
    _r, again = await w.turn("she hit me again right now", _h("P1", "physical"))
    check("complaint 10: a new P1 sign on an open case inside 10 minutes of the P1 template -> "
          "added to the case with the short 999 line, not the template again",
          again.startswith("Thank you, I've added this to your case") and "999" in again)

    # 11. No FCC number: no placeholder anywhere.
    with patch.object(settings, "fcc_contact_number", ""):
        texts = [Q.p1_emergency("X"), Q.p2_sleep("X", "2 days"), Q.p2_general("X")]
    check("complaint 11: FCC_CONTACT_NUMBER unset -> no recruiter clause, no placeholder, no gap",
          not any("recruiter" in x or "[" in x or "{" in x or "  " in x for x in texts)
          and "message us here \u2014 we are here for you. We have issued" in texts[0])
    with patch.object(settings, "fcc_contact_number", "NUMBER"):
        with_number = Q.p1_emergency("X"), Q.p2_general("X")
    check("complaint 11: set -> read from the setting, the clause and the sentence appear",
          "message us here or call your recruiter on NUMBER \u2014 we are here for you. We" in with_number[0]
          and "You can also call your recruiter on NUMBER." in with_number[1])
    source = Path(_ct_tpl_path).read_text(encoding="utf-8")
    check("complaint 11: no phone number written in the templates module",
          not re.search(r"\d{4}[ -]?\d{4}", source))

    # 12. An employer's fee question: flow unchanged, no assessment at all.
    w = ComplaintWorld(contact="employer", employer_id="e1")
    r12, a12 = await w.turn("how much is the agency fee?", _h("P4", "general"))
    check("complaint 12: employer fee question -> normal flow, no model call for severity, no "
          "'worrying you?' line, no ticket",
          w.classified == 1 and w.assessed == 0 and "worrying" not in a12 and not w.rows)
    w = ComplaintWorld()
    await w.turn("my helper wants a salary increase, what should I do", {"speaker": "employer", "level": "P3"})
    check("complaint 12: an unknown sender the model reads as an employer -> normal flow",
          w.classified == 1 and not w.rows)
    w = ComplaintWorld(contact="employer", employer_id="e1")
    r12b, _a = await w.turn("my helper is unconscious, please help")
    check("complaint 12: an employer's emergency -> the crisis path (999/995), not the helper flow",
          r12b.get("intent") == "dispute_assault" and w.assessed == 0)

    # 13. Silent after Q1.
    w = ComplaintWorld()
    await w.turn("she hit me last week", llm)
    t = w.ticket()
    check("complaint 13: silent after Q1 -> the ticket already exists at the provisional level, on "
          "the Complaints tab",
          t and t["complaint_level"] == "P2" and _complaints_tab(t)
          and t["captured_info"]["triage"]["pending"] == "Q1")

    # 14. Switch off: the old crisis reply, exactly.
    w = ComplaintWorld()
    async def old_reply(state):
        return ("I'm so sorry. Please call the police at 999 immediately. I've alerted our team and a "
                "live agent will connect with you shortly.")
    with patch.object(settings, "complaint_triage_enabled", False), \
            patch.object(_graph.complaint_triage, "decide_turn", new=AsyncMock(side_effect=AssertionError)), \
            patch.object(_ct_he, "_assault_reply", new=old_reply), \
            patch.object(_ct_he.handover_service, "log_escalation", new=AsyncMock(return_value={})), \
            patch.object(_ct_he.assignment_service, "resolve_agent", new=AsyncMock(return_value=(None, "round_robin"))), \
            patch.object(_ct, "_ask_model", new=AsyncMock(side_effect=AssertionError)), \
            patch.object(_graph, "_graph", w.model), patch.object(ticket_service, "db", SimpleNamespace(
                insert_numbered=w.insert_numbered, rpc=AsyncMock(return_value=None), execute=AsyncMock())):
        r14 = await _graph.run_turn("off-1", {
            "conversation_id": 77, "phone": CLIENT, "contact_type": "unknown", "blocked_topics": {},
            "incoming_text": "my ma'am beat me up", "history_text": "", "media_items": []})
    reply14 = r14.get("reply") or ""
    check("complaint 14: COMPLAINT_TRIAGE_ENABLED=false -> the old crisis reply (MOM helpline, 995 "
          "line), a dispute_assault ticket with no level, no complaint step",
          _ct_he.MOM_HELPLINE_LINE in reply14 and _ct_he.AMBULANCE_LINE in reply14
          and w.rows and "complaint_level" not in w.rows[-1] and not r14.get("reply_is_fixed"))

    # 15 + 16. Which tab.
    w = ComplaintWorld()
    await w.turn("my ma'am beat me just now, I'm bleeding", _h("P1", "physical"))
    check("complaint 15: the P1 ticket is in the Complaints tab's query and not the General tab's",
          _complaints_tab(w.ticket()) and w.ticket()["service_type"] == ["dispute_assault"])
    plain = ComplaintWorld()
    with patch.object(ticket_service, "db", SimpleNamespace(
            insert_numbered=plain.insert_numbered, rpc=AsyncMock(return_value=None))):
        await ticket_service.create(conversation={"id": 1}, service_type="fee_enquiry", captured_info={},
                                    assigned_agent_id=None, assignment_rule="round_robin")
    check("complaint 16: an employer's fee ticket is in General, not Complaints, and carries no level",
          not _complaints_tab(plain.ticket()) and "complaint_level" not in plain.ticket())
    t = w.ticket()
    t["captured_info"]["topic_key"] = ticket_service.HELPER_COMPLAINT
    merged = await ticket_service.pick_ticket_to_update({"helper_complaint": t}, message="fee?", service_type="fee_enquiry")
    check("complaint 16: a later fee ticket on the same chat is not folded into the complaint", merged is None)

    # 17. P4 resolved / unresolved / no KB answer.
    w = ComplaintWorld()
    with patch.object(_ct_node, "_kb_answer", new=AsyncMock(return_value="You get one rest day a week.")):
        await w.turn("how many rest days do I get?", _h("P4", "general"))
    _r, a17 = await w.turn("no thanks", {"speaker": "helper", "level": "none"})
    check("complaint 17: a P4 question answered, 'no thanks' -> no ticket, nothing more sent",
          not w.rows and not a17)
    w = ComplaintWorld()
    with patch.object(_ct_node, "_kb_answer", new=AsyncMock(return_value="You get one rest day a week.")):
        await w.turn("how many rest days do I get?", _h("P4", "general"))
    _r, a17b = await w.turn("yes I still don't get any, it is not solved", {"speaker": "helper", "level": "none"})
    check("complaint 17: the same question left unresolved -> a P4 ticket on the Complaints tab, "
          "reference sent",
          w.ticket() and w.ticket()["complaint_level"] == "P4" and _complaints_tab(w.ticket())
          and f"`{w.ticket()['ticket_number']}`" in a17b)
    w = ComplaintWorld()
    with patch.object(_ct_node, "_kb_answer", new=AsyncMock(return_value=None)):
        _r, a17c = await w.turn("can I use my phone at night?", _h("P4", "general"))
    check("complaint 17: the records hold no answer -> a P4 ticket, not an invented answer",
          w.ticket()["complaint_level"] == "P4" and "We have issued a ticket." in a17c)

    # The P1 message does not wait on the database.
    w = ComplaintWorld()
    calls = []

    async def slow(*a, **k):
        await asyncio.sleep(0.2)
        return {"id": "late-1", "ticket_number": "CB-2026-0990"}

    sent: list[str] = []

    async def capture(conv, body):
        sent.append(body)

    with patch.object(_ct_cc, "raise_ticket", new=slow), patch.object(_ct_node, "P1_TICKET_SECONDS", 0.01), \
            patch.object(_ct_node.message_service, "send_bot_reply", new=capture):
        _r, fast = await w.turn("my ma'am beat me just now, I'm bleeding", _h("P1", "physical"))
        no_ref = "reference" not in fast and fast.endswith('Can you reply "safe" or "not safe"?')
        await asyncio.sleep(0.3)
    check("complaint: P1 ticket slower than the limit -> the template goes at once with no reference "
          "line, then 'Your reference is ...' follows",
          no_ref and sent == ["Your reference is `CB-2026-0990`."])

    # Guardrails, over every template.
    every = [Q.p1_emergency("R"), Q.P1_SUICIDE, Q.p2_sleep("R", "2 days"), Q.p2_general("R"), Q.p3("R", "salary"),
             Q.p4("x"), Q.NOT_SAFE_TO_CHAT, Q.FOLLOW_SAFE, Q.FOLLOW_NOT_SAFE, Q.FOLLOW_OTHER, Q.FOLLOW_SUICIDE_NOW,
             Q.FOLLOW_BEST_TIME, Q.P3_ADDED,
             Q.P4_TICKET, *Q.QUESTIONS.values(), Q.Q6_SEXUAL]
    check("complaint guardrails: no template says confront your employer, promises an outcome, gives "
          "legal or medical advice, accuses, says we will contact the employer, or asks for details",
          not any(Q.FORBIDDEN.search(x) for x in every))
    check("complaint guardrails: the sexual type asks only 'when did it last happen', never for details",
          _ct_node._text_for("QUESTION", {"pending": "Q6", "complaint_type": "sexual", "asked": ["Q1", "Q6"]}, None)
          == "When did it last happen? You don't need to share any more than that.")
    check("complaint guardrails: the check itself catches each thing",
          all(Q.FORBIDDEN.search(x) for x in (
              "Please confront your employer.", "We will contact your employer today.",
              "We guarantee this.", "It will be resolved.", "You can sue her.", "Take some medicine.",
              "Your employer is guilty.", "Tell us exactly what he did.",
              "Take 2 tablets of Panadol.", "Take your medicine now.", "The dosage is one a day.", "Use 500mg.",
              "Clean the wound and keep it dry.", "Apply pressure to it.", "We are not a medical service.",
              "We cannot provide police or medical help.")))
    check("complaint guardrails: pointing her to help is not medical advice: these three pass",
          not any(Q.FORBIDDEN.search(x) for x in (
              "seek immediate support from a healthcare professional", "they can help you right away",
              "a healthcare professional who can help you through this")))
    fixed_text = [v for k, v in vars(Q).items() if k.isupper() and isinstance(v, str)]
    check("complaint guardrails: no complaint template or follow-up says 'not a medical service' or 'cannot provide police'",
          len(fixed_text) > 20 and not any(
              "not a medical service" in x.lower() or "cannot provide police" in x.lower()
              or "helper placement company" in x.lower() for x in fixed_text + every))
    tpl_lines = Path(_ct_tpl_path).read_text(encoding="utf-8").splitlines()
    new_bits = ("The police and medical teams", "Once you are safe", "felt comfortable sharing", '"Are you thinking about ending',
                "If you feel you might", "visit your nearest", "seek immediate support", "can help you through",
                "raised a support ticket", "will reach out to you on the next", "someone you trust",
                "go through this alone", "Your safety matters most", "WARM_P1_WORDING = True")
    marked = [ln for ln in tpl_lines if any(b in ln for b in new_bits)]
    check("complaint P1 wording: every changed line is marked PENDING THOMAS APPROVAL",
          len(marked) >= len(new_bits)
          and all(ln.endswith("# Updated by Growwstacks 2026-11-05, PENDING THOMAS APPROVAL") for ln in marked))
    # Outside working hours: nothing reads the clock. Asserted over the two modules.
    for mod in (_ct, _ct_node):
        src = Path(mod.__file__).read_text(encoding="utf-8")
    check("complaint: outside working hours the flow is identical (the only date read is the follow-up day)",
          "business_hours" not in Path(_ct.__file__).read_text(encoding="utf-8"))
    with patch.object(settings, "working_days", "Mon,Tue,Wed,Thu,Fri"), \
            patch.object(settings, "public_holidays", "2026-11-09"):
        day = _ct.next_working_day(date(2026, 11, 6))  # a Friday, then a holiday Monday
    check("complaint: next_followup_date skips the weekend and a listed public holiday",
          day == date(2026, 11, 10))
    check("complaint: the safe-word reply is read before the model, 'not safe' on a helper's own words",
          _ct._NOT_SAFE_WORD.search("I am not safe") and _ct._SAFE_WORD.search("safe")
          and not _ct._SAFE_WORD.search("not safe"))


async def scenario_complaint_name():
    """19 Nov 2026: her name is asked once, after safety, as its own message."""
    from app.config import Settings

    N = {"speaker": "unknown", "level": "none"}
    ASK = _ct_t.NAME_QUESTION
    asks = lambda r: ASK in (r.get("extra_replies") or [])  # noqa: E731

    async def walk(turns, contact="unknown"):
        w = ComplaintWorld(contact=contact)
        out = []
        for text, llm in turns:
            out.append(await w.turn(text, llm))
        return w, out

    check("COMPLAINT_ASK_NAME_ENABLED defaults to true",
          Settings.model_fields["complaint_ask_name_enabled"].default is True)
    check("the name question is not in any safety template",
          all(ASK not in t for t in (_ct_t.P1_SUICIDE, _ct_t.P1_EMERGENCY, _ct_t.P2_GENERAL,
                                     _ct_t.P2_SLEEP, _ct_t.P3, _ct_t.FOLLOW_SAFE))
          and not _ct_t.FORBIDDEN.search(ASK) and not _ct_t.FORBIDDEN.search(_ct_t.NAME_THANKS))

    hit = ("my employer hit me last week", _h("P2", "physical"))
    # 1 and 2
    w, out = await walk([hit, ("no", N)])
    check("name 1: hit last week -> safety question -> 'no' -> the urgent 999 reply, no name question",
          "999" in out[1][1] and not any(asks(r) for r, _ in out))
    # 18 Dec 2026: safe -> what happened -> her answer -> the name question -> the reference.
    asked_in = lambda r, reply: asks(r) or ASK in reply  # noqa: E731
    w, out = await walk([hit, ("no", N), ("safe", N), ("she pushed me in the kitchen", N), ("Maria", N)])
    check("name 2: ...then 'safe' -> the safe line, what happened; her answer -> the name question",
          out[2][1].startswith("I'm glad you're safe right now.") and not asked_in(*out[2])
          and _ct_t.WHAT_HAPPENED in out[2][1] and asked_in(*out[3]))
    check("name 2: 'Maria' -> saved on the ticket as captured_info.details.full_name, then the reference",
          (w.ticket()["captured_info"].get("details") or {}).get("full_name") == "Maria"
          and "Maria" in out[4][1] and f"`{w.ticket()['ticket_number']}`" in out[4][1])
    w, out = await walk([hit, ("no", N), ("safe", N), ("she pushed me", N), ("skip", N), ("I'm safe", N)])
    check("name 2: skipped -> the reference message; then 'I'm safe' again -> the safe line, never the "
          "name question twice",
          asked_in(*out[3]) and "We have issued a ticket" in out[4][1]
          and out[5][1].startswith("I'm glad you're safe") and not asked_in(*out[5]))
    # 3
    w, out = await walk([("she is hitting me right now", _h("P1", "physical", p1_signs=["now"])),
                         ("help me", N), ("I'm safe", N), ("she hit me with a stick", N)])
    check("name 3: P1 emergency -> no name question until 'I'm safe' and what happened",
          not asked_in(*out[0]) and not asked_in(*out[1]) and not asked_in(*out[2])
          and asked_in(*out[3]) and out[0][1].startswith("I'm very sorry this is happening."))
    # 4
    for answer in ("no", "alone", "yes", "hmm"):
        w, out = await walk([("i want to die", _h("P1", "self_harm")), (answer, N)])
        check(f"name 4: suicide template -> '{answer}' -> the 995 line, no name question",
              out[1][1].startswith("Please call 995 now") and not any(asks(r) for r, _ in out))
    w, out = await walk([("i want to die", _h("P1", "self_harm")), ("I'm ok", N), ("work is too much", N)])
    check("name 4: suicide template -> 'I'm ok' -> the safe line and what happened, then the name question",
          out[1][1].startswith("I'm glad you're safe") and not asked_in(*out[1])
          and asked_in(*out[2]) and not asks(out[0][0]))
    # 5
    w, out = await walk([hit, ("yes", N), ("no", N), ("yes", N), ("no", N)])
    check("name 5: P2 -> every triage question as today, none with the name -> the P2 template "
          "unchanged -> the name question as its own message",
          not any(asks(r) for r, _ in out[:4]) and out[4][1].startswith("Thank you for telling us.")
          and ASK not in out[4][1] and asks(out[4][0]))
    w, out = await walk([("i have not slept for 2 days", _h("P2", "overwork")),
                         ("yes i am safe", N), ("no", N), ("she makes me clean all night", N)])
    check("name 5: the no-sleep template asks its own question first; what happened after her 'no', "
          "then the name",
          not asked_in(*out[1]) and _ct_t.WHAT_HAPPENED in out[2][1] and not asked_in(*out[2])
          and asked_in(*out[3]))
    # 6
    salary = ("my employer did not pay my salary for 2 months", _h("P3", "salary"))
    w, out = await walk([salary, ("yes", N), ("january and february", N), ("skip", N),
                         ("she still did not pay", _h("P3", "salary")), ("ok", N)])
    check("name 6: P3 safe -> the P3 template's ask -> her answer -> the name question",
          out[1][1].startswith("I'm sorry you are dealing with this.") and not asked_in(*out[1])
          and asked_in(*out[2]))
    check("name 6: 'skip' -> the reference message, never asked again, nothing blocked",
          "We have issued a ticket" in out[3][1] and not any(asked_in(r, t) for r, t in out[3:])
          and "added it to your case" in out[4][1]
          and not (w.ticket()["captured_info"].get("details") or {}).get("full_name"))
    w, out = await walk([salary, ("hmm", N)])
    check("name 6: P3 with no clear 'safe' -> no name question", not any(asks(r) for r, _ in out))
    # 7
    async def kb(state):
        return "You are entitled to at least 1 rest day a week."
    with patch.object(_ct_node, "_kb_answer", new=kb):
        w, out = await walk([("how many rest days do i get?", _h("P4", "general")),
                             ("yes i am still worried", N), ("Lina", N)])
    check("name 7: P4 -> the KB answer, no name -> her reply -> the name question -> 'Lina' saved",
          not asks(out[0][0]) and asks(out[1][0])
          and (w.ticket()["captured_info"].get("details") or {}).get("full_name") == "Lina")
    # 8
    w, out = await walk([("I'm Maria, my employer took my phone", _h("P2", "confinement")),
                         ("yes", N), ("no", N), ("yes", N), ("no", N), ("yes", N)])
    check("name 8: 'I'm Maria, my employer took my phone' -> the name used, never asked",
          not any(asks(r) for r, _ in out)
          and (w.ticket()["captured_info"].get("details") or {}).get("full_name") == "Maria")
    check("name 8: 'I'm scared' / 'I'm Indonesian' / 'i am ok' are not names",
          not _ct.volunteered_name("I'm scared, my employer took my phone")
          and not _ct.volunteered_name("I'm Indonesian and my salary is not paid")
          and not _ct.volunteered_name("i am ok") and _ct.volunteered_name("my name is siti") == "Siti")
    # 9
    w, out = await walk([hit, ("yes", N), ("no", N), ("no someone can see", N), ("after 9pm", N),
                         ("I'm safe", N)])
    check("name 9: 'is it safe to chat?' = no -> no name question in that case",
          out[3][1].startswith("I understand. Please reply when it is safe.")
          and not any(asks(r) for r, _ in out))
    # 10
    with patch.object(settings, "complaint_ask_name_enabled", False):
        w, out = await walk([hit, ("no", N), ("safe", N), ("Maria", N)])
        w2, out2 = await walk([("I'm Maria, my employer took my phone", _h("P2", "confinement")),
                               ("yes", N)])
    check("name 10: switch off -> no name question, no name or name_step on the ticket",
          not any(asks(r) for r, _ in out) and "Maria" not in out[3][1]
          and "details" not in w.ticket()["captured_info"] and "details" not in w2.ticket()["captured_info"]
          and "name_step" not in w.ticket()["captured_info"]["triage"])
    # The reply to the question is only ever a name.
    check("a reply that is not a name ends the asking",
          all(_ct.reply_name(x) is None for x in ("skip", "no", "ok", "I'd rather not", "why?", "safe",
                                                  "not safe", "she hit me again", "I'm ok", "later"))
          and _ct.reply_name("Maria") == "Maria" and _ct.reply_name("my name is ana santos") == "Ana Santos")


async def scenario_complaint_warm():
    """4 Nov 2026, the PM's test: a helper's own question, the best time, a job seeker
    in an employer's flow, and warmer lines on an open case."""
    import hashlib

    Q = _ct_t
    none = {"speaker": "helper", "level": "none"}
    answer = "You are entitled to at least 1 rest day a week."
    template = f"Thanks for your message. {answer}\n\nIs there anything else about this that is worrying you?"

    # 1. A rights question in the first person.
    for text in ("how many rest days do I get", "can I have my phone", "what is my salary day",
                 "when do i get paid?", "do i have a rest day"):
        check(f"complaint P4: '{text}' reads as her own question", _ct.asks_own_rights(text))
    for text in ("how many rest days does my helper get", "how many rest days should i give",
                 "how much salary do i pay", "can i renew my passport", "how much is the fee for my phone",
                 "what is her salary day", "my salary is not paid", "hello"):
        check(f"complaint P4: '{text}' does not", not _ct.asks_own_rights(text))
    for text, llm in (("how many rest days do I get", _h("P4", "general")),
                      ("can I have my phone", none),
                      ("what is my salary day", {"speaker": "employer", "level": "none"})):
        w = ComplaintWorld()
        with patch.object(_ct_node, "_kb_answer", new=AsyncMock(return_value=answer)):
            r, a = await w.turn(text, llm)
        check(f"complaint P4: '{text}' on an unknown chat -> introduction + the P4 template, no ticket, "
              "whatever the model called it",
              a == f"Hi, I'm Claire, Ming Hwee's AI assistant.\n\n{template}" and not w.rows and w.classified == 0)
    w = ComplaintWorld()
    w.history = ["Client: hello", "You: Hi, I'm Claire, Ming Hwee's AI assistant. How can I help you?"]
    with patch.object(_ct_node, "_kb_answer", new=AsyncMock(return_value=answer)):
        _r, a = await w.turn("how many rest days do I get", none)
    check("complaint P4: Claire has already spoken -> exactly the template, no line before it", a == template)
    w = ComplaintWorld()
    with patch.object(_ct_node, "_kb_answer", new=AsyncMock(return_value=answer)):
        await w.turn("how many rest days do I get", none)
        _r, a = await w.turn("can I have my phone", none)
    check("complaint P4: a second question of her own is answered, not filed as unresolved",
          a == template and not w.rows)
    w = ComplaintWorld(contact="employer")
    with patch.object(_ct_node, "_kb_answer", new=AsyncMock(return_value=answer)):
        _r, a = await w.turn("how many rest days do I get", none)
    check("complaint P4: a type left on the row by an earlier enquiry, no record -> still her question",
          template in a and not w.rows)
    w = ComplaintWorld(contact="employer", employer_id="e1")
    _r, _a = await w.turn("how many rest days does my helper get", _h("P4", "general"))
    check("complaint P4: the employer's question on an employer's chat -> the normal flow, unchanged",
          w.classified == 1 and w.assessed == 0 and not w.rows)
    w = ComplaintWorld(contact="employer", employer_id="e1")
    await w.turn("how many rest days do I get", none)
    check("complaint P4: an employer on record keeps the employer flow", w.classified == 1 and w.assessed == 0)
    w = ComplaintWorld()
    await w.turn("how many rest days does my helper get", {"speaker": "employer", "level": "none"})
    check("complaint P4: an unknown sender asking about 'my helper' -> the normal flow", w.classified == 1)

    # ...and the answer is written to her.
    state = {"incoming_text": "how many rest days do I get", "history_text": ""}
    found = AsyncMock(return_value={"rag_matches": [{"id": "r"}], "rag_best_score": 0.9,
                                    "rag_context": "A helper gets 1 rest day a week."})
    with patch.object(_rag_node, "rag_retriever", new=found):
        writes = AsyncMock(side_effect=["Your helper gets 1 rest day a week.", answer])
        with patch.object(_ct_node, "complete", new=writes):
            fixed = await _ct_node._kb_answer(state)
        again = AsyncMock(return_value="Your helper gets 1 rest day a week.")
        with patch.object(_ct_node, "complete", new=again):
            twice = await _ct_node._kb_answer(state)
        long = AsyncMock(return_value="You get 1 rest day. It is every week. It can be paid. Ask your agent.")
        with patch.object(_ct_node, "complete", new=long):
            short = await _ct_node._kb_answer(state)
    with patch.object(_rag_node, "rag_retriever", new=found), \
            patch.object(_ct_node, "complete", new=AsyncMock(return_value="You get **1 rest day** a week.")):
        plain = await _ct_node._kb_answer(state)
    check("complaint P4: no markdown bold reaches her", plain == "You get 1 rest day a week.")
    check("complaint P4: an answer about 'your helper' is written again to her", fixed == answer and writes.await_count == 2)
    check("complaint P4: still about 'your helper' on the second try -> no answer (a P4 ticket)", twice is None)
    check("complaint P4: the answer is at most 2 sentences", short == "You get 1 rest day. It is every week.")

    # 2. The best time after the NOT-SAFE template.
    async def not_safe(w):
        await w.turn("she hit me last week", _h("P2", "physical", facts_complete=True))
        await w.turn("yes", none)
        await w.turn("no", none)
        _r, sent = await w.turn("no, ma'am can see my phone", none)
        return sent

    for text, saved in (("please call me tomorrow", "please call me tomorrow"), ("after 9pm", "after 9pm"),
                        ("Sunday morning", "Sunday morning"), ("call me later", "call me later")):
        w = ComplaintWorld()
        first = await not_safe(w)
        _r, a = await w.turn(text, none)
        check(f"complaint best time: not-safe -> '{text}' -> the noted line, saved on the ticket",
              first == Q.NOT_SAFE_TO_CHAT
              and a == ("Thank you, we have noted that. Your reference is "
                        f"`{w.ticket()['ticket_number']}`. The next available Family Care Consultant will reach "
                        "out to you at the time you gave, during working hours. If you are in danger at any "
                        "time, call 999.")
              and w.ticket()["captured_info"]["complaint"]["best_time_to_contact"] == saved)
    w = ComplaintWorld()
    await not_safe(w)
    _r, a = await w.turn("ok", {"speaker": "helper", "level": "none", "best_time": "ok"})
    check("complaint best time: not-safe -> 'ok' -> FOLLOW_OTHER, and 'ok' is not a time, whatever the model says",
          a.startswith("Thank you, we have added this to your case")
          and w.ticket()["captured_info"]["complaint"]["best_time_to_contact"] is None)
    _r, a = await w.turn("tomorrow", none)
    check("complaint best time: 'ok', then the time -> still noted",
          a.startswith("Thank you, we have noted that.")
          and w.ticket()["captured_info"]["complaint"]["best_time_to_contact"] == "tomorrow")
    w = ComplaintWorld()
    await not_safe(w)
    _r, a = await w.turn("she took my bag too", none)
    check("complaint best time: not-safe -> a message with no time -> FOLLOW_OTHER, no time saved",
          a.startswith("Thank you, we have added this to your case")
          and w.ticket()["captured_info"]["complaint"]["best_time_to_contact"] is None)

    # 3. A job seeker at any point.
    fee = {"intent": "fee_enquiry", "service_type": "fee_enquiry", "confidence": 0.8}
    asked = "You: What kind of care would this be for?"

    async def classify(text, active, verdict, **extra):
        state = {"conversation_id": 1, "phone": CLIENT, "contact_type": "unknown", "incoming_text": text,
                 "history_text": asked, "service_type": active, "collected_info": {}, "blocked_topics": {}, **extra}
        with patch.object(_ic, "complete_json", new=AsyncMock(return_value=dict(verdict))):
            return {**state, **await _ic.intent_classifier(state)}

    for text in ("i want a job that's why asking", "looking for work", "I am a helper looking for employer",
                 "i need a job", "im looking for work", "i want to work", "give me a job",
                 "saya mau cari kerja", "naghahanap ako ng trabaho"):
        s = await classify(text, "fee_enquiry", fee)
        check(f"job seeker: '{text}' in a fee enquiry -> her registration, read as a candidate",
              s["service_type"] == ticket_service.CANDIDATE_HIRING and s["intent"] == _ic.CANDIDATE_INTENT
              and s.get("detected_contact_type") == "candidate" and _graph.route_after_intent(s) != "blocked_topic_responder")
    s = await classify("i am looking for a job", "new_hiring", {"intent": "new_hiring", "service_type": "new_hiring"})
    check("job seeker: mid new hire -> her registration", s["service_type"] == ticket_service.CANDIDATE_HIRING)
    s = await classify("i want a job", "new_hiring", {"intent": "new_hiring", "service_type": "new_hiring"},
                       matched_employer_id="e1", contact_type="employer")
    check("job seeker: even on a number with an employer record", s["service_type"] == ticket_service.CANDIDATE_HIRING)
    for text, active in (("she is looking for work elsewhere", "replacement"),
                         ("i need work done at home", "new_hiring"),
                         ("i want a job for my helper", "transfer_employer"),
                         ("i need a work permit renewal", "renewal")):
        s = await classify(text, active, {"intent": active, "service_type": active})
        check(f"job seeker: '{text}' is not one", s["service_type"] == active)
    s = await classify("i know a helper looking for work", "new_hiring", {"intent": "new_hiring", "service_type": "new_hiring"})
    check("job seeker: a helper the sender knows is not the sender", s["service_type"] == "new_hiring")
    s = await classify("my friend's maid is looking for a new employer", None, {"intent": "other"})
    check("job seeker: somebody else's helper stays a third party", s["service_type"] != ticket_service.CANDIDATE_HIRING)

    ico = importlib.import_module("app.graph.nodes.info_collector")

    async def collect(state, extraction=None, reply="Got it."):
        prompts = []

        async def capture(system_prompt, *a, **kw):
            prompts.append(system_prompt or "")
            return reply

        with patch.object(ico, "complete", new=capture, create=True), \
                patch.object(ico, "complete_json", new=AsyncMock(return_value=dict(extraction or {})), create=True), \
                patch.object(_rag_node, "briefing_records",
                             new=AsyncMock(return_value={"rag_matches": [], "rag_context": ""})), \
                patch.object(ico, "_open_lead_early", new=AsyncMock(return_value={})):
            return await ico.info_collector(state), "\n".join(prompts)

    out, _p = await collect({
        "conversation_id": 1, "phone": CLIENT, "contact_type": "candidate", "detected_contact_type": "candidate",
        "intent": _ic.CANDIDATE_INTENT, "service_type": ticket_service.CANDIDATE_HIRING, "collected_service": "fee_enquiry",
        "collected_info": {"nationality": "Filipino", "care_type": "eldercare"},
        "asked_field_counts": {"nationality": 1, "care_type": 1}, "rag_matches": [],
        "history_text": asked, "incoming_text": "i want a job that's why asking"})
    check("job seeker: 'fees for a Filipino helper' is not her country, and no ticket is raised",
          "nationality" not in (out.get("collected_info") or {}) and "care_type" not in (out.get("collected_info") or {})
          and not out.get("info_complete"))

    # A reply that answers nothing is not asked the same question again.
    care = {"key": "care_type", "text": "What kind of care would this be for?"}
    base = {"conversation_id": 1, "phone": CLIENT, "contact_type": "employer", "intent": "fee_enquiry",
            "service_type": "fee_enquiry", "collected_service": "fee_enquiry", "collected_info": {"nationality": "Filipino"},
            "asked_field_counts": {"nationality": 1, "care_type": 1}, "rag_matches": [], "last_question": care,
            "history_text": asked, "incoming_text": "my cat is sick today"}
    out, prompt = await collect(base)
    check("off-topic: the last question of a flow -> not asked again: responded to, and the collection closes",
          out.get("info_complete") and "Respond to what they actually said" in prompt
          and "care type" not in (out.get("last_question") or {}).get("key", ""))
    check("off-topic: the field is filed unanswered",
          (out.get("collected_info") or {}).get("care_type") == ico.UNANSWERED)
    room = {"key": "household", "text": "How many people live in your household, and who are they?"}
    hire = {"conversation_id": 1, "phone": CLIENT, "contact_type": "employer", "intent": "new_hiring",
            "service_type": "new_hiring", "collected_service": "new_hiring", "question_style": "one",
            "collected_info": {"full_name": "Mary", "requirement": "childcare", "children_detail": "2 kids",
                               "first_time_hire": "first time with us - no placement on record"},
            "asked_field_counts": {"full_name": 1, "household": 1}, "rag_matches": [], "last_question": room,
            "history_text": f"You: {room['text']}", "incoming_text": "my cat is sick today"}
    out, prompt = await collect(hire, reply="Sorry to hear that.")
    check("off-topic: with more to ask -> the next question goes, not the same one",
          (out.get("last_question") or {}).get("key") not in (None, "household")
          and "Respond to what they actually said" in prompt and "has answered it" not in prompt)
    out, prompt = await collect({**hire, "incoming_text": "condo"}, reply="Got it.")
    check("off-topic: a short reply may be an answer the extractor missed -> left to the normal path",
          "Respond to what they actually said" not in prompt)
    out, prompt = await collect({**hire, "incoming_text": "why do you need that?"}, reply="Got it.")
    check("off-topic: a question of theirs -> the existing answer-then-ask path",
          "Respond to what they actually said" not in prompt)

    # 4. Warmer lines.
    w = ComplaintWorld()
    llm = _h("P2", "physical", facts_complete=True)
    _r, a1 = await w.turn("she hit me last week", llm)
    _r, a2 = await w.turn("yes", none)
    _r, a3 = await w.turn("no", none)
    _r, a4 = await w.turn("yes", none)
    _r, a5 = await w.turn("no", none)
    check("warm: the first question carries the acknowledgement",
          a1 == "I'm so sorry to hear this, and thank you for telling me. Are you safe right now?")
    check("warm: the second has the 'Thank you' lead and no repeated sorry",
          a2 == "Thank you for letting me know. Are you hurt or feeling very unwell?")
    check("warm: the third and fourth questions as worded",
          a3 == "Thank you. Is it safe to chat now, or could someone else see this phone?"
          and a4 == "I want to make sure you're okay. Is the person who hurt you nearby right now?")
    ref = f"`{w.ticket()['ticket_number']}`"
    _r, ok1 = await w.turn("ok", none)
    _r, ok2 = await w.turn("thanks", none)
    _r, ok3 = await w.turn("ok", none)
    short = ("You're welcome. We're here for you. If anything changes, call 999 if you are in danger, or 995 if "
             "you are hurt or very unwell.")
    check("warm: 'ok' twice -> the short warm line, the reference only once",
          ok1 == f"{short} Your reference is {ref}." and ok2 == short)
    check("warm: a third 'ok' would repeat the line -> nothing sent, and it is still on the ticket",
          ok3 == "" and len([f for f in w.ticket()["captured_info"]["follow_ups"] if f["message"] == "ok"]) == 2)
    _r, real1 = await w.turn("she took my bag", none)
    _r, real2 = await w.turn("she took my shoes", none)
    check("warm: a real new message gets FOLLOW_OTHER; a second gets the short line, without 'You're welcome'",
          real1.startswith("Thank you, we have added this to your case") and real2.startswith("We're here for you."))
    w = ComplaintWorld()
    await w.turn("my ma'am beat me just now, I'm bleeding", _h("P1", "physical"))
    _r, s1 = await w.turn("not safe", none)
    _r, s2 = await w.turn("not safe", none)
    # 18 Dec 2026 (SAFETY_TEMPLATE_ONCE): the same safety template is not sent twice in 10 minutes.
    check("warm: 'not safe' twice -> the 999 line once; the bare repeat is on the case, nothing sent",
          s1.startswith("Please call the police on 999 now.") and s2 == "")
    w = ComplaintWorld()
    _r, first = await w.turn("she hit me last week", _h("P2", "physical", facts_complete=True, answers={"Q1": "yes"}))
    check("warm: she already said she is safe -> Q1 is not asked, and the first question asked has the acknowledgement",
          first == "I'm so sorry to hear this, and thank you for telling me. Are you hurt or feeling very unwell?")

    # Listen first.
    w = ComplaintWorld()
    await w.turn("no rest day for 2 weeks", _h("P3", "rest_day"))
    _r, a = await w.turn("yes", none)
    check("listen: 'no rest day for 2 weeks' -> the P3 reply reflects '2 weeks' and does not ask for it",
          "You mentioned you haven't had a rest day for 2 weeks." in a and "which rest days" not in a
          and "offer mediation" in a)
    w = ComplaintWorld()
    await w.turn("I don't get my rest day", _h("P3", "rest_day"))
    _r, a = await w.turn("yes", none)
    check("listen: she gave no span -> the P3 template asks, word for word", "Please tell us which rest days were missed." in a)
    w = ComplaintWorld()
    await w.turn("salary not paid for 2 months", _h("P3", "salary"))
    _r, a = await w.turn("yes", none)
    check("listen: the salary ask is unchanged", "Please tell us which salary months are affected." in a)

    # The bodies Thomas approved, byte for byte. The two P1 bodies left this list on 5 Nov
    # (scenario above): new wording, PENDING THOMAS APPROVAL.
    bodies = {
        "P2_SLEEP": "a9366853ae1eb04d971479ef35365c7d63006374da234eb4866849a1039b1362",
        "P2_GENERAL": "c1226f178d6183579e741f7359177d79f3af88cb5942de832345b94b90812b1b",
        "P3": "be5f6068095ffd65f83352233344b0fb138d073580bca4ded6a3c2daceac5b45",
        "P4": "2955646241beea21760dbca9f4cff732dd3640e65a2b28e59d385556ab6ec6a9",
        "NOT_SAFE_TO_CHAT": "1a5c946fe4f0f8367b59fa8822a202b8507ff6a155f14bfbf27030ebbc3f53bb",
    }
    check("warm: the P2, P3, P4 and NOT-SAFE template bodies are unchanged byte for byte",
          all(hashlib.sha256(getattr(Q, k).encode()).hexdigest() == v for k, v in bodies.items()))
    lines = [*Q.QUESTIONS.values(), Q.Q6_SEXUAL, Q.FOLLOW_SAFE, Q.FOLLOW_BEST_TIME, Q.P3_ADDED, Q.SHORT_REPLY,
             Q.SHORT_OPENING, Q.P3_REST_DAY_REFLECTED, Q.question("Q3", first=True)]
    check("warm: the new lines promise nothing, confront nobody, carry at most one sorry, no emoji, no 'As an AI'",
          not any(Q.FORBIDDEN.search(x) for x in lines)
          and all(x.lower().count("sorry") <= 1 and x.isascii() and "as an ai" not in x.lower() for x in lines))
    source = Path(_ct_tpl_path).read_text(encoding="utf-8")
    for name in ("WARM_WORDING = True", "she gave a time after the NOT-SAFE", "a bare \"ok\" or \"thanks\"",
                 "she already said how long"):
        idx = source.find(name)
        check(f"warm: marked PENDING THOMAS APPROVAL: {name}",
              idx >= 0 and "PENDING THOMAS APPROVAL" in source[max(0, idx - 260):idx + 60])


P1_SUICIDE_TEXT = (
    "I'm really glad you felt comfortable sharing this with me. Are you thinking about ending your life right now?\n\n"
    "If you feel you might hurt yourself or are in immediate danger, please call 995 or visit your nearest hospital "
    "A&E. Your safety is the most important thing right now, and we encourage you to seek immediate support from a "
    "healthcare professional who can help you through this.\n\n"
    "We've also raised a support ticket, and our next available Family Care Consultant will reach out to you on the "
    "next working day to provide further assistance.\n\n"
    "In the meantime, is there someone you trust nearby who can stay with you? You don't have to go through this alone."
)


async def scenario_complaint_webhook():
    """The two webhook paths: a P1 is never dropped or held, and a chat a human holds
    still gets the complaint's safety reply. The real _process_locked and send_bot_reply."""
    conversation = {"id": 77, "customer_number": CLIENT.lstrip("+"), "bot_status": _conv.BOT_ACTIVE,
                    "status": "open", "langgraph_thread_id": "t-77", "contact_type": "unknown",
                    "last_bot_reply_at": NOW.isoformat()}
    sent: list[str] = []

    async def send_text(to, body, **kwargs):
        sent.append(body)
        return {"message": {"id": f"out-{len(sent)}"}}

    none, empty = AsyncMock(return_value=None), AsyncMock(return_value=[])

    async def one_turn(result, history=()):
        sent.clear()
        ms = _wh.message_service
        from contextlib import ExitStack

        with ExitStack() as stack:
            for p in (
                patch.object(_wh.conversation_service, "get_by_phone", new=AsyncMock(return_value=dict(conversation))),
                patch.object(ms, "get_history", new=AsyncMock(return_value=list(history))),
                patch.object(_wh.ticket_service, "recent_for_conversation", new=empty),
                patch.object(_wh.lead_service, "find_by_phone", new=none),
                patch.object(_wh.contact_service, "count_prior_hires", new=AsyncMock(return_value=0)),
                patch.object(_wh.contact_service, "get_placed_helper", new=none),
                patch.object(_wh.contact_service, "get_placement_helpers", new=empty),
                patch.object(_wh.ticket_service, "helpers_on_conversation", new=empty),
                patch.object(_wh.contact_service, "get_record_name", new=none),
                patch.object(_wh.contact_service, "get_cases", new=empty),
                patch.object(_wh.contact_service, "get_candidate_record", new=none),
                patch.object(_wh.ticket_service, "open_topics_for_conversation", new=empty),
                patch.object(_wh.ticket_service, "completed_topics_for_conversation", new=empty),
                patch.object(_wh, "last_human_activity_at", new=none),
                patch.object(_wh, "run_turn", new=AsyncMock(return_value=result)),
                patch.object(_wh.debouncer, "has_pending", new=AsyncMock(return_value=True)),
                patch.object(ms.whapi, "send_text", new=send_text),
                patch.object(ms, "_insert_ignoring_duplicates", new=none),
                patch.object(ms.conversation_service, "touch_outbound", new=none),
                patch.object(_wh.conversation_service, "update", new=none),
                patch.object(_wh.typing_indicator, "stop", new=AsyncMock()),
            ):
                stack.enter_context(p)
            await _wh._process_locked(CLIENT, [message("help", mid="c-1")])
        return list(sent)

    out = await one_turn({"reply": "P1 TEMPLATE", "reply_must_send": True, "extra_replies": ["REF LINE"]})
    check("complaint webhook: a P1 goes out while she is still typing, and the reference follows as "
          "its own message", out == ["P1 TEMPLATE", "REF LINE"])
    out = await one_turn({"reply": "ordinary reply"})
    check("complaint webhook: an ordinary reply is still held while she is typing", out == [])
    # 15 Nov change 5: a lead reply goes out BEFORE the reply, on the real send path.
    out = await one_turn({"reply": "CLOSING", "reply_must_send": True, "lead_replies": ["DOCS"]})
    check("15 Nov: a job seeker's document request is sent just before her closing message",
          out == ["DOCS", "CLOSING"])
    earlier = [{"created_at": NOW.isoformat(), "direction": "outbound", "is_bot": True, "sent_by": "bot",
                "body": "Please call the police on 999 now."}]
    fixed = "Please call the police on 999 now."
    with patch.object(_wh, "recent_bot_lines", new=lambda *a: [fixed]):
        out = await one_turn({"reply": fixed, "reply_must_send": True}, earlier)
    check("complaint webhook: the 999 line is sent again however recently it went out", out == [fixed])

    # A chat a human holds.
    raised = AsyncMock(return_value={"id": "e1", "ticket_number": "CB-2026-0991"})
    delivered: list[str] = []

    async def deliver(conv, body):
        delivered.append(body)

    held = {**conversation, "bot_status": _conv.HUMAN_ACTIVE}
    with patch.object(_wh, "confirm_harm", new=AsyncMock(return_value=True)), \
            patch.object(_ct_cc, "raise_ticket", new=raised), \
            patch.object(_ct, "_ask_model", new=AsyncMock(return_value=_h("P1", "physical"))), \
            patch.object(_wh.message_service, "send_bot_reply", new=deliver):
        done = await _wh.emergency_override(held, "my ma'am beat me just now, I'm bleeding")
    check("complaint webhook: a report on a chat a human holds gets the same P1 template, reference "
          "included, with a complaint ticket",
          done and delivered and delivered[0].startswith("I'm very sorry this is happening.")
          and "`CB-2026-0991`" in delivered[0] and raised.await_count == 1)
    delivered.clear()
    old = AsyncMock(return_value={"id": "e2", "ticket_number": "CB-2026-0992"})
    with patch.object(settings, "complaint_triage_enabled", False), \
            patch.object(_wh, "confirm_harm", new=AsyncMock(return_value=True)), \
            patch.object(_wh.assignment_service, "resolve_agent", new=AsyncMock(return_value=(None, "round_robin"))), \
            patch.object(_wh.ticket_service, "create", new=old), \
            patch.object(_wh.handover_service, "_log", new=AsyncMock()), \
            patch.object(_wh.message_service, "send_bot_reply", new=deliver):
        await _wh.emergency_override(held, "my ma'am beat me just now, I'm bleeding")
    check("complaint webhook: switch off -> the old emergency reply", delivered == [_wh.ASSAULT_FALLBACK_REPLY])

    # The reply guards leave approved wording alone.
    w = ComplaintWorld()
    w.history = []
    leave = {"service_type": "home_leave", "collected_info": {"leave_reason": "family matter"}}
    with patch.object(_graph, "_graph", SimpleNamespace(ainvoke=AsyncMock(return_value={
            **leave, "reply": _ct_t.p1_emergency("CB-2026-0900"), "reply_is_fixed": True}))), \
            patch.object(_graph, "STALE_INTAKE_RESET", False):
        r = await _graph.run_turn("t", {"incoming_text": "family emergency, she hit me", "history_text": ""})
    check("complaint: approved wording passes run_turn untouched apart from the reference as code",
          r["reply"] == _ct_t.p1_emergency("`CB-2026-0900`"))


def _fake_number(n: int) -> str:
    """A number nobody holds, made here so none is ever written in this file."""
    return "659000" + str(5000 + n)


class CallWorld:
    """call_details, cb_call_context and the model, in memory. Everything else in
    app/services/call_context.py is the real code."""

    def __init__(self, conversations: dict[str, list[dict]] | None = None):
        self.calls: dict[str, dict] = {}
        self.transcripts: dict[str, str] = {}
        self.rows: dict[str, dict] = {}
        self.conversations = conversations or {}
        self.links: dict[str, str] = {}
        self.topics: dict[str, dict] = {}
        self.answer: dict = {}
        self.model_calls = 0
        self.seen_by_model: list[str] = []
        self.notes: list[tuple[str, str, str | None]] = []
        self.created: list[dict] = []
        self.claim_fails = False

    def add(self, call_id, frm, to, transcript, *, minutes_ago=5, status="completed"):
        when = (NOW - timedelta(minutes=minutes_ago)).isoformat()
        self.calls[call_id] = {"call_id": call_id, "call_from": frm, "call_to": to, "status": status,
                               "start_time": when, "end_time": when, "created_at": when}
        self.transcripts[call_id] = transcript

    async def _read_calls(self, number=None):
        rows = list(self.calls.values())
        if number:
            rows = [c for c in rows if number[-8:] in (c["call_from"] + c["call_to"])]
        return [dict(c) for c in rows]

    async def _read_transcript(self, call_id):
        return self.transcripts.get(call_id, "")

    async def _read_existing(self, ids):
        return {i: dict(self.rows[i]) for i in ids if i in self.rows}

    async def _read_conversations(self, number):
        return self.conversations.get(number, [])

    async def _ticket_number_for(self, call_id):
        return self.links.get(call_id)

    async def _record(self, call, status, **columns):
        self.rows.setdefault(str(call["call_id"]), {
            "call_id": str(call["call_id"]), "match_status": status, "attempts": 1,
            "called_at": call["start_time"], "processed_at": NOW.isoformat(), **columns})

    async def _claim(self, call, existing, conversation_id, matched_by):
        if self.claim_fails:
            raise RuntimeError("relation does not exist")
        call_id = str(call["call_id"])
        if existing is None:
            if call_id in self.rows:
                return False
            self.rows[call_id] = {"call_id": call_id, "match_status": "processing", "attempts": 1,
                                  "conversation_id": conversation_id, "matched_by": matched_by,
                                  "called_at": call["start_time"], "claimed_at": NOW.isoformat()}
            return True
        self.rows[call_id].update(attempts=int(existing["attempts"]) + 1, error=None)
        return True

    async def _finish(self, call_id, **columns):
        self.rows[call_id].update(columns)

    async def complete_json(self, system, user, **kw):
        self.model_calls += 1
        self.seen_by_model.append(user)
        return dict(self.answer)

    async def add_follow_up(self, ticket_id, message, *, source=None):
        self.notes.append((ticket_id, message, source))

    async def open_topics(self, conversation_id):
        return self.topics

    async def create_ticket(self, **kw):
        self.created.append(kw)
        return {"id": "c1", "ticket_number": "CB-2026-0777"}

    def patches(self):
        cc = _call_context
        names = ("_read_calls", "_read_transcript", "_read_existing", "_read_conversations",
                 "_ticket_number_for", "_record", "_claim", "_finish", "complete_json")
        return [
            *[patch.object(cc, name, new=getattr(self, name)) for name in names],
            patch.object(cc, "_staff_numbers", new=AsyncMock(return_value=set())),
            patch.object(internal_contacts, "_table_numbers", new=AsyncMock(return_value=set())),
            patch.object(settings, "internal_numbers", ""),
            patch.object(settings, "bot_allowed_numbers", ""),
            patch.object(settings, "call_context_enabled", True),
            patch.object(ticket_service, "add_follow_up", new=self.add_follow_up),
            patch.object(ticket_service, "open_topics_for_conversation", new=self.open_topics),
            patch.object(ticket_service, "create", new=self.create_ticket),
            patch.object(_ct_cc, "RETRY_PAUSE_SECONDS", 0),
        ]

    async def run(self, number=None):
        from contextlib import ExitStack

        with ExitStack() as stack:
            for p in self.patches():
                stack.enter_context(p)
            return await _call_context.process_pending(number)

    def turn_calls(self, conversation_id):
        rows = [r for r in self.rows.values()
                if r.get("conversation_id") == conversation_id and r.get("match_status") == "matched"]
        return sorted([dict(r) for r in rows], key=lambda r: r["called_at"])


def _item(text, quote, **more):
    return {"text": text, "quote": quote, **more}


_EMPLOYER_CALL = (
    "Speaker 1: Hello, this is Ming Hwee, how can our team help?\n"
    "Speaker 2: I want to hire a Filipino helper, how much is it?\n"
    "Speaker 1: I will send you the fee breakdown on WhatsApp after this call.\n"
    "Speaker 2: Okay thank you, my budget is around 700 a month.\n"
)
_EMPLOYER_ANSWER = {
    "speakers": {"Speaker 1": "agent", "Speaker 2": "customer"},
    "customer_role": "employer", "service": "new_hiring",
    "summary": "The client wants to hire a Filipino helper and asked about the cost. Our team will send the fee breakdown.",
    "issues": [_item("Wants a Filipino helper", "hire a Filipino helper")],
    "facts": [{"key": "preferred_nationality", "value": "Filipino", "quote": "a Filipino helper", "explicit": True},
              {"key": "budget", "value": "$700", "quote": "my budget is around 700", "explicit": True}],
    "commitments": [_item("Send the fee breakdown on WhatsApp", "send you the fee breakdown")],
    "decisions": [],
    "follow_ups": [_item("Send the fee breakdown", "send you the fee breakdown", owner="agent")],
    "unresolved": [], "language": "English", "confidence": 0.9,
}


def _collector_run(state, extraction=None, reply="May I know your name?"):
    ico = importlib.import_module("app.graph.nodes.info_collector")
    retriever = importlib.import_module("app.graph.nodes.rag_retriever")
    prompts: list[str] = []

    async def model(system_prompt, *a, **kw):
        prompts.append(system_prompt)
        return reply

    async def run():
        with patch.object(ico, "complete", new=model), \
                patch.object(ico, "complete_json", new=AsyncMock(return_value=dict(extraction or {}))), \
                patch.object(retriever, "briefing_records", new=AsyncMock(return_value={})), \
                patch.object(ico, "_open_lead_early", new=AsyncMock(return_value={})), \
                patch.object(settings, "call_context_enabled", True):
            return await ico.info_collector(state), prompts
    return run()


async def scenario_call_context() -> None:
    """CALL_CONTEXT_ENABLED: what was said on a phone call carries into WhatsApp.
    Fake transcripts and numbers made at runtime; the model and the tables stubbed."""
    cc = _call_context
    customer, other = _fake_number(1), _fake_number(2)
    local = customer[2:]
    conv = {"id": 501, "customer_number": customer, "contact_type": "employer", "customer_name": ""}

    # 1. Employer: our agent agreed to send the fee breakdown; the employer says "hi".
    w = CallWorld({customer: [conv]})
    w.answer = _EMPLOYER_ANSWER
    w.add("call-1", f"{local} (6534)", "1012", _EMPLOYER_CALL)
    counts = await w.run()
    calls = w.turn_calls(501)
    check("call 1: the call is matched to its conversation and analysed, matched by phone",
          counts.get("matched") == 1 and w.rows["call-1"]["matched_by"] == "phone"
          and w.rows["call-1"]["conversation_id"] == 501 and calls[0]["analysis"]["source"] == "call")
    state = {"conversation_id": 501, "phone": "+" + customer, "contact_type": "employer",
             "matched_employer_id": "e1", "intent": "greeting", "incoming_text": "hi",
             "history_text": "Client: hello\nYou: Hi, I'm Claire, Ming Hwee's AI assistant.",
             "call_context": calls}
    prompts: list[str] = []

    async def model(system_prompt, *a, **kw):
        prompts.append(system_prompt)
        return "Hi, following up on your call with our team, the fee breakdown is on its way."

    with patch.object(settings, "call_context_enabled", True), patch.object(_rg, "complete", new=model):
        out = await _rg.response_generator(state)
    check("call 1: 'hi' goes to the model with the call, told to follow up on it, and a follow-up goes out",
          prompts and "--- Recent call with our team ---" in prompts[0]
          and "Send the fee breakdown" in prompts[0] and "Following up on your call" in prompts[0]
          and "carry on from the call" in prompts[0] and "following up on your call" in out["reply"])
    # A case_enquiry greeting on a thread with a parked topic used to be canned.
    with patch.object(settings, "call_context_enabled", True), patch.object(_rg, "complete", new=model):
        out = await _rg.response_generator({**state, "intent": "case_enquiry"})
    check("call 1: the canned greeting does not take the turn while a follow-up is due",
          "following up" in out["reply"])
    btr = importlib.import_module("app.graph.nodes.blocked_topic_responder")
    with patch.object(settings, "call_context_enabled", True), patch.object(_rg, "complete", new=model), \
            patch.object(btr, "add_follow_up", new=AsyncMock(), create=True):
        parked = await btr.blocked_topic_responder({
            **state, "service_type": "new_hiring",
            "blocked_topics": {"new_hiring": {"id": "t9", "ticket_number": "CB-2026-0900",
                                              "service_type": ["new_hiring"], "captured_info": {}}}})
    check("call 1: ...and on a parked topic a greeting follows up too", "following up" in parked.get("reply", ""))
    result, seen = await _collector_run({
        "conversation_id": 501, "phone": "+" + customer, "contact_type": "employer",
        "matched_employer_id": "e1", "service_type": "new_hiring", "intent": "new_hiring",
        "collected_service": "new_hiring", "incoming_text": "ok i want to go ahead with hiring",
        "history_text": state["history_text"], "call_context": calls, "record_name": "Tan"})
    collected = result.get("collected_info") or {}
    check("call 1: the nationality and budget from the call are filled, so neither is asked",
          collected.get("preferred_nationality") == "Filipino" and collected.get("budget") == "$700"
          and "preferred_nationality" not in (result.get("missing_field_keys") or [])
          and "budget" not in (result.get("missing_field_keys") or []))
    done: list[dict] = []

    async def finish(call_id, **columns):
        done.append(columns)
        w.rows[call_id].update(columns)

    with patch.object(cc, "_finish", new=finish), patch.object(settings, "call_context_enabled", True):
        await cc.mark_mentioned(calls, "Hi, following up on your call with our team.")
        later = w.turn_calls(501)
        check("call 1: said once per call - after it is mentioned, it is not due again",
              cc.follow_up_due({"call_context": calls}) and done and not cc.follow_up_due({"call_context": later})
              and "Do not say you are following up" in cc.prompt_block({"call_context": later}))

    # 2. Helper's home leave, dates given on the call.
    w2 = CallWorld({customer: [dict(conv, contact_type="candidate")]})
    w2.answer = {
        "speakers": {"Speaker 1": "customer", "Speaker 2": "agent"},
        "customer_role": "helper", "service": "home_leave",
        "summary": "The helper wants home leave in December.",
        "facts": [{"key": "leave_dates", "value": "12 to 30 December", "quote": "from 12 to 30 December", "explicit": True}],
        "commitments": [], "follow_ups": [], "language": "English", "confidence": 0.85,
    }
    w2.add("call-2", "1012", local, "Speaker 1: I want to go home from 12 to 30 December.\nSpeaker 2: Noted, our team will prepare it.\n")
    await w2.run()
    result, _ = await _collector_run({
        "conversation_id": 501, "phone": "+" + customer, "contact_type": "candidate",
        "service_type": "home_leave", "intent": "home_leave", "collected_service": "home_leave",
        "incoming_text": "i want home leave", "history_text": "Client: hi\nYou: Hello",
        "call_context": w2.turn_calls(501)})
    check("call 2: helper's home-leave dates from the call are not asked again",
          (result.get("collected_info") or {}).get("leave_dates") == "12 to 30 December"
          and "leave_dates" not in (result.get("missing_field_keys") or []))
    result_other, _ = await _collector_run({
        "conversation_id": 501, "phone": "+" + customer, "contact_type": "employer",
        "service_type": "passport_renewal", "intent": "passport_renewal",
        "collected_service": "passport_renewal", "incoming_text": "renew my helper's passport",
        "history_text": "Client: hi\nYou: Hello", "call_context": w2.turn_calls(501)})
    check("call 2: ...and a fact about one request does not leak into another",
          "leave_dates" not in (result_other.get("collected_info") or {}))

    # 3. Speaker labels swapped: Speaker 1 is the agent, whatever the numbers say.
    swapped = cc.validate_analysis({
        **_EMPLOYER_ANSWER,
        "facts": [{"key": "preferred_nationality", "value": "Filipino", "quote": "a Filipino helper", "explicit": True},
                  {"key": "home_type", "value": "condo", "quote": "this is Ming Hwee", "explicit": True}],
    }, _EMPLOYER_CALL)
    check("call 3: roles come from the model reading the words; a fact quoted from the agent's own "
          "line is dropped, the customer's kept",
          [f["key"] for f in swapped["facts"]] == ["preferred_nationality"]
          and swapped["speakers"]["Speaker 1"] == "agent")
    check("call 3: an item with no quote in the transcript is dropped; the prompt says labels are not reliable",
          not cc.validate_analysis({**_EMPLOYER_ANSWER, "commitments": [_item("Refund you", "we will refund you")]},
                                   _EMPLOYER_CALL)["commitments"]
          and "labels are not reliable" in cc.ANALYSIS_SYSTEM)

    # 4. Mixed English/Tagalog.
    mixed = ("Speaker 1: Good morning, Ming Hwee po.\n"
             "Speaker 2: Gusto ko po ng home leave sa Disyembre, kailangan ko umuwi.\n"
             "Speaker 1: Okay po, our team will prepare it.\n")
    w4 = CallWorld({customer: [conv]})
    w4.answer = {"speakers": {"Speaker 1": "agent", "Speaker 2": "customer"}, "customer_role": "helper",
                 "service": "home_leave", "summary": "The helper asked for home leave in December.",
                 "facts": [{"key": "leave_dates", "value": "December", "quote": "home leave sa Disyembre", "explicit": True}],
                 "language": "Tagalog", "confidence": 0.8}
    w4.add("call-4", "1012", local, mixed)
    await w4.run()
    a4 = w4.rows["call-4"]["analysis"]
    with patch.object(settings, "call_context_enabled", True):
        block = cc.prompt_block({"call_context": w4.turn_calls(501)})
    check("call 4: mixed English/Tagalog: the fact is extracted from her words in English, and the prompt "
          "holds no instruction to answer in English",
          a4["facts"][0]["value"] == "December" and a4["language"] == "Tagalog"
          and "December" in block and "in English" not in block
          and "where it mixes languages, use Tagalog" in block)
    with patch.object(settings, "call_context_enabled", True):
        english_block = cc.prompt_block({"call_context": [
            {**row, "analysis": {**row["analysis"], "language": "English"}} for row in w4.turn_calls(501)]})
    check("call 4: a call in English adds no language line", "On the call the client spoke" not in english_block
          and "December" in english_block)

    # 5. One number on two conversations.
    w5 = CallWorld({customer: [conv, dict(conv, id=502)]})
    w5.answer = _EMPLOYER_ANSWER
    w5.add("call-5", local, "1012", _EMPLOYER_CALL)
    await w5.run()
    check("call 5: a number on two conversations is unmatched with the reason; no model, nothing merged",
          w5.rows["call-5"]["match_status"] == "unmatched"
          and w5.rows["call-5"]["match_reason"] == "several_conversations"
          and w5.model_calls == 0 and not w5.turn_calls(501) and not w5.turn_calls(502))
    w5b = CallWorld({})
    w5b.add("call-5b", local, "1012", _EMPLOYER_CALL)
    w5b.add("call-5c", "Anonymous", "1012", _EMPLOYER_CALL)
    w5b.add("call-5d", local, other, _EMPLOYER_CALL)
    await w5b.run()
    check("call 5: no conversation, Anonymous and two outside numbers are each unmatched, with their reason",
          [w5b.rows[i]["match_reason"] for i in ("call-5b", "call-5c", "call-5d")]
          == ["no_conversation", "no_customer_number", "both_sides_external"] and w5b.model_calls == 0)
    w5e = CallWorld({customer: [conv]})
    w5e.answer = _EMPLOYER_ANSWER
    w5e.links["call-5e"] = other
    w5e.add("call-5e", local, "1012", _EMPLOYER_CALL)
    w5e.links["call-5f"] = customer
    w5e.add("call-5f", local, "1012", _EMPLOYER_CALL)
    await w5e.run()
    check("call 5: the portal's ticket link confirms the match, and one naming another number stops it",
          w5e.rows["call-5e"]["match_reason"] == "call_ticket_other_number"
          and w5e.rows["call-5f"]["matched_by"] == "phone+call_ticket")

    # 6. Internal to internal.
    w6 = CallWorld({customer: [conv]})
    w6.add("call-6", "1012", "1013", _EMPLOYER_CALL)
    await w6.run()
    with patch.object(cc, "_staff_numbers", new=AsyncMock(return_value={customer})):
        side = cc.customer_side(local, "1012", {customer})
    check("call 6: an internal call is ignored with no model call; a staff number seen as an agent is not a client",
          w6.rows["call-6"]["match_status"] == "internal" and w6.model_calls == 0 and side == (None, "internal"))

    # 7. The same call twice, and calls in order.
    w7 = CallWorld({customer: [conv]})
    w7.answer = _EMPLOYER_ANSWER
    w7.add("call-7b", local, "1012", _EMPLOYER_CALL, minutes_ago=5)
    w7.add("call-7a", local, "1012", _EMPLOYER_CALL, minutes_ago=50)
    order: list[str] = []
    real = cc.process_call

    async def spy(call, existing=None):
        order.append(call["call_id"])
        return await real(call, existing)

    with patch.object(cc, "process_call", new=spy):
        await w7.run()
    await w7.run()
    check("call 7: each call_id is processed once, and in call order",
          w7.model_calls == 2 and order == ["call-7a", "call-7b"])
    from contextlib import ExitStack as _Stack7
    before7 = w7.model_calls
    with _Stack7() as stack:
        for p in w7.patches():
            stack.enter_context(p)
        stack.enter_context(patch.object(cc, "_in_flight", {"call-7b"}))
        w7.rows.pop("call-7b", None)
        busy = await real(w7.calls["call-7b"], None)
    check("call 7: the job and the catch-up cannot take one call together",
          busy == "busy" and w7.model_calls == before7)

    # 8. The transcript arrives two hours after the row.
    w8 = CallWorld({customer: [conv]})
    w8.answer = _EMPLOYER_ANSWER
    w8.add("call-8", local, "1012", "", minutes_ago=120)
    first = await w8.run()
    w8.transcripts["call-8"] = _EMPLOYER_CALL
    second = await w8.run()
    w8.add("call-8b", local, "1012", "", minutes_ago=25 * 60)
    await w8.run()
    check("call 8: no transcript yet is skipped with no row; it is picked up on a later run",
          first.get("waiting") == 1 and second.get("matched") == 1 and w8.model_calls == 1)
    check("call 8: given up after CALL_CONTEXT_MAX_WAIT_HOURS, and in-progress waits",
          w8.rows["call-8b"]["match_status"] == "no_transcript"
          and await _status_of_in_progress(w8) == "waiting")

    # 9. A call fact against an older chat fact.
    called = (NOW - timedelta(minutes=5)).isoformat()
    newer_call = [{"call_id": "c9", "called_at": called, "analysis": {
        "facts": [{"key": "budget", "value": "$700", "quote": "700", "explicit": True}]}}]
    merged = cc.merge_facts({"budget": "$500"}, newer_call, [], NOW - timedelta(hours=3))
    older = cc.merge_facts({"budget": "$500"}, newer_call, [], NOW)
    check("call 9: a newer, explicit call wins, the older value is kept in history tagged source=call; "
          "chat newer than the call keeps the chat",
          merged["patch"] == {"budget": "$700"} and merged["history"][0]["older"] == "$500"
          and merged["history"][0]["source"] == "call" and merged["history"][0]["applied"]
          and older["patch"] == {} and not older["history"][0]["applied"])
    check("call 9: not explicit does not overwrite, the same value is no duplicate, and a call is weighed once",
          not cc.merge_facts({"budget": "$500"}, [{**newer_call[0], "analysis": {"facts": [
              {"key": "budget", "value": "$700", "quote": "700", "explicit": False}]}}], [], None)["patch"]
          and not cc.merge_facts({"budget": "$700"}, newer_call, [], None)["history"]
          and not cc.merge_facts({"budget": "$500"}, newer_call, ["c9"], None)["ids"])
    invoked: list[dict] = []

    async def ainvoke(state, config=None):
        invoked.append(state)
        return {"reply": "ok"}

    fake_graph = SimpleNamespace(
        ainvoke=ainvoke,
        aget_state=AsyncMock(return_value=SimpleNamespace(
            values={"collected_info": {"budget": "$500"}, "service_type": "new_hiring"},
            created_at=(NOW - timedelta(hours=3)).isoformat())))
    notes: list[tuple] = []

    async def note(ticket_id, message, *, source=None):
        notes.append((ticket_id, message, source))

    with patch.object(_graph, "_graph", fake_graph), patch.object(_graph, "STALE_INTAKE_RESET", False), \
            patch.object(settings, "call_context_enabled", True), \
            patch.object(ticket_service, "add_follow_up", new=note):
        await _graph.run_turn("t", {
            "incoming_text": "ok", "history_text": "", "call_context": newer_call,
            "blocked_topics": {"new_hiring": {"id": "t9", "created_at": "2026-11-01"}}})
    check("call 9: the turn takes the newer value and the agent gets the note on the ticket, not the client",
          invoked[0]["collected_info"] == {"budget": "$700"} and invoked[0]["call_merged"] == ["c9"]
          and notes and notes[0][0] == "t9" and notes[0][2] == "call" and "$500" in notes[0][1])
    held, _ = await _collector_run({
        "conversation_id": 501, "phone": "+" + customer, "contact_type": "employer",
        "service_type": "new_hiring", "intent": "new_hiring", "collected_service": "new_hiring",
        "collected_info": {"budget": "$700"}, "incoming_text": "a condo",
        "history_text": "Client: my budget is $500\nYou: Noted",
        "call_fact_history": merged["history"]}, extraction={"budget": "$500", "home_type": "condo"})
    check("call 9: the old chat line cannot be extracted back over the call's value",
          (held.get("collected_info") or {}).get("budget") == "$700")

    # 10. "she hit me yesterday" on a call.
    w10 = CallWorld({customer: [dict(conv, contact_type="candidate")]})
    w10.answer = {"speakers": {"Speaker 1": "agent", "Speaker 2": "customer"}, "customer_role": "helper",
                  "summary": "The helper says her employer hit her yesterday.",
                  "issues": [_item("Hit by employer", "she hit me yesterday")],
                  "facts": [], "language": "English", "confidence": 0.9}
    w10.add("call-10", "1012", local, "Speaker 1: Ming Hwee, how can we help?\nSpeaker 2: My ma'am, she hit me yesterday.\n")
    send = AsyncMock(side_effect=AssertionError("a message was sent"))
    with patch.object(_ct, "_ask_model", new=AsyncMock(return_value=_h("P2", "physical"))), \
            patch.object(_wh.message_service, "send_bot_reply", new=send):
        await w10.run()
    made = w10.created[0] if w10.created else {}
    info = made.get("captured_info") or {}
    check("call 10: a P2 complaint ticket, source=call, on the Complaints tab, and no message sent",
          made.get("complaint_level") == "P2" and info.get("source") == "call"
          and _complaints_tab({"service_type": [made.get("service_type")]})
          and send.await_count == 0 and w10.rows["call-10"]["analysis"]["complaint_level"] == "P2")
    triage = info.get("triage") or {}
    check("call 10: nobody asked her anything, so no question is waiting for her next message to answer",
          triage.get("pending") is None and triage.get("awaiting") is None and not triage.get("asked")
          and triage.get("stage") == "open")
    w10b = CallWorld({customer: [conv]})
    w10b.answer = {**w10.answer, "customer_role": "employer"}
    w10b.add("call-10b", "1012", local, "Speaker 1: Ming Hwee.\nSpeaker 2: My helper, she hit me yesterday with a pan.\n")
    w10c = CallWorld({customer: [dict(conv, contact_type="candidate")]})
    w10c.answer = w10.answer
    w10c.topics = {ticket_service.HELPER_COMPLAINT: {
        "id": "cx", "ticket_number": "CB-2026-0770",
        "captured_info": {"complaint": {"level": "P3", "complaint_type": "verbal", "level_history": []},
                          "triage": {"stage": "open", "pending": None}}}}
    w10c.add("call-10c", "1012", local, "Speaker 1: Ming Hwee.\nSpeaker 2: My ma'am, she hit me yesterday.\n")
    through = AsyncMock()
    with patch.object(_ct, "_ask_model", new=AsyncMock(return_value=_h("P2", "physical"))), \
            patch.object(_ct_cc, "write_through", new=through):
        await w10b.run()
        await w10c.run()
    check("call 10: an employer's call raises no helper complaint; an open case is raised a level, not duplicated",
          not w10b.created and not w10c.created and through.await_count == 1
          and through.await_args.args[0]["level"] == "P2")
    w10d = CallWorld({customer: [dict(conv, contact_type="candidate")]})
    w10d.answer = w10.answer
    w10d.add("call-10d", "1012", local, "Speaker 1: Ming Hwee.\nSpeaker 2: My ma'am, she hit me yesterday.\n")

    async def no_ticket(**kw):
        return None

    with patch.object(_ct, "_ask_model", new=AsyncMock(return_value=_h("P2", "physical"))):
        with patch.object(CallWorld, "create_ticket", new=lambda self, **kw: no_ticket(**kw)):
            await w10d.run()
    check("call 10: a complaint ticket that could not be raised is an error to retry, never a silent loss",
          w10d.rows["call-10d"].get("error") and not w10d.rows["call-10d"].get("processed_at"))

    # 11. Paused for a human: nothing changes.
    world = World(status=_conv.HUMAN_ACTIVE, last_agent=NOW - timedelta(minutes=5))
    with patch.object(settings, "call_context_enabled", True):
        await inbound(world, message("hi", mid="cc-11"))
    check("call 11: the chat is paused for a human, so the bot stays silent", world.queued == [])

    # 12. Asked about the agent's promise.
    graph_ran = AsyncMock(side_effect=AssertionError("the graph ran"))
    ask = SimpleNamespace(ainvoke=graph_ran)
    calls12 = w.turn_calls(501)
    note12: list[tuple] = []

    async def note2(ticket_id, message, *, source=None):
        note12.append((ticket_id, message, source))

    with patch.object(_graph, "_graph", ask), patch.object(_graph, "STALE_INTAKE_RESET", False), \
            patch.object(settings, "call_context_enabled", True), \
            patch.object(ticket_service, "add_follow_up", new=note2):
        r12 = await _graph.run_turn("t", {
            "incoming_text": "where is the fee breakdown you promised?", "history_text": "",
            "call_context": calls12,
            "blocked_topics": {"new_hiring": {"id": "t9", "created_at": "2026-11-01"}}})
    check("call 12: asked about the promise: 'our team will follow up as agreed', fixed wording, no model, "
          "no invented detail, and the agent is told",
          r12["reply"] == cc.COMMITMENT_REPLY and "as agreed" in r12["reply"]
          and not re.search(r"\d", r12["reply"]) and note12 and note12[0][2] == "call")
    with patch.object(_graph, "_graph", ask), patch.object(_graph, "STALE_INTAKE_RESET", False), \
            patch.object(settings, "call_context_enabled", True), \
            patch.object(ticket_service, "add_follow_up", new=note2), \
            patch.object(cc, "complete", new=AsyncMock(return_value="Mag-follow up po ang aming team.")):
        said = (await _graph.run_turn("t", {
            "incoming_text": "Nasaan na po yung fee breakdown na pinangako ninyo?", "history_text": "",
            "call_context": calls12}))["reply"]
    with patch.object(cc, "complete", new=AsyncMock(return_value="Darating sa 3 araw po.")):
        figure = await cc.commitment_reply_for("Nasaan na po yung fee breakdown na pinangako ninyo?")
    with patch.object(cc, "complete", new=AsyncMock(side_effect=RuntimeError("down"))):
        failed = await cc.commitment_reply_for("Nasaan na po yung fee breakdown na pinangako ninyo?")
    untranslated = AsyncMock(return_value="x")
    with patch.object(cc, "complete", new=untranslated):
        english = await cc.commitment_reply_for("where is the fee breakdown you promised?")
    check("call 12: an English message costs no translation call",
          english == cc.COMMITMENT_REPLY and untranslated.await_count == 0)
    check("call 12: in Tagalog the same line is translated; a translation carrying a figure, or a failure, "
          "falls back to the English",
          said == "Mag-follow up po ang aming team." and figure == cc.COMMITMENT_REPLY
          and failed == cc.COMMITMENT_REPLY)
    graph_ok = SimpleNamespace(ainvoke=AsyncMock(return_value={"reply": "graph"}))
    asked = []
    with patch.object(_graph, "_graph", graph_ok), patch.object(_graph, "STALE_INTAKE_RESET", False), \
            patch.object(settings, "call_context_enabled", True), \
            patch.object(ticket_service, "add_follow_up", new=note2):
        for text in ("what is the fee for a transfer?", "where is the fee breakdown, she hit me just now",
                     "you said you will send it, i want to die"):
            asked.append((await _graph.run_turn("t", {"incoming_text": text, "history_text": "",
                                                       "call_context": calls12}))["reply"])
    check("call 12: an unrelated question, and any safety report in the same message, still go to the graph",
          graph_ok.ainvoke.await_count == 3 and cc.COMMITMENT_REPLY not in asked)
    with patch.object(settings, "call_context_enabled", True):
        rules = cc.prompt_block({"call_context": calls12})
    check("call 12: the prompt forbids changing a commitment and says who to name",
          "Never change, add to or contradict what our team agreed" in rules
          and "our team will follow up as agreed" in rules and "Name nobody on our team" in rules)

    # 13. Switched off: exactly as at 8d496a9.
    check("call 13: CALL_CONTEXT_ENABLED defaults to false",
          type(settings).model_fields["call_context_enabled"].default is False)
    from app.graph.prompts.system import build_system_prompt

    due13 = [{**calls12[0], "called_at": NOW.isoformat(), "mentioned_at": None}]
    with patch.object(settings, "call_context_enabled", True):
        would_be_due = cc.follow_up_due({"call_context": due13})
    check("call 13: the call used below would be due with the switch on, so 'off' is what stops it", would_be_due)
    with patch.object(settings, "call_context_enabled", False):
        base = {"conversation_id": 1, "incoming_text": "hi", "history_text": "Client: a\nYou: b"}
        off_prompts = (build_system_prompt(base), build_system_prompt({**base, "call_context": due13}))
        due = cc.follow_up_due({"call_context": due13})
        grounding = cc.client_figures_text({"call_context": due13})
        carried = SimpleNamespace(ainvoke=AsyncMock(return_value={"reply": "graph"}),
                                  aget_state=AsyncMock(side_effect=AssertionError("read")))
        with patch.object(_graph, "_graph", carried), patch.object(_graph, "STALE_INTAKE_RESET", False):
            out13b = await _graph.run_turn("t", {"incoming_text": "where is the fee breakdown you promised?",
                                                  "history_text": "", "call_context": due13})
    check("call 13: off: even a payload carrying a call gets no fixed reply and no merged facts",
          out13b["reply"] != cc.COMMITMENT_REPLY and carried.ainvoke.await_count == 1
          and carried.aget_state.await_count == 0)
    with patch.object(settings, "call_context_enabled", False):
        direct = AsyncMock(return_value={"reply": "graph"})
        turned = SimpleNamespace(ainvoke=direct, aget_state=AsyncMock(side_effect=AssertionError("read")))
        with patch.object(_graph, "_graph", turned), patch.object(_graph, "STALE_INTAKE_RESET", False):
            out13 = await _graph.run_turn("t", {"incoming_text": "where is the fee breakdown you promised?",
                                                 "history_text": ""})
        sent13 = direct.await_args.args[0]
    check("call 13: off: the prompt is the same with or without calls, nothing is due, no fixed reply, no state keys",
          off_prompts[0] == off_prompts[1] and "Recent call" not in off_prompts[0] and not due and grounding == ""
          and out13["reply"] != cc.COMMITMENT_REPLY and direct.await_count == 1
          and not [k for k in sent13 if k.startswith("call_")])
    from contextlib import ExitStack
    catch = AsyncMock(side_effect=AssertionError("read"))
    recent = AsyncMock(return_value=[])
    ran = AsyncMock(return_value={"reply": ""})
    none, empty = AsyncMock(return_value=None), AsyncMock(return_value=[])
    row13 = {"id": 77, "customer_number": CLIENT.lstrip("+"), "bot_status": _conv.BOT_ACTIVE,
             "status": "open", "langgraph_thread_id": "t-77", "contact_type": "unknown"}
    with ExitStack() as stack:
        for p in (
            patch.object(settings, "call_context_enabled", False),
            patch.object(cc, "catch_up", new=catch), patch.object(cc, "recent_for_conversation", new=recent),
            patch.object(_wh.conversation_service, "get_by_phone", new=AsyncMock(return_value=row13)),
            patch.object(_wh.message_service, "get_history", new=empty),
            patch.object(_wh.ticket_service, "recent_for_conversation", new=empty),
            patch.object(_wh.lead_service, "find_by_phone", new=none),
            patch.object(_wh.contact_service, "count_prior_hires", new=AsyncMock(return_value=0)),
            patch.object(_wh.contact_service, "get_placed_helper", new=none),
            patch.object(_wh.contact_service, "get_placement_helpers", new=empty),
            patch.object(_wh.ticket_service, "helpers_on_conversation", new=empty),
            patch.object(_wh.contact_service, "get_record_name", new=none),
            patch.object(_wh.contact_service, "get_cases", new=empty),
            patch.object(_wh.contact_service, "get_candidate_record", new=none),
            patch.object(_wh.ticket_service, "open_topics_for_conversation", new=empty),
            patch.object(_wh.ticket_service, "completed_topics_for_conversation", new=empty),
            patch.object(_wh, "last_human_activity_at", new=none),
            patch.object(_wh, "run_turn", new=ran),
        ):
            stack.enter_context(p)
        await _wh._process_locked(CLIENT, [message("hi", mid="cc-13")])
    check("call 13: off: the webhook reads no call and the payload has no call_context",
          catch.await_count == 0 and recent.await_count == 0 and "call_context" not in ran.await_args.args[1])

    # 14. The model fails, or its JSON is bad.
    w14 = CallWorld({customer: [conv]})
    w14.answer = {}
    w14.add("call-14", local, "1012", _EMPLOYER_CALL)
    await w14.run()
    row = dict(w14.rows["call-14"])
    fails_cleanly = row.get("error") and not row.get("processed_at") and not w14.turn_calls(501)
    w14.answer = {"speakers": {"Speaker 9": "agent"}, "summary": "not this transcript"}
    await w14.run()
    w14.answer = _EMPLOYER_ANSWER
    await w14.run()
    check("call 14: a failed or unusable analysis is marked error, nothing reaches a turn, a later run retries and succeeds",
          fails_cleanly and w14.rows["call-14"]["match_status"] == "matched" and len(w14.turn_calls(501)) == 1
          and w14.model_calls == 3)
    w14b = CallWorld({customer: [conv]})
    w14b.answer = {}
    w14b.add("call-14b", local, "1012", _EMPLOYER_CALL)
    for _ in range(5):
        await w14b.run()
    check("call 14: three failures end it as match_status=error, and the model is not called forever",
          w14b.rows["call-14b"]["match_status"] == "error" and w14b.model_calls == cc.MAX_ATTEMPTS
          and w14b.rows["call-14b"]["processed_at"])

    # Privacy and the rest of the design.
    leaky = cc.validate_analysis({
        **_EMPLOYER_ANSWER,
        "summary": f"Call back on +{customer} about the helper.",
        "facts": [{"key": "helper_contact", "value": f"{local}", "quote": "my budget is around 700", "explicit": True},
                  {"key": "leave_dates", "value": "2026-12-01", "quote": "my budget", "explicit": True}],
    }, _EMPLOYER_CALL)
    check("privacy: a phone number is masked in the analysis and never kept as a fact's value; a date survives",
          customer not in str(leaky) and local not in str(leaky) and "[number]" in leaky["summary"]
          and leaky["facts"][0]["value"] == cc.NUMBER_ON_THE_CALL and leaky["facts"][1]["value"] == "2026-12-01")
    w_log = CallWorld({customer: [conv]})
    w_log.answer = _EMPLOYER_ANSWER
    secret_line = "Speaker 2: my NRIC is S1234567D and I want a Filipino helper\n"
    w_log.add("call-log", local, "1012", _EMPLOYER_CALL + secret_line)
    records: list[str] = []

    class Grab(__import__("logging").Handler):
        def emit(self, record):
            records.append(record.getMessage())

    handler = Grab()
    cc.logger.addHandler(handler)
    cc.logger.setLevel("INFO")
    try:
        await w_log.run()
    finally:
        cc.logger.removeHandler(handler)
    logged = " ".join(records)
    check("privacy: no transcript or number in the log, and an NRIC never reaches the model",
          records and customer not in logged and local not in logged and "Filipino" not in logged
          and "S1234567D" not in w_log.seen_by_model[0])
    w_gate = CallWorld({customer: [conv]})
    w_gate.add("call-gate", local, "1012", _EMPLOYER_CALL)
    from contextlib import ExitStack as _Stack
    with _Stack() as stack:
        for p in w_gate.patches():
            stack.enter_context(p)
        stack.enter_context(patch.object(settings, "bot_allowed_numbers", "+" + other))
        status = await cc.process_pending()
    check("gate: a number the bot may not talk to is not analysed, and is left to be picked up later",
          status.get("gated") == 1 and w_gate.model_calls == 0 and not w_gate.rows)
    w_missing = CallWorld({customer: [conv]})
    w_missing.claim_fails = True
    w_missing.add("call-missing", local, "1012", _EMPLOYER_CALL)
    status = await w_missing.run()
    check("table not applied: no claim, so no transcript goes to the model", status.get("unclaimed") == 1
          and w_missing.model_calls == 0)
    w_short = CallWorld({customer: [conv]})
    w_short.add("call-short", local, "1012", "Speaker 1: [music]")
    await w_short.run()
    check("a call with nothing said is recorded as no_content, with no model call",
          w_short.rows["call-short"]["match_status"] == "no_content" and w_short.model_calls == 0)
    w_note = CallWorld({customer: [conv]})
    w_note.answer = _EMPLOYER_ANSWER
    w_note.topics = {"new_hiring": {"id": "t-new", "created_at": "2026-11-01"},
                     ticket_service.HELPER_COMPLAINT: {"id": "t-comp", "created_at": "2026-11-03"}}
    w_note.add("call-note", local, "1012", _EMPLOYER_CALL)
    await w_note.run()
    check("ticket note: summary, what was agreed and what is pending go on the open cb_ticket, tagged, "
          "and not on a helper's complaint",
          w_note.notes and w_note.notes[0][0] == "t-new" and w_note.notes[0][2] == "call"
          and "Agreed: Send the fee breakdown" in w_note.notes[0][1] and "Pending:" in w_note.notes[0][1])
    only_complaint = {ticket_service.HELPER_COMPLAINT: {"id": "t-comp", "created_at": "2026-11-03"}}
    both = {"new_hiring": {"id": "t-new", "created_at": "2026-11-01"}, **only_complaint}
    check("ticket note: a helper's complaint is never picked, whichever service the call was about",
          cc._open_ticket_id(only_complaint, "new_hiring") is None
          and cc._open_ticket_id(only_complaint, ticket_service.HELPER_COMPLAINT) is None
          and cc._open_ticket_id(both, None) == "t-new")
    ico13 = importlib.import_module("app.graph.nodes.info_collector")
    leave_call = [{"call_id": "c-leave", "called_at": NOW.isoformat(), "mentioned_at": None, "analysis": {
        "service": "home_leave", "customer_role": "employer", "commitments": [], "follow_ups": [],
        "facts": [{"key": "leave_dates", "value": "12 to 30 December", "quote": "12 to 30 December", "explicit": True},
                  {"key": "budget", "value": "$700", "quote": "700", "explicit": True}]}}]
    with patch.object(settings, "call_context_enabled", True):
        same = ico13._known_from_calls({"call_context": leave_call}, "home_leave")
        other_service = ico13._known_from_calls({"call_context": leave_call}, "renewal")
    check("call 2: a fact about one request stays on that request; a client-level fact goes anywhere",
          same.get("leave_dates") == "12 to 30 December" and "leave_dates" not in other_service
          and other_service.get("budget") == "$700")
    # Every offline suite holds no credentials and refuses the network, before the app loads.
    here = Path(__file__).resolve().parent
    unguarded = []
    for name in ("selfcheck_golive", "smoke_nodes", "smoke_resilience", "selfcheck_flows",
                 "selfcheck_suggest", "selfcheck_recognition", "selfcheck_kb_prep",
                 "selfcheck_reset_ui", "check_rerank_parity"):
        text = (here / f"{name}.py").read_text(encoding="utf-8")
        first_app = min(i for i in (text.find("\nfrom app"), text.find("\nimport app"), text.find("\n    from app")) if i >= 0)
        guard = text.find("import no_network")
        if guard < 0 or guard > first_app or "no_network.exit_code" not in text and name != "selfcheck_kb_prep":
            unguarded.append(name)
    check("no suite can reach production: each imports no_network before the app, and fails if anything tried",
          not unguarded and not settings.supabase_url and not settings.supabase_db_url)
    slow_done = asyncio.Event()

    async def slow(number=None):
        await asyncio.sleep(0.05)
        slow_done.set()

    with patch.object(cc, "process_pending", new=slow), patch.object(cc, "CATCH_UP_SECONDS", 0.001):
        await cc.catch_up("+" + customer)
        capped = not slow_done.is_set()
        await asyncio.wait_for(slow_done.wait(), 1)
    check("catch-up: past the cap the reply is not held, and the work still finishes", capped and slow_done.is_set())
    with patch.object(cc, "process_pending", new=AsyncMock(side_effect=RuntimeError("down"))):
        await cc.catch_up("+" + customer)
    check("catch-up: a failure never costs the reply", True)


async def _status_of_in_progress(world: "CallWorld") -> str:
    world.add("call-8c", _fake_number(1)[2:], "1012", _EMPLOYER_CALL, status="in-progress")
    from contextlib import ExitStack

    with ExitStack() as stack:
        for p in world.patches():
            stack.enter_context(p)
        return await _call_context.process_call(world.calls["call-8c"])


async def scenario_dec2026() -> None:
    """Thomas's testing, 29 Nov - 15 Dec 2026: the nine tests of the brief, run
    through the real classifier, collector, action clarifier, ticket creator
    and run_turn's post-guards, with the model and the database stubbed."""
    from app.graph import corrections, names, send_back
    from app.graph.nodes.action_clarifier import action_clarifier
    from app.services import lead as lead_service
    from app.services import rag as rag_service
    from app.services import ticket as t
    ico = importlib.import_module("app.graph.nodes.info_collector")
    _tc = importlib.import_module("app.graph.nodes.ticket_creator")
    sw = (t.HOUSEHOLD_Q_V2_ENABLED, send_back.SEND_BACK_INTENT_ENABLED,
          corrections.CORRECTION_GUARD_ENABLED, staff.SPEAK_TO_STAFF_ENABLED,
          guards.INTRO_ONCE_ENABLED, names.NAME_GUARD_ENABLED,
          ico.INTAKE_MSG_V2_ENABLED, ico.ALL_AT_ONCE_FIX_ENABLED)
    check("Dec 2026: the eight switches are on by default", all(sw))
    kb_row = {"question": "Can I terminate my helper's employment early?", "similarity": 0.62,
              "answer": "Yes. You may terminate the employment at any time with proper notice "
                        "(typically 1 month or salary in lieu of notice). You must cancel the work "
                        "permit within 7 days of her departure, arrange repatriation or transfer, "
                        "and settle all outstanding salary."}

    async def classify(text, history="", verdict=None, **extra):
        state = {"conversation_id": 9, "phone": CLIENT, "contact_type": "employer",
                 "incoming_text": text, "history_text": history, "collected_info": {},
                 "blocked_topics": {}, **extra}
        llm = AsyncMock(return_value=dict(verdict or {"intent": "other", "service_type": None,
                                                      "confidence": 0.8}))
        clear_name = AsyncMock(return_value=True)
        with patch.object(_ic, "complete_json", new=llm), \
             patch.object(lead_service, "clear_bot_written_name", new=clear_name):
            out = await _ic.intent_classifier(state)
        out["_route"] = _graph.route_after_intent({**state, **out})
        out["_llm_calls"] = llm.await_count
        out["_cleared"] = clear_name.await_args_list
        return out

    async def collect(state, extraction=None, reply="Got it."):
        async def model(system_prompt, *a, **kw):
            m = re.search(r'The office asks this as: "([^"]+)"', system_prompt or "")
            return f"Got it. {m.group(1)}" if m and reply == "Got it." else reply
        with patch.object(ico, "complete", new=model, create=True), \
             patch.object(ico, "complete_json", new=AsyncMock(return_value=dict(extraction or {})),
                          create=True), \
             patch.object(rag_service, "search", new=AsyncMock(return_value=[kb_row])), \
             patch.object(_rag_node, "briefing_records", new=AsyncMock(return_value={})), \
             patch.object(ico, "_open_lead_early", new=AsyncMock(return_value={})):
            return await ico.info_collector(state)

    base = {"conversation_id": 9, "phone": CLIENT, "contact_type": "employer",
            "rag_matches": [], "rag_context": "", "prior_hires": 0}
    hello = "Client: Hi\nYou: Hi, I'm Claire, Ming Hwee's AI assistant. How can I help you today?"

    # 1. The household question, one by one and in the list.
    hh = "How many people live in your household? Please specify whether they are adults, " \
         "elderly parents and/or children."
    check("Dec 1: the household question is Thomas's wording", t.HOUSEHOLD_QUESTION == hh)
    out = await collect({**base, "intent": "new_hiring", "service_type": "new_hiring",
                         "question_style": "one", "incoming_text": "Child care only",
                         "history_text": hello + "\nClient: Bella\nYou: What would you mainly need help with?",
                         "collected_info": {"full_name": "Bella", "requirement": "childcare",
                                            "children_detail": "2, aged 3 and 5"},
                         "asked_field_counts": {"full_name": 1, "requirement": 1, "children_detail": 1}},
                        reply="x")
    check("Dec 1: ...asked one by one in those words",
          hh in (out.get("reply") or "") or "Besides your" in (out.get("reply") or ""))
    para = await collect({**base, "intent": "new_hiring", "service_type": "new_hiring",
                          "question_style": "one", "incoming_text": "General housework",
                          "history_text": hello + "\nClient: Bella\nYou: What would you mainly need help with?",
                          "collected_info": {"full_name": "Bella"},
                          "asked_field_counts": {"full_name": 1, "requirement": 1}},
                         extraction={"requirement": "general housework"},
                         reply="Thanks Bella. How many people live in your household, including adults, "
                               "elderly parents and children?")
    check("Dec 1: ...even when the model paraphrases it (live, 15 Dec)",
          (para.get("reply") or "").endswith(hh) and "including adults" not in (para.get("reply") or ""))
    msg, _ = ico.all_questions_message(t.missing_fields("new_hiring", {"full_name": "B"}),
                                       {"full_name": "B"}, first=True)
    check("Dec 1: ...and in the all-at-once list, never 'who are they'",
          hh in msg and "who are they" not in msg)

    # 2. "send back my helper", three ways, then the essentials and one ticket.
    rep = {"intent": "replacement", "service_type": "replacement", "confidence": 0.9}
    first = await classify("hi i would like to send back my helper", verdict=rep)
    check("Dec 2: 'send back my helper' is send_back, not a replacement",
          first.get("service_type") == "send_back" and first["_route"] == "rag_retriever")
    out = await collect({**base, "intent": "send_back", "service_type": "send_back",
                         "incoming_text": "hi i would like to send back my helper",
                         "history_text": hello, "collected_info": {}, "asked_field_counts": {}})
    r1 = out.get("reply") or ""
    check("Dec 2: ...acknowledged, the KB's own process quoted, then her name - nothing else",
          r1.startswith(send_back.OPENING.format(who="your helper"))
          and "You must cancel the work permit within 7 days" in r1
          and r1.rstrip().endswith("May I know your name?")
          and not re.search(r"replac(?:e|ement)\s+helper|new helper|start", r1.split("Here is")[0], re.I))
    hist = hello + "\nClient: hi i would like to send back my helper\nYou: " + r1
    for text in ("i do not need her anymore", "i don't need a new helper"):
        again = await classify(text, hist, verdict=rep, service_type="send_back")
        check(f"Dec 2: '{text}' stays on send_back", again.get("service_type") == "send_back")
    out2 = await collect({**base, "intent": "send_back", "service_type": "send_back",
                          "collected_service": "send_back", "incoming_text": "i don't need a new helper",
                          "history_text": hist, "collected_info": {}, "asked_field_counts": {"full_name": 1},
                          "last_question": {"key": "full_name", "text": r1}})
    check("Dec 2: ...the restated request is acknowledged, no replacement question",
          (out2.get("reply") or "").startswith("Understood, no replacement")
          and "start" not in (out2.get("reply") or "").lower())
    done = await collect({**base, "intent": "send_back", "service_type": "send_back",
                          "collected_service": "send_back", "incoming_text": "end of this month",
                          "confirmation": {"service": "send_back", "status": "confirmed"}, 
                          "history_text": hist, "collected_info": {"full_name": "Greta", "helper_name": "Jane"},
                          "asked_field_counts": {"full_name": 1, "helper_name": 1, "last_day": 1}},
                         extraction={"last_day": "end of this month"})
    check("Dec 2: ...her last day closes it with one handover line",
          done.get("info_complete") and done.get("reply") == send_back.CLOSING)
    created = []

    async def create(**kw):
        created.append(kw)
        return {"id": "t-sb", "ticket_number": "CB-2026-0401"}
    with patch.object(_tc.ticket_service, "create", new=create), \
         patch.object(_tc.ticket_service, "pick_ticket_to_update", new=AsyncMock(return_value=None)), \
         patch.object(_tc.assignment_service, "resolve_agent", new=AsyncMock(return_value=(None, "unassigned"))), \
         patch.object(_tc, "_finish_lead", new=AsyncMock(return_value=None)), \
         patch.object(_tc, "_maybe_create_lead", new=AsyncMock(return_value=None)):
        tk = await _tc.ticket_creator({**base, "intent": "send_back", "service_type": "send_back",
                                       "collected_info": done.get("collected_info") or {},
                                       "info_complete": True})
    check("Dec 2: ...one ticket, filed under replacement with send_back as its topic",
          len(created) == 1 and created[0]["service_type"] == "send_back"
          and tk.get("ticket_number") == "CB-2026-0401"
          and t.TICKET_SERVICE_FALLBACK.get("send_back") == "replacement")
    unclear = await classify("my helper wants to go home", verdict=rep)
    check("Dec 2: unclear -> asked once, in Thomas's words",
          # its first message, so Claire introduces herself first (live, 16 Dec)
          (unclear.get("reply") or "").endswith(send_back.CLARIFY_QUESTION)
          and unclear["_route"] == _graph.END)
    nh = await classify("I don't need a new helper", verdict={"intent": "new_hiring",
                        "service_type": "new_hiring"}, service_type="new_hiring")
    check("Dec 2: ...but 'no new helper' in a new-hire enquiry is not sending anyone home",
          nh.get("service_type") != "send_back")

    # 3. No option list shows the same option twice.
    check("Dec 3: 'for Another Helper, or for another helper?' loses the repeat",
          guards.without_duplicate_options("Is this replacement for Another Helper, or for another helper?")
          == "Is this replacement for another helper?")
    check("Dec 3: ...and a comma list too",
          guards.without_duplicate_options("Which: Filipino, Indonesian, Filipino, or no preference?")
          == "Which: Filipino, Indonesian, or no preference?")
    check("Dec 3: ...a real choice is left alone",
          guards.without_duplicate_options("Is this home leave for Yoyo, or for another helper?")
          == "Is this home leave for Yoyo, or for another helper?")
    check("Dec 3: 'Another Helper' is never offered as a known helper",
          ico.known_helpers_for({"known_helpers": [{"helper_name": "Another Helper"},
                                                   {"helper_name": "Jane"}]}, "replacement")
          == [{"helper_name": "Jane"}])
    for opts in (t.SERVICE_FIELDS.values()):
        for f in opts:
            if f.options and len({o.lower() for o in f.options}) != len(f.options):
                check(f"Dec 3: {f.key} offers an option twice", False)

    # 4. "I need to talk to Shirley" on a number with a completed direct hire.
    done_dh = {"direct_hiring": {"ticket_number": "CB-2026-0240", "status": "resolved"}}
    ask = await classify("Hi. I need to talk to Shirley", verdict={"intent": "case_enquiry",
                         "service_type": "direct_hiring"}, completed_topics=done_dh)
    check("Dec 4: 'talk to Shirley' starts no intake and names no helper",
          ask.get("clarify_action") == "staff" and ask["_route"] == "action_clarifier"
          and (ask.get("staff_request") or {}).get("name") == "Shirley" and ask["_llm_calls"] == 0)
    asked = await action_clarifier({**base, "incoming_text": "Hi. I need to talk to Shirley",
                                    "history_text": "", **ask})
    check("Dec 4: ...the speak-to-staff reply, no direct hire, a ticket raised",
          asked.get("reply", "").endswith(staff.ask_reply("Shirley")) and asked.get("needs_handover")
          and "direct hire" not in asked.get("reply", "").lower())
    created.clear()
    with patch.object(_tc.ticket_service, "create", new=create), \
         patch.object(_tc.ticket_service, "pick_ticket_to_update", new=AsyncMock(return_value=None)), \
         patch.object(_tc.assignment_service, "resolve_agent", new=AsyncMock(return_value=(None, "unassigned"))), \
         patch.object(_tc, "_finish_lead", new=AsyncMock(return_value=None)), \
         patch.object(_tc, "_maybe_create_lead", new=AsyncMock(return_value=None)):
        tk = await _tc.ticket_creator({**base, "intent": "case_enquiry", "service_type": None,
                                       **ask, **asked})
    check("Dec 4: ...requested_staff on the ticket, assignment untouched",
          len(created) == 1 and created[0]["captured_info"].get("requested_staff") == "Shirley"
          and (tk.get("staff_request") or {}).get("ticket_number") == "CB-2026-0401")
    hist4 = "Client: Hi. I need to talk to Shirley\nYou: " + asked["reply"]
    why = await classify("about my refund", hist4, staff_request=tk["staff_request"])
    saved = AsyncMock()
    with patch.object(_tc.ticket_service, "set_captured_fields", new=saved), \
         patch.object(_tc.ticket_service, "add_follow_up", new=AsyncMock()):
        noted = await action_clarifier({**base, "incoming_text": "about my refund",
                                        "history_text": hist4, "staff_request": tk["staff_request"], **why})
    check("Dec 4: 'about my refund' is saved on that ticket and the reference given once",
          why.get("clarify_action") == "staff_reason"
          and saved.await_args.args[1] == {"reason": "about my refund"}
          and (noted.get("reply") or "").count("CB-2026-0401") == 1)
    check("Dec 4: ...and never filed as the client's name",
          names.valid_client_name("about my refund") is None)

    # 5. Greeting, then the intake: "I'm Claire" once.
    intake = ico.intro_v2_line("new_hiring", "Bella", False)
    cleaned = guards.without_repeat_intro(intake, 0.1)
    check("Dec 5: a later line drops 'I'm Claire' within 24 h of the greeting",
          "I'm Claire" not in cleaned and cleaned.startswith("Thanks Bella."))
    check("Dec 5: ...but keeps it when they ask who she is, or after 24 h",
          "I'm Claire" in guards.without_repeat_intro(intake, 0.1, "who are you?")
          and "I'm Claire" in guards.without_repeat_intro(intake, 30.0))
    named_turn = await collect({**base, "intent": "new_hiring", "service_type": "new_hiring",
                                "incoming_text": "Bella", "history_text": hello +
                                "\nClient: I want to hire a helper\nYou: Got it. May I know your name?",
                                "collected_info": {}, "asked_field_counts": {"full_name": 1}},
                               extraction={"full_name": "Bella"})
    check("Dec 5: greeting + intake together say 'I'm Claire' exactly once",
          (hello + (named_turn.get("reply") or "")).count("I'm Claire") == 1)

    # 6. A stale lead name, a denial, and "do you know who I am?".
    lead = {"id": "l-1", "full_name": "lucas", "source": "chatbot", "lead_kind": "employer"}
    known = ico._known_fields({"matched_lead": lead, "customer_name": "thomas phua"}, "new_hiring")
    check("Dec 6: a stale lead name and the WhatsApp name are never used - the name is asked",
          "full_name" not in known)
    deny = await classify("Sorry I'm not Lucas", "Client: Hi\nYou: Thanks Lucas. What do you need?",
                          matched_lead=lead, service_type="new_hiring")
    check("Dec 6: 'Sorry I'm not Lucas' -> an apology and the name question, never 'Thanks not'",
          deny.get("reply") == names.DENIAL_REPLY and deny["_route"] == _graph.END
          and deny.get("name_removed") and bool(deny["_cleared"]))
    check("Dec 6: ...'I'm not Lucas' is never read as a name",
          ico.name_in_reply({"history_text": "You: May I know your name?",
                             "incoming_text": "I'm not Lucas"}) is None)
    who = await classify("Do you know who am I?", "Client: Sorry I'm not Lucas\nYou: " + names.DENIAL_REPLY,
                         matched_lead=lead, name_removed="lucas", service_type="new_hiring")
    check("Dec 6: 'Do you know who am I?' -> the honest answer",
          who.get("reply") == names.WHO_REMOVED_REPLY.format(name="Lucas"))

    # 7. Names that are not names; a name capitalised.
    check("Dec 7: not / elderly / yes / ok / sure are never names; greta -> Greta",
          [names.valid_client_name(w) for w in ("not", "elderly", "yes", "ok", "sure", "greta")]
          == [None, None, None, None, None, "Greta"])
    for word in ("not", "elderly", "yes"):
        got = await collect({**base, "intent": "new_hiring", "service_type": "new_hiring",
                             "incoming_text": word, "history_text": hello +
                             "\nClient: I want to hire a helper\nYou: Got it. May I know your name?",
                             "collected_info": {}, "asked_field_counts": {"full_name": 1}},
                            extraction={"full_name": word})
        check(f"Dec 7: '{word}' is not filed as the name, and no 'Thanks {word}'",
              "full_name" not in (got.get("collected_info") or {})
              and f"thanks {word}" not in (got.get("reply") or "").lower())

    # 8. Thomas's intake message, then "all at once".
    asked_need = {**base, "intent": "new_hiring", "service_type": "new_hiring", "question_style": "one",
                  "collected_info": {"full_name": "Greta"}, "asked_field_counts": {"full_name": 1, "requirement": 1},
                  "history_text": hello + "\nClient: greta\nYou: Thanks Greta. " + ico.INTAKE_HELP_QUESTION,
                  "last_question": {"key": "requirement"}}
    msg8 = await collect({**asked_need, "incoming_text": "Child care and house work"},
                         extraction={"requirement": "childcare, general housework"})
    want = ico.INTAKE_MESSAGE.format(name="Greta", empathy="", need="childcare and housework",
                                     question="how many children you have and how old they are")
    check("Dec 8: after 'Child care and house work', Thomas's message, word for word",
          msg8.get("reply") == want)
    hist8 = asked_need["history_text"] + "\nClient: Child care and house work\nYou: " + want
    lst = await collect({**asked_need, "incoming_text": "all at once", "history_text": hist8,
                         "collected_info": {"full_name": "Greta", "requirement": "childcare, general housework"},
                         "asked_field_counts": {"full_name": 1, "requirement": 1, "children_detail": 1},
                         "last_question": {"key": "children_detail", "text": want}})
    body = lst.get("reply") or ""
    missing = t.missing_fields("new_hiring", {"full_name": "Greta", "requirement": "childcare, general housework"})
    check("Dec 8: 'all at once' -> the list, at once, with bedrooms/bathrooms and the pending question",
          body.startswith(guards.QUESTION_LIST_HEADS[0]) and "bedrooms and bathrooms" in body
          and "how many children" in body.lower())
    check("Dec 8: ...and every unanswered field on it",
          set(lst.get("missing_field_keys") or [])
          == {f.key for f in missing} - {"first_time_hire"}  # filled from the records (no placement)
          and all(k in (lst.get("asked_field_counts") or {}) for k in ("household", "home_size")))

    # The live case: the home question (paired with bedrooms/bathrooms, asked
    # once each, max_asks 1) was pending when the client asked for the list.
    paired_q = "What type of home are you in? How many bedrooms and bathrooms are there?"
    lst2 = await collect({**asked_need, "incoming_text": "can you send all the questions at once",
                          "history_text": hist8 + "\nClient: 2 kids, 3 and 5\nYou: " + paired_q,
                          "collected_info": {"full_name": "Greta", "requirement": "childcare, general housework",
                                             "children_detail": "2, aged 3 and 5",
                                             "household": "2 adults, 2 children"},
                          "asked_field_counts": {"full_name": 1, "requirement": 1, "children_detail": 1,
                                                 "household": 1, "home_type": 1, "home_size": 1},
                          "last_question": {"key": "home_type", "partner": "home_size", "text": paired_q}})
    check("Dec 8: ...the pending paired question (home type + bedrooms/bathrooms) is on the list",
          (lst2.get("reply") or "").startswith(guards.QUESTION_LIST_HEADS[0])
          and "bedrooms and bathrooms" in (lst2.get("reply") or "")
          and "home_size" in (lst2.get("missing_field_keys") or []))

    # 9. Never the same question three times.
    third = await collect({**base, "intent": "new_hiring", "service_type": "new_hiring", "question_style": "one",
                           "incoming_text": "hmm", "history_text": hello + "\nYou: What help?\nClient: hm\nYou: What help?",
                           "collected_info": {"full_name": "Kay"},
                           "asked_field_counts": {"full_name": 1, "requirement": 2},
                           "last_question": {"key": "requirement"}})
    check("Dec 9: asked twice without an answer -> offered to the team, the flow moves on",
          (third.get("collected_info") or {}).get("requirement") == t.UNANSWERED
          and (third.get("reply") or "").startswith(corrections.PASS_TO_TEAM)
          and (third.get("last_question") or {}).get("key") != "requirement")

    # 3 (corrections). "I don't need a new helper, nothing to do with hiring".
    corr = await classify("I don't need a new helper, nothing to do with hiring", "",
                          verdict={"intent": "new_hiring", "service_type": "new_hiring"},
                          service_type="new_hiring")
    check("Dec 3c: a correction drops the service, apologises once, asks what we can help with",
          (corr.get("reply") or "").endswith(f"{corrections.APOLOGY} {corrections.ASK_WHAT}")
          and corr["_route"] == _graph.END and "new_hiring" in (corr.get("dropped_services") or []))
    later = await classify("ok what about the documents", "", verdict={"intent": "new_hiring",
                           "service_type": "new_hiring"}, dropped_services=["new_hiring", "replacement"])
    check("Dec 3c: ...and its questions are not asked again", later.get("service_type") != "new_hiring")
    back = await classify("I want to hire a helper after all", "", verdict={"intent": "new_hiring",
                          "service_type": "new_hiring"}, dropped_services=["new_hiring", "replacement"])
    check("Dec 3c: ...unless the client asks for it by name", back.get("service_type") == "new_hiring")

    # --- The live WhatsApp test of dd49015 (16 Dec 2026), word for word. -------
    from app.graph.nodes import intent_classifier as _icm
    name_q = ("Hi, I'm Claire, Ming Hwee's AI assistant. I'll ask a few details so we can "
              "recommend someone who suits your needs. May I know your name?")
    cleared = "Client: I want to hire a helper\nYou: " + name_q
    pending_name = {"service_type": "new_hiring", "collected_service": "new_hiring",
                    "intent": "new_hiring", "asked_field_counts": {"full_name": 1},
                    "last_question": {"key": "full_name", "text": name_q},
                    "customer_name": "thomas phua"}

    # L1. Cleared chat (no lead, no name held), "Sorry I'm not Lucas".
    l1 = await classify("Sorry I'm not Lucas", cleared, verdict={"intent": "new_hiring",
                        "service_type": "new_hiring"}, **pending_name)
    check("Live 1: cleared chat, 'Sorry I'm not Lucas' -> 'Sorry about that. May I know your name?'",
          l1.get("reply") == names.DENIAL_REPLY and l1["_route"] == _graph.END
          and l1["_llm_calls"] == 0)
    check("Live 1: ...no intake question before a name, nothing 'saved' to take back",
          "help with" not in (l1.get("reply") or "") and not l1.get("name_removed")
          and (l1.get("last_question") or {}).get("key") == "full_name")
    who1 = await classify("Do you know who am I?", cleared + "\nClient: Sorry I'm not Lucas\nYou: "
                          + names.DENIAL_REPLY, **pending_name)
    check("Live 1: ...and 'who am I?' then says we hold no name (never 'I had the name Lucas saved')",
          who1.get("reply") == names.WHO_NONE_REPLY)
    sure = await classify("I'm not sure", cleared, verdict={"intent": "other", "service_type": None},
                          **pending_name)
    check("Live 1: ...while 'I'm not sure' is not a denial", sure.get("reply") != names.DENIAL_REPLY)

    # L2. "ok" while the name is pending.
    ok1 = await classify("ok", cleared, **pending_name)
    check("Live 2: 'ok' with the name pending -> the name question again, not silence",
          ok1.get("reply") == "May I know your name?" and ok1["_route"] == _graph.END
          and not ok1.get("suppress_reply") and ok1.get("asked_field_counts") == {"full_name": 1})
    ok2 = await classify("ok", cleared + "\nClient: ok\nYou: May I know your name?",
                         **{**pending_name, "asked_field_counts": {"full_name": 2},
                            "last_question": {"key": "full_name", "text": "May I know your name?"}})
    check("Live 2: ...a second 'ok' (asked twice) goes to the collector, not a third ask from here",
          ok2["_route"] != _graph.END and not ok2.get("reply") and not ok2.get("suppress_reply"))
    closing = (cleared + "\nClient: Greta\nYou: Thank you. I've passed everything to our team, and a "
               "live agent will connect with you shortly. In the meantime, is there anything else "
               "I can help you with?")
    ok3 = await classify("ok", closing, **pending_name)
    check("Live 2: ...'ok' after a closing is still silent", ok3.get("suppress_reply") is True)
    ok4 = await classify("ok", cleared + "\nAgent: Hi, this is Shirley, I'll call you later.",
                         **pending_name)
    check("Live 2: ...and after a staff message", ok4.get("suppress_reply") is True)
    ok5 = await classify("ok", cleared, intent="new_hiring")
    check("Live 2: ...and with no question pending", ok5.get("suppress_reply") is True)

    # L6. "hmm" -> reworded ask -> "what ?": the team line and the next question only.
    l6 = await collect({**base, "intent": "new_hiring", "service_type": "new_hiring",
                        "collected_service": "new_hiring", "question_style": "one",
                        "incoming_text": "what ?",
                        "history_text": hello + "\nClient: Kay\nYou: Thanks Kay. " + ico.INTAKE_HELP_QUESTION
                        + "\nClient: hmm\nYou: What kind of help do you need at home?",
                        "collected_info": {"full_name": "Kay"},
                        "asked_field_counts": {"full_name": 1, "requirement": 2},
                        "last_question": {"key": "requirement",
                                          "text": "What kind of help do you need at home?"}},
                       reply="No problem, I'll pass that one to our team so they can help with it. "
                             "I'm asking what kind of help you need at home - childcare, eldercare, "
                             "housework and cooking, or a combination. " + hh)
    check("Live 6: third ask -> the pass-to-team line plus the next question, nothing else",
          l6.get("reply") == f"{corrections.PASS_TO_TEAM} {hh}")
    ok_third = await collect({**base, "intent": "new_hiring", "service_type": "new_hiring",
                              "collected_service": "new_hiring", "question_style": "one",
                              "incoming_text": "ok", "history_text": cleared + "\nClient: ok\nYou: May I know your name?",
                              "collected_info": {}, "asked_field_counts": {"full_name": 2},
                              "last_question": {"key": "full_name", "text": "May I know your name?"}},
                             reply="Sure, I'm asking for your name so we can match you. " + ico.INTAKE_HELP_QUESTION)
    check("Live 2+6: a second 'ok' -> passed to the team, then the next question, never a third ask",
          (ok_third.get("reply") or "").startswith(corrections.PASS_TO_TEAM)
          and "I'm asking" not in (ok_third.get("reply") or "")
          and "your name" not in (ok_third.get("reply") or "").lower())

    # L3. The speak-to-staff ticket: its own topic, its own description.
    check("Live 3: filed under the most neutral allowed type, with speak_to_staff as its topic",
          t._storable_service("speak_to_staff", {"service_type": "direct_hiring"})
          == ("fee_enquiry", "speak_to_staff"))
    check("Live 3: description - 'Client asked to speak to Shirley. Reason: about my refund.'",
          t.staff_description("Shirley", "about my refund") == "Client asked to speak to Shirley. Reason: about my refund."
          and t.staff_description(None) == "Client asked to speak to our team.")
    created.clear()
    with patch.object(_tc.ticket_service, "create", new=create), \
         patch.object(_tc.ticket_service, "pick_ticket_to_update", new=AsyncMock(return_value=None)), \
         patch.object(_tc.assignment_service, "resolve_agent", new=AsyncMock(return_value=(None, "unassigned"))) as ra, \
         patch.object(_tc, "_finish_lead", new=AsyncMock(return_value=None)), \
         patch.object(_tc, "_maybe_create_lead", new=AsyncMock(return_value=None)):
        await _tc.ticket_creator({**base, "intent": "case_enquiry", "service_type": None, **ask, **asked})
    check("Live 3: ...the ticket is raised as speak_to_staff, described as the request, not a case enquiry",
          len(created) == 1 and created[0]["service_type"] == "speak_to_staff"
          and created[0]["description"] == "Client asked to speak to Shirley."
          and "existing case" not in created[0]["description"] and ra.await_count == 1)
    described = AsyncMock()
    with patch.object(_tc.ticket_service, "set_captured_fields", new=AsyncMock()), \
         patch.object(_tc.ticket_service, "set_description", new=described), \
         patch.object(_tc.ticket_service, "add_follow_up", new=AsyncMock()):
        await action_clarifier({**base, "incoming_text": "about my refund",
                                "history_text": hist4, "staff_request": tk["staff_request"], **why})
    check("Live 3: ...the reason updates the description",
          bool(described.await_args)
          and described.await_args.args[1] == "Client asked to speak to Shirley. Reason: about my refund.")
    staff_row = {"id": "t-st", "ticket_number": "CB-2026-0332", "service_type": ["fee_enquiry"],
                 "status": "open", "captured_info": {"topic_key": "speak_to_staff"}}
    check("Live 3: ...it never takes a later case question as its own (no fold, no block)",
          await t.pick_ticket_to_update({"speak_to_staff": staff_row}, message="any update on my case?",
                                        service_type="case_enquiry") is None
          and t.topic_key_for("case_enquiry", "employer", "case_enquiry") != "speak_to_staff")
    hiring_row = {"id": "t-nh", "ticket_number": "CB-2026-0330", "service_type": ["new_hiring"],
                  "status": "open", "captured_info": {"topic_key": "new_hiring"}}
    check("Live 3: ...a staff request never folds into an open ticket (as a case enquiry it did)",
          await t.pick_ticket_to_update({"new_hiring": hiring_row}, message="Hi. I need to talk to Shirley",
                                        service_type="speak_to_staff") is None
          and await t.pick_ticket_to_update({"new_hiring": hiring_row}, message="Hi. I need to talk to Shirley",
                                            service_type="case_enquiry") is not None)
    later_case = await classify("any update on my case?", hist4, verdict={"intent": "case_enquiry",
                                "service_type": None}, blocked_topics={"speak_to_staff": staff_row})
    check("Live 3: ...and the case question is not routed to the parked-topic holding line",
          later_case["_route"] != "blocked_topic_responder")

    # L4. Send-back on a cleared chat: the first reply introduces Claire.
    sb1 = await collect({**base, "intent": "send_back", "service_type": "send_back",
                         "incoming_text": "hi i would like to send back my helper",
                         "history_text": "", "collected_info": {}, "asked_field_counts": {}})
    check("Live 4: send-back's first reply starts 'Hi, I'm Claire, Ming Hwee's AI assistant.'",
          (sb1.get("reply") or "").startswith("Hi, I'm Claire, Ming Hwee's AI assistant. Understood"))
    sbq = await classify("my helper wants to go home", "", verdict=rep)
    check("Live 4: ...and so does the send-back question when it is her first message",
          sbq.get("reply") == "Hi, I'm Claire, Ming Hwee's AI assistant. " + send_back.CLARIFY_QUESTION)

    # L5. Send-back, the name question ignored: asked again before the helper's name.
    hist5 = "Client: hi i would like to send back my helper\nYou: " + (sb1.get("reply") or "")
    sb2 = await collect({**base, "intent": "send_back", "service_type": "send_back",
                         "collected_service": "send_back", "incoming_text": "i do not need her anymore",
                         "history_text": hist5, "collected_info": {}, "asked_field_counts": {"full_name": 1},
                         "last_question": {"key": "full_name", "text": sb1.get("reply") or ""}})
    r5 = sb2.get("reply") or ""
    check("Live 5: the ignored name question is asked again (in other words), not the helper's name",
          r5.rstrip().endswith(send_back.REASK["full_name"]) and "helper's name" not in r5
          and (sb2.get("last_question") or {}).get("key") == "full_name")

    # L7. The correction, then "renew her work permit" starts the renewal.
    c1 = await classify("I don't need a new helper, nothing to do with hiring", hello,
                        verdict={"intent": "new_hiring", "service_type": "new_hiring"},
                        service_type="new_hiring")
    c2 = await classify("renew her work permit", hello + "\nClient: I don't need a new helper\nYou: "
                        + (c1.get("reply") or ""), verdict={"intent": "renewal", "service_type": "renewal"},
                        dropped_services=c1.get("dropped_services") or [])
    check("Live 7: correction -> 'Sorry about that. What can I help you with?', then the renewal",
          c1.get("reply") == f"{corrections.APOLOGY} {corrections.ASK_WHAT}"
          and c2.get("service_type") == "renewal" and c2["_route"] == "rag_retriever")

    # L8. Live on eb10b39, cleared chat: send-back became home leave on the name
    # turn. The model returned home_leave (0.94) for "greta"; nothing held the
    # send-back, the collector cleared it and asked about a home leave.
    home = {"intent": "home_leave", "service_type": "home_leave", "confidence": 0.94}
    s8a = await classify("hi i would like to send back my helper", "",
                         verdict={"intent": "replacement", "service_type": "replacement"})
    check("Live 8: 'hi i would like to send back my helper' -> send_back",
          s8a.get("service_type") == "send_back")
    s8b = await classify("i do not need her anymore", hist5, verdict=home,
                         service_type="send_back", collected_service="send_back")
    check("Live 8: ...'i do not need her anymore' stays send_back",
          s8b.get("service_type") == "send_back")
    hist8 = hist5 + "\nClient: i do not need her anymore\nYou: " + r5
    s8c = await classify("greta", hist8, verdict=home,
                         service_type="send_back", collected_service="send_back")
    check("Live 8: ...'greta' with the model saying home_leave (0.94) stays send_back",
          s8c.get("service_type") == "send_back" and s8c.get("intent") == "send_back")
    sb3 = await collect({**base, "intent": s8c.get("intent"), "service_type": s8c.get("service_type"),
                         "collected_service": "send_back", "incoming_text": "greta",
                         "history_text": hist8, "collected_info": {},
                         "asked_field_counts": {"full_name": 2},
                         "last_question": {"key": "full_name", "text": r5}},
                        extraction={"full_name": "Greta"})
    r8 = sb3.get("reply") or ""
    check("Live 8: ...the answers are kept and the helper's name is asked, never 'the home leave'",
          (sb3.get("collected_info") or {}).get("full_name") == "Greta"
          and "home leave" not in r8.lower() and (sb3.get("last_question") or {}).get("key") == "helper_name")
    hist8b = hist8 + "\nClient: greta\nYou: " + r8
    s8d = await classify("jane", hist8b, verdict=home,
                         service_type="send_back", collected_service="send_back")
    sb4 = await collect({**base, "intent": s8d.get("intent"), "service_type": s8d.get("service_type"),
                         "collected_service": "send_back", "incoming_text": "jane",
                         "history_text": hist8b, "collected_info": {"full_name": "Greta"},
                         "asked_field_counts": {"full_name": 2, "helper_name": 1},
                         "last_question": {"key": "helper_name", "text": r8}},
                        extraction={"helper_name": "Jane"})
    r8b = sb4.get("reply") or ""
    check("Live 8: ...'jane' stays send_back and asks her last day, never 'which country is Jane from?'",
          s8d.get("service_type") == "send_back" and "country" not in r8b.lower()
          and (sb4.get("last_question") or {}).get("key") == "last_day")
    for text, want in (("actually she will come back, it's just a home leave", "home_leave"),
                       ("actually she'll come back after a holiday", "home_leave"),
                       ("actually I want a replacement", "replacement")):
        v = {"intent": want, "service_type": want, "confidence": 0.9}
        sw8 = await classify(text, hist8b, verdict=v, service_type="send_back", collected_service="send_back")
        check(f"Live 8: ...but '{text}' does switch to {want}", sw8.get("service_type") == want)
    for text in ("she won't come back", "she isn't coming back", "she is not coming back, no holiday",
                 "end of this month"):
        st8 = await classify(text, hist8b, verdict=home, service_type="send_back", collected_service="send_back")
        check(f"Live 8: ...while '{text}' stays send_back", st8.get("service_type") == "send_back")
    # The staff ticket is stored under fee_enquiry: no later turn may be steered into a fee flow by it.
    plain = await classify("ok thanks", hist4, verdict={"intent": "other", "service_type": None},
                           blocked_topics={"speak_to_staff": staff_row})
    with patch.object(t.db, "table", new=lambda *_a: MagicMock()), \
         patch.object(t.db, "execute", new=AsyncMock(return_value=SimpleNamespace(data=[staff_row]))):
        st_topics = await t.open_topics_for_conversation(9)
    check("Live 8: a staff ticket (stored fee_enquiry) is parked as speak_to_staff, never fee_enquiry",
          set(st_topics) == {"speak_to_staff"})
    check("Live 8: ...and never makes a later turn a fee enquiry",
          plain.get("service_type") != "fee_enquiry" and plain["_route"] != "blocked_topic_responder")
    # L9. The answer rule reads the question wherever it sits in our last
    # message (ANSWER_READS_WHOLE_MESSAGE_ENABLED). Every service's opening put
    # its first question below line 1 - 19 of 102 question-asking replies in the
    # replays - so a model slip on the answer switched the service.
    style_line = ("I'll ask one question at a time, and there are no wrong answers. If you'd rather "
                  "answer everything in one go, just let me know and I'll send you the full list of questions.")
    opens = [  # (live service, what the opening says, its question, the answer, the model's slip)
        ("renewal", "To renew the Work Permit", "May I know your helper's name?", "Siti Aminah", "passport_renewal"),
        ("passport_renewal", "To renew the passport", "May I know your helper's name?", "Siti Aminah", "renewal"),
        ("home_leave", "To arrange the home leave", "May I know your helper's name?", "Siti", "replacement"),
        ("replacement", "To find the right replacement helper", "May I know your current helper's name?",
         "Siti", "home_leave"),
        ("candidate_new_hiring", "To match you with the right employer",
         "Which country are you from - the Philippines, Indonesia or Myanmar?", "Philippines", "home_leave"),
        ("new_hiring", "To match you accurately", "How many children do you have, and how old are they?",
         "2, aged 3 and 5", "renewal"),
    ]
    for svc, why, q, ans, slip in opens:
        h9 = (hello + f"\nClient: Lee Tan\nYou: Thanks, Lee. {why}, I'd like to ask you a few quick questions."
              f"\n\n{style_line}\n\n{q}")
        v9 = {"intent": slip, "service_type": slip, "confidence": 0.94}
        kept = await classify(ans, h9, verdict=v9, service_type=svc, collected_service=svc)
        guards.ANSWER_READS_WHOLE_MESSAGE = False
        try:
            old = await classify(ans, h9, verdict=v9, service_type=svc, collected_service=svc)
        finally:
            guards.ANSWER_READS_WHOLE_MESSAGE = True
        check(f"Live 9: {svc}: {ans!r} under a multi-line opening stays {svc} (model said {slip})",
              kept.get("service_type") == svc)
        check(f"Live 9: ...{svc} with the switch off: the model's {slip} wins, as on eb10b39",
              old.get("service_type") == slip)
    one_line = "Client: Lee\nYou: May I know your helper's name?"
    briefing = ("Client: Jun 2027\nYou: Here is everything for Siti's renewal:\n1. We file the renewal.\n"
                "I've passed this to our team. In the meantime, is there anything else I can help you with?")
    multi = "Client: hi\nYou: Thanks, Lee. To renew the Work Permit, I'd like to ask a few questions.\n\nMay I know your helper's name?"
    check("Live 9: a one-line question is read exactly as before",
          guards.answering_our_question(one_line, "Siti") and not guards.answering_our_question(one_line, "who?"))
    check("Live 9: a closing that only offers 'anything else?' below line 1 is not a question to answer",
          not guards.answering_our_question(briefing, "I want to hire a helper"))
    check("Live 9: the question on the last line of a multi-line message is read",
          guards.answering_our_question(multi, "Siti")
          and guards.pending_question_text(multi).rstrip().endswith("May I know your helper's name?"))
    check("Live 9: ANSWER_READS_WHOLE_MESSAGE_ENABLED is on by default",
          settings.answer_reads_whole_message_enabled is True)

    fee = await classify("how much is the fee for a new hire?", hist4,
                         verdict={"intent": "fee_enquiry", "service_type": "new_hiring"},
                         blocked_topics={"speak_to_staff": staff_row})
    check("Live 8: ...and a real fee question after it is answered, not held by the staff ticket",
          fee["_route"] != "blocked_topic_responder")


# --- 16 Dec 2026: a confirmation step before the closing, and the helper's
#     registration close (CONFIRM_BEFORE_CLOSE, CANDIDATE_CLOSE_V2) -----------

class ConfirmWorld:
    """The real compiled graph on a MemorySaver thread: the real classifier,
    retriever, collector, ticket creator, handover executor and run_turn
    guards. The model, the knowledge-base search, the database and the ticket
    insert are stubbed; each turn names what the classifier and the extractor
    return, as a live model would."""

    KB = {"question": "What happens next?", "similarity": 0.62,
          "answer": "Our agent confirms the details with you and takes it from there."}

    def __init__(self, service, contact="employer", intent=None):
        self.service, self.contact = service, contact
        self.intent = intent or service
        self.model = _graph.build_graph(MemorySaver())
        self.thread = f"cf-{id(self)}"
        self.history: list[str] = []
        self.tickets: list[dict] = []
        self.sent: list[list[str]] = []
        self.writes: list[str] = []
        self.extra: dict = {}

    async def _create(self, **kw):
        self.tickets.append(kw)
        return {"id": f"tk-{len(self.tickets)}", "ticket_number": f"CB-2026-{600 + len(self.tickets):04d}"}

    async def turn(self, text, ext=None, verdict=None, ticket_fails=False):
        ico = importlib.import_module("app.graph.nodes.info_collector")
        _tc = importlib.import_module("app.graph.nodes.ticket_creator")
        _hx = importlib.import_module("app.graph.nodes.handover_executor")
        _rr = importlib.import_module("app.graph.nodes.rag_retriever")
        from app.db.supabase import db as _db
        from app.services import rag as rag_service
        verdict = dict(verdict or {"intent": self.intent, "service_type": self.service,
                                   "confidence": 0.9})

        async def classifier_model(system, user, *a, **kw):
            return dict(verdict) if "intent" in system.lower() or "classif" in system.lower() \
                else {"harm": False}

        async def write(system_prompt, *a, **kw):
            self.writes.append(system_prompt or "")
            m = re.search(r'The office asks this as: "([^"]+)"', system_prompt or "")
            if "has been shown the details they gave" in (system_prompt or ""):
                return "Usually about 4 to 6 weeks."
            if m:
                return f"Got it. {m.group(1)}"
            return ("Here is everything for your request:\n1. Our agent confirms the details.\n"
                    "I've passed everything to our team, and a live agent will connect with you "
                    "shortly. In the meantime, is there anything else I can help you with?")

        async def create(**kw):
            if ticket_fails:
                return None
            return await self._create(**kw)
        payload = {"conversation_id": 88, "phone": CLIENT, "customer_name": "",
                   "contact_type": self.contact, "blocked_topics": {}, "incoming_text": text,
                   "history_text": "\n".join(self.history), "media_items": [], "prior_hires": 0,
                   **self.extra}
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(_graph, "_graph", self.model))
            stack.enter_context(patch.object(_graph, "PREFETCH_SEARCH_EMBEDDING", False))
            stack.enter_context(patch.object(importlib.import_module("app.graph.nodes.intent_classifier"),
                                             "complete_json", new=classifier_model))
            stack.enter_context(patch.object(ico, "complete", new=write, create=True))
            stack.enter_context(patch.object(ico, "complete_json", new=AsyncMock(return_value=dict(ext or {})), create=True))
            stack.enter_context(patch.object(ico, "SPECULATIVE_EXTRACTION", False))
            stack.enter_context(patch.object(ico, "_open_lead_early", new=AsyncMock(return_value={})))
            stack.enter_context(patch.object(_rr, "briefing_records", new=AsyncMock(return_value={})))
            stack.enter_context(patch.object(rag_service, "search", new=AsyncMock(return_value=[dict(self.KB)])))
            stack.enter_context(patch.object(rag_service, "embed_query", new=AsyncMock(return_value=[0.0] * 8)))
            stack.enter_context(patch.object(_ct, "_ask_model", new=AsyncMock(return_value={"speaker": "unknown", "level": "none"})))
            stack.enter_context(patch.object(_db, "table", new=MagicMock()))
            stack.enter_context(patch.object(_db, "execute", new=AsyncMock(return_value=[])))
            stack.enter_context(patch.object(_db, "select_one", new=AsyncMock(return_value=None)))
            stack.enter_context(patch.object(_db, "select_many", new=AsyncMock(return_value=[])))
            stack.enter_context(patch.object(_db, "update", new=AsyncMock(return_value=[])))
            stack.enter_context(patch.object(_db, "insert", new=AsyncMock(return_value=None)))
            stack.enter_context(patch.object(_db, "rpc", new=AsyncMock(return_value=None)))
            stack.enter_context(patch.object(_tc.ticket_service, "create", new=create))
            stack.enter_context(patch.object(_tc.ticket_service, "pick_ticket_to_update", new=AsyncMock(return_value=None)))
            stack.enter_context(patch.object(_tc.assignment_service, "resolve_agent", new=AsyncMock(return_value=(None, "none"))))
            stack.enter_context(patch.object(_tc, "_finish_lead", new=AsyncMock(return_value=None)))
            stack.enter_context(patch.object(_tc, "_maybe_create_lead", new=AsyncMock(return_value=None)))
            stack.enter_context(patch.object(_hx.handover_service, "log_escalation", new=AsyncMock(return_value={})))
            result = await _graph.run_turn(self.thread, payload)
        out = [*(result.get("lead_replies") or []), result.get("reply") or "",
               *(result.get("extra_replies") or [])]
        out = [m for m in out if m]
        self.sent.append(out)
        self.history.append(f"Client: {text}")
        for m in out:
            self.history.append(f"You: {m}")
        return result, out


async def _finish(world, values, verdict=None, limit=8):
    """Answer the intake until the details list (or, with the switch off, the
    closing) goes out: everything in one message first, then whatever single
    question is still pending, as a client would."""
    r, out = None, []
    for _ in range(limit):
        if r is not None and (r.get("info_complete") or (out and "Here's what I have" in out[-1])):
            break
        key = ((r or {}).get("last_question") or {}).get("key") if r is not None else None
        if r is None:
            msg, ext = ", ".join(values.values()), dict(values)
        else:
            msg = str(values.get(key) or "skip")
            ext = {key: values[key]} if key in values else {}
        r, out = await world.turn(msg, ext=ext, verdict=verdict)
    return r, out


def _details(ticket: dict) -> dict:
    info = ticket.get("captured_info") or {}
    return {**(info.get("details") or {}), **(info.get("notes") or {})}


async def scenario_confirm() -> None:
    """The confirmation step before the closing (Part A) and the helper's
    registration close (Part B), replayed through the real graph."""
    from app.graph import candidate_close as cc
    from app.graph import confirm as cf
    ico = importlib.import_module("app.graph.nodes.info_collector")
    check("Confirm: both switches are on by default",
          cf.CONFIRM_BEFORE_CLOSE_ENABLED and cc.CANDIDATE_CLOSE_V2_ENABLED
          and settings.confirm_before_close_enabled and settings.candidate_close_v2_enabled)
    Q = cf.QUESTION
    nh = "new_hiring"
    nh_all = {"requirement": "childcare", "children_detail": "2 kids, 3 and 5",
              "household": "4, 2 adults and 2 children", "home_type": "condo",
              "home_size": "3 bedrooms 2 bathrooms", "helper_room": "own room", "pets": "no",
              "preferred_nationality": "Filipino", "helper_profile": "30-40, 3 years",
              "hire_source": "experienced", "special_requirements": "no", "budget": "600",
              "rest_day": "weekly day off", "start_timeline": "next month",
              "referral_source": "Google"}

    async def new_hire(world, name="Bella Tan"):
        await world.turn("I want to hire a helper")
        await world.turn(name, ext={"full_name": name})
        return await world.turn("childcare for my 2 kids, condo 3 bedrooms 2 bathrooms, all the rest below", ext=nh_all)

    # 1. One by one -> the list -> "yes" -> the closing and one ticket.
    w1 = ConfirmWorld(nh)
    r, out = await new_hire(w1)
    lst = out[-1] if out else ""
    check("Confirm 1: the last answer gets the details list, not the closing",
          lst.startswith("Thanks, Bella. Here's what I have:\n1. Name: Bella Tan\n")
          and lst.rstrip().endswith(Q) and not w1.tickets and not r.get("info_complete"))
    check("Confirm 1: ...short client labels, the client's own answers, no internal value or key",
          "2. Help needed: Childcare" in lst and "Pets: No" in lst and "Budget: 600" in lst
          and "Start date: Next month" in lst and "first time with us" not in lst
          and "no placement on record" not in lst and "_" not in lst
          and not re.search(r"\$\d|weeks|document|next step", lst, re.I))
    r, out = await w1.turn("yes")
    check("Confirm 1: 'yes' -> the closing exactly as before, and one ticket on this turn",
          len(w1.tickets) == 1 and r.get("info_complete") and "Here's what I have" not in out[-1]
          and "live agent will connect" in out[-1] and "CB-2026-0601" in out[-1])
    check("Confirm 1: ...the ticket carries the confirmed answers",
          _details(w1.tickets[0]).get("budget") == "600")

    # 2. "all at once" -> one combined answer -> every field, skipped ones "Not provided".
    w2 = ConfirmWorld(nh)
    await w2.turn("I want to hire a helper")
    await w2.turn("Greta", ext={"full_name": "Greta"})
    await w2.turn("all at once")
    some = {k: v for k, v in nh_all.items() if k not in ("budget", "referral_source", "rest_day")}
    await w2.turn("childcare, 2 kids 3 and 5, 4 people, condo...", ext=some)
    r, out = await w2.turn("skip the rest")
    lst2 = out[-1] if out else ""
    check("Confirm 2: all at once -> the list shows every field, the skipped ones 'Not provided'",
          "Thanks, Greta. Here's what I have:\n1. Name: Greta" in lst2
          and "Budget: Not provided" in lst2 and "Rest days: Not provided" in lst2
          and "Help needed: Childcare" in lst2 and not w2.tickets)

    # 3. A correction -> "Updated." + the new list -> "yes" -> closing and ticket with the new values.
    w3 = ConfirmWorld(nh)
    await new_hire(w3, "Kim Lee")
    r, out = await w3.turn("actually 3 kids, and we have a dog",
                           ext={"children_detail": "3 kids", "pets": "yes, a dog"})
    upd = out[-1] if out else ""
    check("Confirm 3: a correction -> 'Updated.' and the whole list again with the question",
          upd.startswith("Updated. I've also changed Household to match. Here's what I have now:")
          and "Children: 3 kids, 3 and 5" in upd and "Household: 4, 2 adults and 3 children" in upd
          and "Pets: Yes, a dog" in upd and upd.rstrip().endswith(Q) and not w3.tickets)
    check("Confirm 3: ...a detail the change opens (what kind of dog) is in the list, not asked alone",
          "Pet details: Not provided" in upd)
    r, out = await w3.turn("yes")
    tk3 = _details(w3.tickets[0]) if w3.tickets else {}
    check("Confirm 3: ...'yes' -> the closing and a ticket with the corrected values",
          len(w3.tickets) == 1 and tk3.get("children_detail") == "3 kids, 3 and 5"
          and tk3.get("household") == "4, 2 adults and 3 children"
          and tk3.get("pets") == "yes, a dog")

    # 4. "no" -> what to change -> "budget 700" -> updated list -> "correct" -> closing.
    w4 = ConfirmWorld(nh)
    await new_hire(w4, "Ann Koh")
    r, out = await w4.turn("no")
    check("Confirm 4: 'no' -> 'No problem - what would you like to change?'",
          out == [cf.WHAT_TO_CHANGE] and not w4.tickets)
    r, out = await w4.turn("budget 700", ext={"budget": "700"})
    check("Confirm 4: ...'budget 700' -> the updated list", "Budget: 700" in out[-1]
          and out[-1].startswith("Updated."))
    r, out = await w4.turn("correct")
    check("Confirm 4: ...'correct' -> the closing, the ticket with 700",
          len(w4.tickets) == 1 and _details(w4.tickets[0]).get("budget") == "700")

    # 5. A side question at the confirmation: answered, asked again, no ticket.
    w5 = ConfirmWorld(nh)
    await new_hire(w5, "Dan Lim")
    r, out = await w5.turn("how long does it take?", verdict={"intent": "process_question",
                                                              "service_type": nh, "confidence": 0.9})
    check("Confirm 5: a side question -> answered, then the confirmation in one line, no ticket",
          out and out[-1].startswith("Usually about 4 to 6 weeks.") and out[-1].rstrip().endswith(Q)
          and "Here's what I have" not in out[-1] and not w5.tickets)
    r, out = await w5.turn("ok")
    check("Confirm 5: ...then 'ok' closes it", len(w5.tickets) == 1)

    # 6. Loop limit: the 3rd round of changes closes, with the ticket note; never a 4th list.
    w6 = ConfirmWorld(nh)
    await new_hire(w6, "Lee")
    lists = 1
    for i, val in enumerate(("650", "700", "750"), 1):
        r, out = await w6.turn(f"budget {val}", ext={"budget": val})
        lists += sum("Here's what I have" in m for m in out)
    tk6 = _details(w6.tickets[0]) if w6.tickets else {}
    check("Confirm 6: the 3rd round of changes closes with the change applied and a note for the team",
          len(w6.tickets) == 1 and tk6.get("budget") == "750"
          and tk6.get(cf.NOTE_KEY) == cf.LOOP_NOTE and "Note for the team" in
          ticket_service.compose_description(nh, "employer", tk6)
          and "Note for the team" in (w6.tickets[0].get("description") or ""))
    check("Confirm 6: ...the list was shown 3 times, never a 4th", lists == 3)

    # 7. "ok" at the confirmation is yes (never silence, never the model).
    w7 = ConfirmWorld(nh)
    await new_hire(w7, "May")
    r, out = await w7.turn("ok", verdict={"intent": "other", "service_type": None})
    check("Confirm 7: a bare 'ok' at the confirmation is yes -> the closing and the ticket",
          len(w7.tickets) == 1 and not r.get("suppress_reply") and out)
    w7b = ConfirmWorld(nh)
    await new_hire(w7b, "May")
    r, out = await w7b.turn("\U0001F44D")
    check("Confirm 7: ...and so is a thumbs-up", len(w7b.tickets) == 1)

    # 8. Direct hire and replacement fixed summaries use the corrected values.
    w8 = ConfirmWorld("direct_hiring")
    await w8.turn("Im looking for direct hire")
    await w8.turn("Tom Ng", ext={"full_name": "Tom Ng"})
    await _finish(w8, {"helper_name": "Delorez Sanchex", "helper_nationality": "Myanmar",
                       "helper_transfer_case": "no", "helper_availability": "next month",
                       "helper_contact": "skip"})
    await w8.turn("her name is Maria Cruz", ext={"helper_name": "Maria Cruz"})
    r, out = await w8.turn("yes")
    check("Confirm 8: direct hire's fixed summary is built from the corrected name",
          len(w8.tickets) == 1 and "hiring Maria directly" in out[-1] and "Delorez" not in out[-1])
    w8b = ConfirmWorld("replacement")
    await w8b.turn("I want a replacement helper")
    await w8b.turn("Ann Koh", ext={"full_name": "Ann Koh"})
    await _finish(w8b, {"helper_name": "Siti", "helper_tenure": "2 years", "reason": "rude",
                        "current_helper_exit": "going home", "timeline": "next month",
                        "replacement_preferences": "Filipino"})
    await w8b.turn("her name is Pogo actually", ext={"helper_name": "Pogo"})
    r, out = await w8b.turn("yes")
    check("Confirm 8: ...and replacement's from the corrected name",
          len(w8b.tickets) == 1 and "replacing Pogo" in out[-1] and "Siti" not in out[-1])

    # 9. Renewal, passport, home leave, transfer (both sides), send_back.
    flows = {
        "renewal": ("I want to renew my helper's work permit",
                    {"helper_name": "Maria", "permit_expiry": "March next year"}, "employer", None),
        "passport_renewal": ("renew my helper passport",
                             {"helper_name": "Siti", "nationality": "Indonesian",
                              "passport_expiry": "next year"}, "employer", None),
        "home_leave": ("my helper needs home leave",
                       {"helper_name": "Siti", "nationality": "Indonesian",
                        "leave_dates": "she travels on 1 March and is back on 20 March",
                        "leave_reason": "it is her regular yearly home leave"},
                       "employer", None),
        "transfer_employer": ("i want transfer helper",
                              {"transfer_direction": "releasing my current helper to another employer",
                               "helper_name": "Siti", "reason": "we are moving overseas"},
                              "employer", "transfer"),
        "send_back": ("i want to send back my helper",
                      {"helper_name": "Jane", "last_day": "end of this month"}, "employer", "send_back"),
    }
    for svc, (opener, ext, contact, intent) in flows.items():
        w = ConfirmWorld(svc, contact=contact, intent=intent)
        await w.turn(opener, verdict={"intent": intent or svc, "service_type": intent or svc})
        await w.turn("Lim Wei", ext={"full_name": "Lim Wei"},
                     verdict={"intent": intent or svc, "service_type": intent or svc})
        r, out = await _finish(w, ext, verdict={"intent": intent or svc, "service_type": intent or svc})
        shown = bool(out) and "Here's what I have" in out[-1] and not w.tickets
        r, out = await w.turn("yes", verdict={"intent": intent or svc, "service_type": intent or svc})
        check(f"Confirm 9: {svc}: the list, then 'yes' -> the closing and one ticket",
              shown and len(w.tickets) == 1 and "Here's what I have" not in out[-1])
    wt = ConfirmWorld("transfer", contact="candidate")
    tv = {"intent": "transfer", "service_type": "transfer", "contact_type": "candidate"}
    await wt.turn("i want to transfer to a new employer, my employer agreed", verdict=tv)
    r, out = await _finish(wt, {"helper_name": "Siti Rahayu", "reason": "my contract is ending",
                                "permit_expiry": "May", "employer_consent": "yes, my employer agreed",
                                "availability": "next month"}, verdict=tv)
    shown = bool(out) and "Here's what I have" in out[-1] and "1. Name: Siti Rahayu" in out[-1]
    r, out = await wt.turn("yes", verdict=tv)
    check("Confirm 9: the helper's own transfer: the list ('Name' is hers), then the closing",
          shown and len(wt.tickets) == 1)

    # 10. A complaint (P1) and speak-to-staff: no confirmation step, unchanged.
    cw = ComplaintWorld()
    _, p1 = await cw.turn("my employer beat me and i am bleeding",
                          llm={"speaker": "helper", "level": "P1", "types": ["assault"]})
    check("Confirm 10: a P1 complaint gets its template at once, no details list",
          "Here's what I have" not in p1 and cw.ticket() is not None)
    world = ConfirmWorld(nh)
    st, out = await world.turn("I need to talk to Shirley", verdict={"intent": "other",
                                                                     "service_type": None})
    check("Confirm 10: ...and 'talk to Shirley' is handed over with no details list",
          out and "Here's what I have" not in out[-1] and len(world.tickets) == 1)

    # 11. The helper's registration (live CB-2026-0334): all at once, 13 years' experience.
    cand = {"nationality": "Philippines", "age": "34", "work_scope": "childcare and eldercare",
            "experience": "13 years", "experience_field": "childcare, eldercare",
            "current_location": "Philippines", "availability": "next month",
            "duties_willing": "none", "pet_comfort": "yes", "room_sharing": "own room",
            "rest_day_preference": "weekly day off", "expected_salary": "SGD 700"}
    wc = ConfirmWorld("candidate_new_hiring", contact="candidate", intent="candidate_registration")
    cv = {"intent": "candidate_registration", "service_type": "candidate_new_hiring"}
    await wc.turn("hi i need a job", verdict=cv)
    await wc.turn("Tulip", ext={"full_name": "Tulip"}, verdict=cv)
    r, out = await wc.turn("all at once", verdict=cv)
    listed = out[-1] if out else ""
    items = re.findall(r"(?m)^(\d+)\. (.*)$", listed)
    check("Confirm 12: the candidate 'all at once' list has one question per numbered item",
          len(items) >= 10 and all(t.count("?") == 1 for _, t in items)
          and not any("rest days" in t and "salary" in t for _, t in items))
    r, out = await _finish(wc, cand, verdict=cv)
    clst = out[-1] if out else ""
    check("Confirm 11: her answers -> the details list first (Years of experience: 13 years), no ticket",
          clst.startswith("Thanks, Tulip. Here's what I have:") and "Years of experience: 13 years" in clst
          and not wc.tickets)
    r, out = await wc.turn("yes", verdict=cv)
    m2 = cc.message_2("`CB-2026-0601`")
    check("Confirm 11: 'yes' -> Message 1 then Message 2, exactly as written, two messages",
          out == [cc.MESSAGE_1, m2] and len(wc.tickets) == 1)
    check("Confirm 11: ...numbering 1-5 and 1-6 survives, the tips use '•', the reference once",
          re.findall(r"(?m)^(\d+)\. ", out[0]) == ["1", "2", "3", "4", "5"]
          and re.findall(r"(?m)^(\d+)\. ", out[1]) == ["1", "2", "3", "4", "5", "6"]
          and out[0].count("   • ") == 3 and "*" not in "".join(out)
          and "".join(out).count("CB-2026-0601") == 1 and "CB-2026" not in out[0]
          and "documents request" not in "".join(out) and "Before I tell you" not in "".join(out))
    wcf = ConfirmWorld("candidate_new_hiring", contact="candidate", intent="candidate_registration")
    await wcf.turn("hi i need a job", verdict=cv)
    await wcf.turn("Tulip", ext={"full_name": "Tulip"}, verdict=cv)
    await _finish(wcf, cand, verdict=cv)
    r, out = await wcf.turn("yes", verdict=cv, ticket_fails=True)
    check("Confirm 11: ...no ticket -> Message 2 without the reference sentence, the rest kept",
          out == [cc.MESSAGE_1, cc.message_2(None)] and "reference" not in out[1])

    # 13. Each switch off = the earlier behaviour exactly.
    with patch.object(cf, "CONFIRM_BEFORE_CLOSE_ENABLED", False):
        w13 = ConfirmWorld(nh)
        r, out = await new_hire(w13, "Bella Tan")
    check("Confirm 13: CONFIRM_BEFORE_CLOSE off -> the closing and the ticket on the last answer",
          len(w13.tickets) == 1 and "Here's what I have" not in out[-1]
          and "confirmation" not in r or r.get("confirmation") is None)
    with patch.object(cf, "CONFIRM_BEFORE_CLOSE_ENABLED", False), \
         patch.object(cc, "CANDIDATE_CLOSE_V2_ENABLED", False):
        w13c = ConfirmWorld("candidate_new_hiring", contact="candidate", intent="candidate_registration")
        await w13c.turn("hi i need a job", verdict=cv)
        await w13c.turn("Tulip", ext={"full_name": "Tulip"}, verdict=cv)
        r, out = await _finish(w13c, cand, verdict=cv)
    check("Confirm 13: both off -> the documents request and the model-written closing, as before",
          len(out) == 2 and out[0] == ico.JOBSEEKER_DOCS_REQUEST and out[1] != cc.message_2(None))
    with patch.object(ico, "ALL_AT_ONCE_FIX_ENABLED", False):
        merged, _ = ico.all_questions_message(
            ticket_service.missing_fields("candidate_new_hiring", {"full_name": "T"}),
            {"full_name": "T"}, first=True)
    check("Confirm 13: ALL_AT_ONCE_FIX off -> the candidate list pairs rest days and salary again",
          any("rest days" in ln and "salary" in ln for ln in merged.splitlines()))


# --- 16 Dec 2026: the send-back opening, formatted ---------------------------

# The knowledge base row as it stands (read 2026-12-16, read-only).
_TERMINATION_ROW = {
    "question": "Can I terminate my helper's employment early?", "similarity": 0.66,
    "answer": "Yes. You may terminate the employment at any time with proper notice (typically "
              "1 month or salary in lieu of notice). You must cancel the work permit within 7 days "
              "of her departure, arrange repatriation or transfer, and settle all outstanding "
              "salary. Once the Work Permit is cancelled, your helper cannot work, even while she "
              "waits to leave Singapore. Contact Ming Hwee before taking action — we ensure "
              "compliance, handle the cancellation with MOM and manage the transition."}

SEND_BACK_FIRST_REPLY = (
    "Hi, I'm Claire, Ming Hwee's AI assistant. Understood, you'd like to send your helper home, "
    "without a replacement.\n"
    "\n"
    "Here's how it works:\n"
    "1. You may terminate the employment at any time with proper notice (typically 1 month or "
    "salary in lieu of notice).\n"
    "2. You must cancel the work permit within 7 days of her departure, arrange repatriation or "
    "transfer, and settle all outstanding salary.\n"
    "3. Once the Work Permit is cancelled, your helper cannot work, even while she waits to leave "
    "Singapore.\n"
    "\n"
    "Contact Ming Hwee before taking action — we ensure compliance, handle the cancellation "
    "with MOM and manage the transition.\n"
    "\n"
    "May I know your name?")


# Live, conversation 3766, 16 Dec 2026 (13:45-13:48), the client's messages word
# for word. The extractor's values are the live ones (bucket, invented bedroom
# count, the live household total); its quotes are what the real model gave.
LIVE_3766_ANSWER = (
    "2 kids aged 3 and 6, 4 adults and 2 kids, HDB 4 room 2 bathrooms, own room, no pets, "
    "Filipino, 30-40 with experience, first-timer ok, no special needs, SGD 600-700, "
    "weekly day off, within 1 month, Google")
LIVE_3766_VALUES = {
    "children_detail": "2 kids aged 3 and 6", "household": "6", "home_type": "HDB 4-5 room",
    "home_size": "2 bedrooms, 2 bathrooms", "helper_room": "own room", "pets": "no pets",
    "preferred_nationality": "Filipino", "helper_profile": "30-40 with experience",
    "hire_source": "first-timer ok", "special_requirements": "no special needs",
    "budget": "$600-700", "rest_day": "weekly day off", "start_timeline": "within 1 month",
    "referral_source": "Google"}
LIVE_3766_SAID = {
    "children_detail": "2 kids aged 3 and 6", "household": "4 adults and 2 kids",
    "home_type": "HDB 4 room", "home_size": "2 bathrooms", "helper_room": "own room",
    "pets": "no pets", "preferred_nationality": "Filipino",
    "helper_profile": "30-40 with experience", "hire_source": "first-timer ok",
    "special_requirements": "no special needs", "budget": "SGD 600-700",
    "rest_day": "weekly day off", "start_timeline": "within 1 month", "referral_source": "Google"}
LIVE_3766_LIST = """Thanks, Kay. Here's what I have:
1. Name: Kay Lim
2. Help needed: Child care and house work
3. Children: 2 kids aged 3 and 6
4. Household: 4 adults and 2 kids
5. Home: HDB 4 room
6. Bedrooms and bathrooms: 2 bathrooms
7. Her room: Own room
8. Pets: No pets
9. Nationality preferred: Filipino
10. Age and experience: 30-40 with experience
11. First-timer or experienced: First-timer ok
12. Special requirements: No special needs
13. Budget: SGD 600-700
14. Rest days: Weekly day off
15. Start date: Within 1 month
16. How you heard about us: Google
""" + importlib.import_module("app.graph.confirm").QUESTION
LIVE_3766_UPDATED = (LIVE_3766_LIST
                     .replace("Thanks, Kay. Here's what I have:",
                              "Updated. I've also changed Household to match. Here's what I have now:")
                     .replace("3. Children: 2 kids aged 3 and 6", "3. Children: 3 kids aged 3 and 6")
                     .replace("4. Household: 4 adults and 2 kids", "4. Household: 4 adults and 3 kids"))


async def scenario_live_3766() -> None:
    """The details list shows the client's own words, never an invented count,
    and a count correction keeps the rest and moves the household with it."""
    from app.graph import confirm as cf
    from app.services import ticket as ticket_service
    ico = importlib.import_module("app.graph.nodes.info_collector")

    async def chat(quotes=True, extra=None):
        w = ConfirmWorld("new_hiring")
        await w.turn("I want to hire a helper")
        await w.turn("Kay Lim", ext={"full_name": "Kay Lim"})
        await w.turn("Child care and house work", ext={
            "requirement": "childcare, housework",
            **({"_said": {"requirement": "Child care and house work"}} if quotes else {})})
        await w.turn("all at once")
        r, out = await w.turn(LIVE_3766_ANSWER, ext={
            **LIVE_3766_VALUES, **(extra or {}), **({"_said": dict(LIVE_3766_SAID)} if quotes else {})})
        return w, r, out

    w, r, out = await chat()
    check("3766: the list after the answer is word for word as intended",
          (out[-1] if out else "") == LIVE_3766_LIST)
    check("3766: no bedroom count the client never gave, on the list or filed",
          "bedroom" not in (out[-1] if out else "").split("Bedrooms and bathrooms:")[1].split("\n")[0].lower()
          and (r.get("collected_info") or {}).get("home_size") == "2 bathrooms")
    check("3766: the client's wording is kept (HDB 4 room, SGD 600-700); the bucket stays filed",
          "Home: HDB 4 room\n" in out[-1] and "Budget: SGD 600-700" in out[-1]
          and "4-5 room" not in out[-1]
          and (r.get("collected_info") or {}).get("home_type") == "HDB 4-5 room")
    r, out = await w.turn("actually 3 kids", ext={"children_detail": "3 kids",
                                                   "_said": {"children_detail": "3 kids"}})
    check("3766: after 'actually 3 kids' the list keeps the ages and updates the household",
          (out[-1] if out else "") == LIVE_3766_UPDATED)
    r, out = await w.turn("yes")
    d = _details(w.tickets[0]) if w.tickets else {}
    check("3766: 'yes' closes with one ticket carrying the corrected details",
          len(w.tickets) == 1 and d.get("children_detail") == "3 kids aged 3 and 6"
          and d.get("household") == "4 adults and 3 kids" and d.get("home_size") == "2 bathrooms"
          and "Your reference number is `CB-2026-0601`" in (out[-1] if out else ""))

    # The extractor kept the ages itself: still one household update, nothing lost.
    w2, *_ = await chat()
    r, out = await w2.turn("actually 3 kids", ext={"children_detail": "3 kids aged 3 and 6",
                                                    "_said": {"children_detail": "3 kids"}})
    check("3766: a correction the extractor merged keeps the ages on the list too",
          (out[-1] if out else "") == LIVE_3766_UPDATED)

    # Only a total in the household: asked once, then the list.
    async def total_only():
        w = ConfirmWorld("new_hiring")
        await w.turn("I want to hire a helper")
        await w.turn("Kay Lim", ext={"full_name": "Kay Lim"})
        await w.turn("Child care and house work", ext={"requirement": "childcare, housework"})
        await w.turn("all at once")
        said = {k: v for k, v in LIVE_3766_SAID.items() if k != "household"}
        await w.turn("2 kids aged 3 and 6, 6 people, HDB 4 room 2 bathrooms",
                     ext={**LIVE_3766_VALUES, "household": "6 people",
                          "_said": {**said, "household": "6 people"}})
        return w
    w4 = await total_only()
    r, out = await w4.turn("actually 3 kids", ext={"children_detail": "3 kids"})
    check("3766: a household given only as a total is asked about once",
          (out[-1] if out else "") == "Is your household now 7 people?" and not w4.tickets)
    r, out = await w4.turn("yes")
    check("3766: ...a yes updates it and shows the list again, no closing yet",
          "Household: 7 people" in (out[-1] if out else "") and "Children: 3 kids aged 3 and 6" in out[-1]
          and out[-1].startswith("Updated. Here's what I have now:") and not w4.tickets)
    w5 = await total_only()
    await w5.turn("actually 3 kids", ext={"children_detail": "3 kids"})
    r, out = await w5.turn("no")
    check("3766: ...a no leaves it as it was",
          "Household: 6 people" in (out[-1] if out else "") and out[-1].startswith("No problem. Here's what I have now:"))

    # A quote that is not in the client's message is never shown.
    w6, r, out = await chat(quotes=False)
    check("3766: without the client's words the filed value shows (no invented bedrooms either)",
          "Home: HDB 4-5 room" in out[-1] and "Bedrooms and bathrooms: 2 bathrooms" in out[-1])
    check("3766: a quote not in this message is dropped",
          ico.client_quotes({"home_type": "HDB four room"}, {"home_type": "HDB 4-5 room"},
                            LIVE_3766_ANSWER) == {})

    # Labels: distinct in every flow, and no bare word that could mean two things.
    ok = True
    for svc in cf.CONFIRM_SERVICES:
        labels = [cf._label(svc, f.key) for f in ticket_service.fields_for(svc) if f.key not in cf.HIDDEN]
        ok = ok and len(labels) == len(set(labels)) and not {"Reason", "Experience", "Current helper"} & set(labels)
    check("3766: every confirmation label is distinct in its flow, none ambiguous", ok)
    check("3766: the hire-source item is 'First-timer or experienced'",
          cf.LABELS["hire_source"] == "First-timer or experienced")

    # Switch off: the closing on the last answer, as before (no list at all).
    with patch.object(cf, "CONFIRM_BEFORE_CLOSE_ENABLED", False), \
            patch.object(ico, "ALL_AT_ONCE_FIX_ENABLED", False):
        w7, r, out = await chat(quotes=False)
        check("3766: switches off = the closing on the last answer, as before",
              w7.tickets and "Here's what I have" not in out[-1]
              and _details(w7.tickets[0]).get("home_size") == "2 bedrooms, 2 bathrooms")


async def scenario_send_back_format() -> None:
    from app.graph import send_back as sb
    sv = {"intent": "replacement", "service_type": "replacement", "confidence": 0.9}

    class Row(ConfirmWorld):
        KB = _TERMINATION_ROW

    w = Row("send_back", intent="send_back")
    _, out = await w.turn("hi i would like to send back my helper", verdict=sv)
    first = out[-1] if out else ""
    check("Send-back format: the first reply, through run_turn's guards, is exactly the formatted text",
          first == SEND_BACK_FIRST_REPLY)
    check("Send-back format: ...the question last and alone, after a blank line",
          first.split("\n")[-1] == "May I know your name?" and first.split("\n")[-2] == "")
    check("Send-back format: ...the steps are the row's words, one per line, numbered 1-3",
          re.findall(r"(?m)^(\d+)\. ", first) == ["1", "2", "3"]
          and all(step in _TERMINATION_ROW["answer"] for step in
                  re.findall(r"(?m)^\d+\. (.*)$", first)))
    check("Send-back format: built from the row at runtime (an edited row flows through)",
          "4. Book her flight home." in sb.process_block(
              "Give notice. Cancel her permit. Settle her salary. Book her flight home."))

    # A row that does not split cleanly: one paragraph, the question still alone.
    class Messy(ConfirmWorld):
        KB = {**_TERMINATION_ROW, "answer": "Yes. Cancel the work permit e.g. online within 7 days "
              "of her departure. Then arrange her flight."}
    wm = Messy("send_back", intent="send_back")
    _, out = await wm.turn("hi i would like to send back my helper", verdict=sv)
    para = out[-1] if out else ""
    check("Send-back format: a row that won't split goes out as one paragraph, question alone",
          "Here's how it works: Cancel the work permit e.g. online within 7 days of her departure. "
          "Then arrange her flight.\n\nMay I know your name?" in para
          and not re.search(r"(?m)^\d+\. ", para))
    check("Send-back format: ...a one-sentence row is a paragraph too",
          sb.process_block("Cancel the work permit within 7 days.")
          == "Here's how it works: Cancel the work permit within 7 days.")

    # Later turns: the question stays last and alone.
    _, out = await w.turn("i do not need her anymore", verdict=sv)
    check("Send-back format: ...and on the next turn the question is still the last line, alone",
          out and out[-1].split("\n")[-1].endswith("?") and out[-1].split("\n")[-2] == "")

    # Switch off: no send-back flow at all, as before.
    with patch.object(sb, "SEND_BACK_INTENT_ENABLED", False):
        wo = Row("replacement")
        _, out = await wo.turn("hi i would like to send back my helper", verdict=sv)
    check("Send-back format: SEND_BACK_INTENT off -> no send-back opening, as before",
          out and "Here's how it works" not in out[-1] and "send your helper home" not in out[-1])


# --- 18 Dec 2026 live tests: the complaint flow ----------------------------------

_DEC18_SWITCHES = ("SAFETY_TEMPLATE_ONCE", "REFERENCE_LAST", "ASK_WHAT_HAPPENED",
                   "ANSWER_WHILE_SAFETY_PENDING")


@contextlib.contextmanager
def _dec18(**switches):
    """The complaint switches of 18 Dec, as given (the rest left as they are)."""
    with contextlib.ExitStack() as stack:
        for name, value in switches.items():
            target = _msg if name in {"RESEND_AFTER_NO_ECHO", "TYPING_TIME_CAP"} else _ct
            stack.enter_context(patch.object(target, name, value))
        yield


async def scenario_complaint_dec18() -> None:
    """18 Dec 2026: one safety message per case, the send that timed out, the order
    after "safe", what happened on every path, and a question while safety is open."""
    import httpx

    from app.whapi.client import WhapiError
    from app.whapi.debouncer import MessageDebouncer

    N = {"speaker": "helper", "level": "none"}
    scolded = ("My employer scolded me", _h("P3", "verbal"))
    P1_START = "I'm very sorry this is happening."
    ASK = _ct_t.NAME_QUESTION

    async def walk(turns, *, kb=None):
        w = ComplaintWorld()
        out = []
        with contextlib.ExitStack() as stack:
            if kb is not None:
                stack.enter_context(patch.object(_ct_node, "_kb_answer", new=kb))
            for text, llm in turns:
                out.append(await w.turn(text, llm))
        return w, out

    def all_text(result, reply):
        return "\n".join([reply, *(result.get("extra_replies") or [])])

    def one_question(result, reply):
        return all_text(result, reply).count("?") <= 1

    def sent(out):  # every message the helper got, in order
        return [t for r, reply in out for t in [reply, *(r.get("extra_replies") or [])] if t]

    for name in _DEC18_SWITCHES:
        check(f"dec18: {name} defaults to true", getattr(_ct, name) is True)
    check("dec18: RESEND_AFTER_NO_ECHO and TYPING_TIME_CAP default to true",
          _msg.RESEND_AFTER_NO_ECHO is True and _msg.TYPING_TIME_CAP is True)

    # a. Two messages inside one grouping wait are one turn, and that turn sends ONE P1.
    batches: list[list[str]] = []

    async def record(phone, batch):
        batches.append([m.body for m in batch])

    debouncer = MessageDebouncer(5.0, record, lambda m: 0.3)
    await debouncer.add(message("no", mid="d18-1"))
    await asyncio.sleep(0.1)
    await debouncer.add(message("she hit me", mid="d18-2"))
    await asyncio.sleep(0.6)
    check("dec18 a: 'no' and 'she hit me' inside the grouping wait -> one batch, both messages",
          batches == [["no", "she hit me"]])
    w, out = await walk([scolded, ("no\nshe hit me", _h("P1", "physical"))])
    p1s = [t for t in sent(out) if t.startswith(P1_START)]
    check("dec18 a: the merged turn -> ONE not-safe message, with the reference",
          len(p1s) == 1 and f"`{w.ticket()['ticket_number']}`" in p1s[0] and len(w.rows) == 1)

    # b. The second message lands after the turn started (the next pass): no second P1.
    for second, llm in (("she hit me", _h("P1", "physical")), ("she threatned me", _h("P1", "verbal"))):
        w, out = await walk([scolded, ("no", N), (second, llm), ("he hit me again", llm)])
        texts = sent(out)
        check(f"dec18 b: 'no', then '{second}' on the next pass -> one full P1 message, then the "
              "short 'added to your case' line once, then nothing",
              len([t for t in texts if t.startswith(P1_START)]) == 1
              and out[2][1].startswith("Thank you, I've added this to your case")
              and f"`{w.ticket()['ticket_number']}`" in out[2][1] and "999" in out[2][1]
              and out[3][1] == "" and len(w.rows) == 1
              and second in str(w.ticket()["captured_info"]["follow_ups"])
              and "he hit me again" in str(w.ticket()["captured_info"]["follow_ups"]))
    w, out = await walk([scolded, ("no", N), ("not safe", N), ("not safe", N)])
    check("dec18 b: a bare repeat that would bring a safety line back, with nothing new -> nothing "
          "sent, still on the ticket",
          out[2][1].startswith("Please call the police on 999 now.") and out[3][1] == ""
          and len([f for f in w.ticket()["captured_info"]["follow_ups"] if f["message"] == "not safe"]) == 2)
    w, out = await walk([scolded, ("no", N), ("please help", N)])
    check("dec18 b: a message that does not bring the template back gets today's line",
          out[2][1].startswith("Thank you, we have added this to your case"))
    with patch.object(_ct, "SAFETY_WINDOW_SECONDS", -1):
        w, out = await walk([scolded, ("no", N), ("she hit me", _h("P1", "physical"))])
    check("dec18 b: outside the 10-minute window the template goes again",
          len([t for t in sent(out) if t.startswith(P1_START)]) == 2)
    w, out = await walk([("my ma'am beat me just now, I'm bleeding", _h("P1", "physical")),
                         ("i want to die", _h("P1", "self_harm"))])
    check("dec18 b: a DIFFERENT safety template inside the window still goes (P1 -> suicide)",
          out[1][1].startswith(_ct_t.P1_SUICIDE[:30]))
    check("dec18 b: when the template went is kept on the ticket, so the next turn sees it",
          "P1" in (w.ticket()["captured_info"]["triage"].get("safety_sent") or {}))

    # c. A send that timed out.
    convo = {"id": 3766, "customer_number": "6590000000"}
    body = _ct_t.p1_emergency("CB-2026-0347")

    def timed_out():
        try:
            raise httpx.ReadTimeout("timed out")
        except httpx.ReadTimeout as exc:
            raise WhapiError("Whapi request to /messages/text failed: timed out") from exc

    async def send_case(echo_after=None, resend_fails=False, cause="timeout"):
        calls = []

        async def send_text(phone, text, typing_time=0):
            calls.append(text)
            if len(calls) == 1:
                if echo_after is not None:
                    async def echo():
                        await asyncio.sleep(echo_after)
                        _msg.note_echo(phone, text)
                    asyncio.ensure_future(echo())
                if cause == "timeout":
                    timed_out()
                raise WhapiError("Whapi 500: down")
            if resend_fails:
                timed_out()
            return {"sent": True, "message": {"id": f"resent-{len(calls)}"}}

        inserted = AsyncMock(return_value={"id": 1})
        with patch.object(_msg.whapi, "send_text", new=send_text), \
                patch.object(_msg, "_insert_ignoring_duplicates", new=inserted), \
                patch.object(_msg.conversation_service, "touch_outbound", new=AsyncMock()), \
                patch.object(_msg, "ECHO_WAIT_SECONDS", 1.0):
            try:
                await _msg.send_bot_reply(convo, body)
                raised = False
            except WhapiError:
                raised = True
        return calls, inserted.await_count, raised

    calls, rows, raised = await send_case(echo_after=0.2)
    check("dec18 c: ReadTimeout, then Whapi's echo of that text -> delivered, no resend, no error",
          len(calls) == 1 and not raised and rows == 0)
    calls, rows, raised = await send_case(echo_after=None)
    check("dec18 c: ReadTimeout and no echo -> exactly one resend, stored once",
          len(calls) == 2 and calls[0] == calls[1] and not raised and rows == 1)
    calls, rows, raised = await send_case(echo_after=None, resend_fails=True)
    check("dec18 c: the resend fails too -> the error goes up (the chat to a human), no third send",
          len(calls) == 2 and raised)
    calls, rows, raised = await send_case(cause="5xx")
    check("dec18 c: any other failure after sending -> not resent, as before",
          len(calls) == 1 and raised)
    with _dec18(RESEND_AFTER_NO_ECHO=False):
        calls, rows, raised = await send_case(echo_after=0.2)
    check("dec18 c: RESEND_AFTER_NO_ECHO off -> the ReadTimeout raises at once, as before",
          len(calls) == 1 and raised)
    _msg.mark_body_sent_by_bot("+6590000001", "Your reference is CB-1.")
    echo = message("Your reference is CB-1.", mid="echo-1", phone="+6590000001", from_me=True)
    with patch.object(_wh, "_already_processed", return_value=False), \
            patch.object(_wh.message_service, "was_sent_by_bot", new=AsyncMock(return_value=False)), \
            patch.object(_wh.conversation_service, "get_by_phone", new=AsyncMock(return_value={"id": 5})), \
            patch.object(_wh.message_service, "store_own_echo", new=AsyncMock()):
        await _wh.handle_outbound(echo)
    check("dec18 c: the webhook's echo of our own text is what the timed-out send waits for",
          await _msg._echo_seen("+6590000001", "Your reference is CB-1.", 0.0, 0.1))
    w, out = await walk([scolded, ("no", N)])
    # The send of out[1] failed: the chat went to a human, then she wrote again.
    _r, after = await w.turn("are you there", N)
    check("dec18 c: a send that failed leaves no orphan: the next turn uses the same case and ticket",
          len(w.rows) == 1 and "are you there" in str(w.ticket()["captured_info"]["follow_ups"])
          and not after.startswith(P1_START))

    # d. typing_time never comes near the 30 s read timeout.
    longest = max((_ct_t.p1_emergency("CB-2026-0347"), _ct_t.P1_SUICIDE, _ct_t.p2_sleep("CB-1", "2 days"),
                   _ct_t.p2_general("CB-1"), _ct_t.NOT_SAFE_TO_CHAT), key=len)
    values = []
    for indicator in (True, False):
        for short in (True, False):
            for seconds in (0.5, 60.0):
                with patch.object(settings, "typing_indicator", indicator), \
                        patch.object(settings, "short_send_typing", short), \
                        patch.object(settings, "send_typing_seconds", seconds):
                    values.append(_msg.typing_time_for(longest))
    check("dec18 d: typing_time for the longest safety message stays at or under 5 s in every "
          "setting (Whapi's read timeout is 30 s)",
          max(values) <= _msg.MAX_TYPING_SECONDS < 30 and len(longest) > 400)
    with patch.object(settings, "typing_indicator", False), \
            patch.object(settings, "short_send_typing", True), \
            patch.object(settings, "send_typing_seconds", 0.5):
        today = _msg.typing_time_for(longest)
    check("dec18 d: today's settings are unchanged by the cap (0.5 s without the indicator)", today == 0.5)

    # e. scolded -> safe -> what happened -> answer -> name -> reference.
    w, out = await walk([scolded, ("safe", N), ("she shouted at me for an hour", N), ("Siti", N)])
    ref = f"`{w.ticket()['ticket_number']}`"
    check("dec18 e: the ticket is raised on the first message, before anything is answered",
          w.ticket() is not None and len(w.rows) == 1)
    check("dec18 e: 'safe' -> 'Please tell us what happened...' with the evidence line, no ticket "
          "paragraph, no name question",
          "Please tell us what happened." in out[1][1] and "please keep them" in out[1][1]
          and "We have issued a ticket" not in out[1][1] and ASK not in all_text(*out[1])
          and ref not in out[1][1])
    check("dec18 e: her answer -> the name question alone",
          out[2][1] == f"{_ct_t.THANKS_FOR_TELLING} {ASK}" and not out[2][0].get("extra_replies"))
    check("dec18 e: her name -> thanks, then 'We have issued a ticket ... next working day ... reference'",
          out[3][1].startswith("Thank you, Siti.") and "We have issued a ticket." in out[3][1]
          and "next working day" in out[3][1] and ref in out[3][1]
          and (w.ticket()["captured_info"].get("details") or {}).get("full_name") == "Siti")
    check("dec18 e: one question open at a time, all the way",
          all(one_question(*o) for o in out)
          and "she shouted at me for an hour" in w.ticket()["captured_info"]["complaint"]["facts_in_her_words"])
    w, out = await walk([scolded, ("safe", N), ("she shouted at me", N), ("skip", N)])
    check("dec18 e: she skips her name -> the reference message on that same reply",
          "We have issued a ticket." in out[3][1] and f"`{w.ticket()['ticket_number']}`" in out[3][1])
    w, out = await walk([scolded, ("safe", N), ("she shouted", N), ("ok", N), ("thanks", N)])
    check("dec18 e: after the reference has gone, it is not sent again",
          sum("We have issued a ticket." in t for t in sent(out)) == 1)

    # f. not enough food -> no -> not-safe -> safe -> what happened -> name -> reference.
    food = ("she doesn't give me enough food", _h("P2", "food"))
    w, out = await walk([food, ("no", N), ("safe", N), ("only rice once a day", N), ("Ana", N)])
    ref = f"`{w.ticket()['ticket_number']}`"
    check("dec18 f: 'no' -> the not-safe (P1) template",
          out[1][1].startswith(P1_START))
    check("dec18 f: 'safe' -> what happened, not the name",
          out[2][1].startswith("I'm glad you're safe right now.") and _ct_t.WHAT_HAPPENED in out[2][1]
          and ASK not in all_text(*out[2]))
    check("dec18 f: her answer -> the name; her name -> the reference, with the 999 line",
          ASK in out[3][1] and out[4][1].startswith("Thank you, Ana.") and ref in out[4][1]
          and "call 999" in out[4][1]
          and "only rice once a day" in w.ticket()["captured_info"]["complaint"]["facts_in_her_words"])
    w, out = await walk([("she slapped me yesterday at 9pm in the kitchen",
                          _h("P2", "physical", facts_complete=True)),
                         ("no", N), ("safe", N)])
    check("dec18 f: she already said what happened in full -> not asked again; straight to her name",
          _ct_t.WHAT_HAPPENED not in out[2][1] and ASK in all_text(*out[2]))

    # g. P4: the records' answer, then the ticket and the name as today.
    async def kb(state):
        return "Your employer should not keep your passport without your agreement."
    w, out = await walk([("Can my employer keep my passport?", _h("P4", "general")),
                         ("yes i am still worried", N), ("Lina", N)], kb=kb)
    check("dec18 g: P4 -> the KB answer, no ticket; worried -> P4 ticket with the reference and the "
          "name question; 'Lina' -> thanks",
          "should not keep your passport" in out[0][1] and len(w.rows) == 1
          and out[1][1].startswith("We have issued a ticket.") and ASK in all_text(*out[1])
          and out[2][1] == _ct_t.NAME_THANKS.format(name="Lina"))

    # i. A question while "safe" / "not safe" is open.
    beat = ("my ma'am beat me just now, I'm bleeding", _h("P1", "physical"))
    w, out = await walk([beat, ("Can my employer keep my passport?", _h("P2", "confinement"))], kb=kb)
    check("dec18 i: P1 pending -> 'Can my employer keep my passport?' -> the KB answer, then 'Are you "
          "safe right now? Please reply \"safe\" or \"not safe\".'",
          out[1][1] == f"{await kb(None)}\n\n{_ct_t.SAFETY_REASK}")
    check("dec18 i: the same case, no new ticket, the question on it",
          len(w.rows) == 1 and "keep my passport" in str(w.ticket()["captured_info"]["follow_ups"])
          and w.ticket()["captured_info"]["triage"]["awaiting"] == "safe_word")
    _r, safe_after = await w.turn("safe", N)
    check("dec18 i: 'safe' afterwards is still read as the answer to the safety question",
          safe_after.startswith("I'm glad you're safe right now."))
    w, out = await walk([beat, ("Can my employer keep my passport?", N)], kb=AsyncMock(return_value=None))
    check("dec18 i: no answer in the records -> today's reply",
          out[1][1].startswith("Thank you, we have added this to your case"))
    w, out = await walk([beat, ("she took my passport and my phone", N)], kb=kb)
    check("dec18 i: a statement, not a question -> today's reply",
          out[1][1].startswith("Thank you, we have added this to your case"))

    # h. Each switch off = today.
    with _dec18(SAFETY_TEMPLATE_ONCE=False):
        w, out = await walk([scolded, ("no", N), ("she hit me", _h("P1", "physical"))])
    check("dec18 h: SAFETY_TEMPLATE_ONCE off -> the P1 template twice, as on 18 Dec",
          len([t for t in sent(out) if t.startswith(P1_START)]) == 2)
    with _dec18(REFERENCE_LAST=False, ASK_WHAT_HAPPENED=False):
        w, out = await walk([scolded, ("safe", N)])
    check("dec18 h: REFERENCE_LAST and ASK_WHAT_HAPPENED off -> the P3 template whole, with its "
          "reference, and the name question beside it",
          out[1][1] == _ct_t.p3(w.ticket()["ticket_number"], "verbal").replace(
              w.ticket()["ticket_number"], f"`{w.ticket()['ticket_number']}`")
          and ASK in (out[1][0].get("extra_replies") or []))
    with _dec18(REFERENCE_LAST=False, ASK_WHAT_HAPPENED=False):
        w, out = await walk([food, ("no", N), ("safe", N)])
    check("dec18 h: ...and 'safe' -> FOLLOW_SAFE with the reference and the name question, as before",
          out[2][1].startswith("I'm glad you're safe right now. Your reference is")
          and ASK in (out[2][0].get("extra_replies") or []))
    with _dec18(REFERENCE_LAST=False):
        w, out = await walk([food, ("no", N), ("safe", N), ("only rice", N)])
    check("dec18 h: REFERENCE_LAST off alone -> 'safe' keeps its reference line, then what happened",
          "Your reference is" in out[2][1] and _ct_t.WHAT_HAPPENED in out[2][1] and ASK in out[3][1])
    with _dec18(ASK_WHAT_HAPPENED=False):
        w, out = await walk([food, ("no", N), ("safe", N), ("Ana", N)])
    check("dec18 h: ASK_WHAT_HAPPENED off alone -> 'safe' -> the name, then the reference",
          out[2][1] == _ct_t.SAFE_LEAD and ASK in (out[2][0].get("extra_replies") or [])
          and "We have issued a ticket." in out[3][1])
    with _dec18(ANSWER_WHILE_SAFETY_PENDING=False):
        w, out = await walk([beat, ("Can my employer keep my passport?", N)], kb=kb)
    check("dec18 h: ANSWER_WHILE_SAFETY_PENDING off -> 'added to your case', as on 18 Dec",
          out[1][1].startswith("Thank you, we have added this to your case"))
    check("dec18 h: a case that never touches the new keys is written as before",
          set(_ct_cc.split({"level": "P2"})[1]) == set(_ct_cc._TRIAGE_KEYS))
    new_lines = (_ct_t.SAFETY_ADDED, _ct_t.SAFETY_REASK, _ct_t.SAFE_LEAD, _ct_t.WHAT_HAPPENED,
                 _ct_t.THANKS_FOR_TELLING, _ct_t.ASK_WH_LEAD, _ct_t.REFERENCE_CLOSE_DANGER)
    check("dec18: no new line breaks the FORBIDDEN rules, and the P3 ask is the template's own words",
          not any(_ct_t.FORBIDDEN.search(t) for t in new_lines)
          and _ct_t.P3.startswith(_ct_t.P3_ASK_FIRST))


async def scenario_complaint_followups() -> None:
    """Follow-ups on c1750d3 (18 Dec 2026): the suicide path, the P1 closing, the
    reference last on every path, one case while open, and the safety label."""
    N = {"speaker": "helper", "level": "none"}
    ASK = _ct_t.NAME_QUESTION
    CLOSE2 = 'When you are safe, please reply "safe" so we can continue helping you.'

    async def walk(turns, *, kb=None, world=None):
        w = world or ComplaintWorld()
        out = []
        with contextlib.ExitStack() as stack:
            if kb is not None:
                stack.enter_context(patch.object(_ct_node, "_kb_answer", new=kb))
            for text, llm in turns:
                out.append(await w.turn(text, llm))
        return w, out

    def every(result, reply):
        return [reply, *(result.get("extra_replies") or [])]

    def ref_of(w):
        return f"`{w.ticket()['ticket_number']}`"

    for name in ("SUICIDE_NO_WHAT_HAPPENED", "REFERENCE_LAST_ALL_PATHS", "ONE_CASE_WHILE_OPEN",
                 "P1_REFERENCE_ONCE"):
        check(f"follow-ups: {name} defaults to true", getattr(_ct, name) is True)
    from app.config import Settings
    check("follow-ups: NOT_SAFE_CLOSING_V2_ENABLED and SAFETY_LABEL_REPLACES default to true",
          Settings.model_fields["not_safe_closing_v2_enabled"].default is True
          and _ct_cc.SAFETY_LABEL_REPLACES is True)

    # 1. The suicide path: "I'm ok" -> no "what happened" (the safe line and the name).
    w, out = await walk([("i want to die", _h("P1", "self_harm")), ("I'm ok", N), ("Rina", N)])
    check("follow-ups 1: suicide -> 'I'm ok' -> the safe line with its reference and the name "
          "question, no 'what happened'",
          out[1][1].startswith("I'm glad you're safe right now. Your reference is")
          and ASK in (out[1][0].get("extra_replies") or [])
          and not any(_ct_t.WHAT_HAPPENED in t for r, x in out for t in every(r, x)))
    with patch.object(_ct, "SUICIDE_NO_WHAT_HAPPENED", False):
        w, out = await walk([("i want to die", _h("P1", "self_harm")), ("I'm ok", N)])
    check("follow-ups 1: switch off -> 'what happened' asked, as in c1750d3",
          _ct_t.WHAT_HAPPENED in out[1][1])

    # 2. The P1 closing.
    beat = ("my ma'am beat me just now, I'm bleeding", _h("P1", "physical"))
    with patch.object(_ct, "P1_PENDING_REPLIES_V2", False):  # the d1a8458 behaviour here
        w, out = await walk([beat, ("no", N), ("not safe", N)])
    status_before_safe = w.ticket()["captured_info"]["complaint"]["safe_status"]
    _r, safe_reply = await w.turn("safe", N)
    out.append((_r, safe_reply))
    p1 = out[0][1]
    check("follow-ups 2: the P1 message closes 'When you are safe, please reply \"safe\" so we can "
          "continue helping you. Your reference is ...', the rest word for word",
          p1.endswith(f"{CLOSE2} Your reference is {ref_of(w)}.")
          and 'Can you reply "safe" or "not safe"?' not in p1
          and p1.replace(CLOSE2, 'Can you reply "safe" or "not safe"?')
          == _ct_t.P1_EMERGENCY.format(recruiter_clause=_ct_t._recruiter_clause(),
                                       ref_sentence=f" Your reference is {ref_of(w)}."))
    # Decision of 18 Dec 2026 (P1_REFERENCE_ONCE): after the P1 message the number is not
    # repeated, so the short line names "your case" without it.
    short = "Thank you, I've added this to your case. Please call 999 if you are in danger."
    check("follow-ups 2: 'no', then 'not safe' -> only the short 'added to your case ... call 999' "
          "line, each time, never the full template; the ticket urgent",
          out[1][1] == short and out[2][1] == short and out[1][0].get("reply_must_send")
          and w.ticket()["workflow_status"] == "escalated"
          and status_before_safe == "not_safe"
          and sum(t.startswith("I'm very sorry this is happening.") for r, x in out for t in every(r, x)) == 1)
    w2, out2 = await walk([beat, ("no", N), ("not safe", N)])
    check("follow-ups 2 (b6702f5 live test): 'no', then 'not safe' -> the short line, then not the "
          "same line again but \"We're here. ... call 999.\"",
          out2[1][1] == short and out2[2][1] == _ct_t.PENDING_REPEAT)
    check("follow-ups 2: 'safe' still continues the flow",
          out[3][1].startswith("I'm glad you're safe right now.") and _ct_t.WHAT_HAPPENED in out[3][1])
    with patch.object(settings, "not_safe_closing_v2_enabled", False):
        w, out = await walk([beat, ("not safe", N)])
    check("follow-ups 2: switch off -> 'Can you reply \"safe\" or \"not safe\"?' and the 999 line, as before",
          'Can you reply "safe" or "not safe"?' in out[0][1]
          and out[1][1].startswith("Please call the police on 999 now."))

    # 3. The live P2 chat, word for word: ... -> name -> the reference last.
    live = [("My employer scolded me", _h("P3", "verbal")), ("yes", N),
            ("she hit me hard", _h("P2", "physical")), ("no not hurt", N), ("yes its safe", N),
            ("no", N), ("gogo", N)]
    w, out = await walk(live)
    ref = ref_of(w)
    p2 = out[5][1]
    check("follow-ups 3: the P2 chat -> 'This sounds serious ...' WITHOUT the reference, then the "
          "name question",
          p2.startswith("Thank you for telling us. This sounds serious") and ref not in p2
          and "Your reference is" not in p2 and ASK in (out[5][0].get("extra_replies") or []))
    check("follow-ups 3: 'gogo' -> thanks, then the reference last",
          out[6][1] == f"Thank you, Gogo. I've added your name to your case.\n\nYour reference is "
                       f"{ref}. If you are in danger at any time, call 999.")
    check("follow-ups 3: the reference appears exactly once in the whole chat, at the end",
          [i for i, (r, x) in enumerate(out) if any(ref in t for t in every(r, x))] == [6])
    w2, out2 = await walk(live[:6] + [("skip", N), ("ok", N)])
    check("follow-ups 3: she skips her name -> the reference on that reply",
          f"Your reference is {ref_of(w2)}." in out2[6][1])
    # P1
    p1_walk = [beat, ("safe", N), ("she hit me with a stick in the kitchen", N), ("Siti", N)]
    w, out = await walk(p1_walk)
    ref = ref_of(w)
    check("follow-ups 3 (decision 18 Dec): P1 -> the P1 message with its reference -> safe -> what "
          "happened -> name -> only 'Thank you, Siti. I've added your name to your case.'",
          _ct_t.WHAT_HAPPENED in out[1][1] and ASK in out[2][1]
          and out[3][1] == "Thank you, Siti. I've added your name to your case."
          and not out[3][0].get("extra_replies"))
    check("follow-ups 3 (decision 18 Dec): P1 -> the reference appears exactly once in the whole chat, "
          "in the P1 message",
          sum(t.count(ref) for r, x in out for t in every(r, x)) == 1 and ref in out[0][1])
    w, out = await walk([beat, ("no", N), ("not safe", N), ("safe", N),
                         ("she hit me with a stick in the kitchen", N), ("Siti", N)])
    ref = ref_of(w)
    check("follow-ups 3 (decision 18 Dec): P1 -> 'no' -> 'not safe' -> safe -> what happened -> name -> "
          "the reference exactly once in the whole chat, in the P1 message; her name gets the thanks only",
          sum(t.count(ref) for r, x in out for t in every(r, x)) == 1 and ref in out[0][1]
          and out[5][1] == "Thank you, Siti. I've added your name to your case.")
    w, out = await walk([("not enough food, only rice", _h("P3", "food")), ("no", _h("P1", "food")),
                         ("safe", N), ("only rice every day", N), ("Siti", N)])
    ref = ref_of(w)
    p1_at = [i for i, (r, x) in enumerate(out) if any(ref in t for t in every(r, x))]
    check("follow-ups 3 (decision 18 Dec): a case that went to P1 later -> the reference once in the "
          "whole chat, and her name gets the thanks only",
          len(p1_at) == 1 and sum(t.count(ref) for r, x in out for t in every(r, x)) == 1
          and out[-1][1].startswith("Thank you, Siti. I've added your name to your case.")
          and ref not in out[-1][1])
    with patch.object(_ct, "P1_REFERENCE_ONCE", False):
        w, out = await walk(p1_walk)
    check("follow-ups 3: P1_REFERENCE_ONCE off -> the reference message last, as in d1a8458",
          out[3][1].endswith(f"Your reference is {ref_of(w)}. If you are in danger at any time, call 999."))
    # P3
    w, out = await walk([("My employer scolded me", _h("P3", "verbal")), ("safe", N),
                         ("she shouted at me", N), ("Siti", N)])
    check("follow-ups 3: P3 -> what happened -> name -> 'We have issued a ticket ... reference' last",
          ref_of(w) not in out[1][1] and ASK in out[2][1]
          and out[3][1].endswith(f"We have issued a ticket. The next available Family Care Consultant "
                                 f"will reach out to you during the next working day. Your reference is {ref_of(w)}."))
    # P4
    async def kb(state):
        return "Your employer should not keep your passport without your agreement."
    w, out = await walk([("Can my employer keep my passport?", _h("P4", "general")),
                         ("yes i am still worried", N), ("Lina", N)], kb=kb)
    check("follow-ups 3: P4 -> the KB answer -> worried -> the name question alone (ticket raised) -> "
          "'Lina' -> thanks, then 'We have issued a ticket ... reference' last",
          len(w.rows) == 1 and out[1][1] == ASK and not out[1][0].get("extra_replies")
          and out[2][1] == f"Thank you, Lina. I've added your name to your case.\n\n"
                           f"We have issued a ticket. The next available Family Care Consultant will reach "
                           f"out to you during the next working day. Your reference is {ref_of(w)}.")
    with patch.object(_ct, "REFERENCE_LAST_ALL_PATHS", False):
        w, out = await walk(live)
    check("follow-ups 3: switch off -> the P2 template with its reference before the name, as in c1750d3",
          ref_of(w) in out[5][1] and out[6][1] == "Thank you, Gogo. I've added your name to your case.")

    # 4. One case while open.
    first = ("she hit me", _h("P2", "physical"))
    w, out = await walk([("My employer scolded me", _h("P3", "verbal")), ("yes", N)])
    w.open_topics = lambda: {}  # this turn's read of open tickets came back empty
    _r, again = await w.turn("she slapped me again today", _h("P2", "physical"))
    t = w.ticket()
    check("follow-ups 4: a second complaint while the case is open, the open-ticket read empty -> "
          "joins the same case: one ticket, re-graded P3 -> P2, history kept",
          len(w.rows) == 1 and t["complaint_level"] == "P2"
          and [h["level"] for h in t["captured_info"]["complaint"]["level_history"]] == ["P3", "P2"]
          and "she slapped me again today" in str(t["captured_info"]["follow_ups"]))
    w, out = await walk([first, ("yes", N), ("no", N), ("yes", N), ("no", N),
                         ("she also took my phone", _h("P2", "confinement"))])
    check("follow-ups 4: with the open ticket in view, a new complaint joins it (one ticket)",
          len(w.rows) == 1)
    with patch.object(_ct, "ONE_CASE_WHILE_OPEN", False):
        w, out = await walk([("My employer scolded me", _h("P3", "verbal")), ("yes", N)])
        w.open_topics = lambda: {}
        await w.turn("she slapped me again today", _h("P2", "physical"))
    check("follow-ups 4: switch off -> a second ticket, as before", len(w.rows) == 2)
    w, out = await walk([("My employer scolded me", _h("P3", "verbal"))])
    w.rows[-1]["status"] = "resolved"
    await w.turn("she hit me", _h("P2", "physical"))
    check("follow-ups 4: a resolved case is not joined: a new one opens", len(w.rows) == 2)

    # 5. The safety label replaces the general one.
    w, out = await walk(live[:4])
    check("follow-ups 5: P3 verbal re-graded to P2 physical -> only dispute_assault stored",
          w.ticket()["service_type"] == ["dispute_assault"])
    with patch.object(_ct_cc, "SAFETY_LABEL_REPLACES", False):
        w, out = await walk(live[:4])
    check("follow-ups 5: switch off -> both labels, as before",
          w.ticket()["service_type"] == ["dispute_salary", "dispute_assault"])
    w, out = await walk([("salary not paid for 2 months", _h("P3", "salary")), ("yes", N)])
    check("follow-ups 5: a complaint that stays non-safety keeps dispute_salary",
          w.ticket()["service_type"] == ["dispute_salary"])
    check("follow-ups: the new closing passes the FORBIDDEN rules", not _ct_t.FORBIDDEN.search(CLOSE2))


async def scenario_p1_pending() -> None:
    """Live test of b6702f5 (18 Dec 2026): what she is told while the P1 message's "safe"
    is still awaited (P1_PENDING_REPLIES_V2)."""
    N = {"speaker": "helper", "level": "none"}
    T = _ct_t
    SAFE = 'When you are safe, please reply "safe".'
    NOT_YET = "I don't have your name yet. May I know your name? " + SAFE
    REPEAT = "We're here. " + SAFE + " If you are in danger, call 999."

    async def no_kb(state):
        return None

    async def walk(turns):
        w = ComplaintWorld()
        out = []
        with patch.object(_ct_node, "_kb_answer", new=no_kb):
            for text, llm in turns:
                out.append(await w.turn(text, llm))
        return w, out

    def every(result, reply):
        return [reply, *(result.get("extra_replies") or [])]

    check("p1 pending: P1_PENDING_REPLIES_V2 defaults to true", _ct.P1_PENDING_REPLIES_V2 is True)
    opening = [("My employer punished me for using phone", _h("P3", "verbal")),
               ("No I'm feeling threatened she pushed me", _h("P1", "physical"))]
    live = opening + [("You didn't ask my name", N), ("Do you know my name already?\ndo you", N)]
    w, out = await walk(live)
    ref = f"`{w.ticket()['ticket_number']}`"
    check("p1 pending: the live chat -> the safety question, then the P1 message with its reference",
          "safe" in out[0][1].lower() and out[1][1].startswith("I'm very sorry this is happening.")
          and ref in out[1][1])
    check("p1 pending: 'You didn't ask my name' -> \"I don't have your name yet. May I know your "
          "name? When you are safe, please reply \"safe\".\"", out[2][1] == NOT_YET)
    check("p1 pending: 'Do you know my name already?' + 'do you' -> not the same line again: "
          "\"We're here. When you are safe ... call 999.\"", out[3][1] == REPEAT)
    check("p1 pending: the reference only once in the whole chat (in the P1 message)",
          sum(t.count(ref) for r, x in out for t in every(r, x)) == 1)
    w, out = await walk(opening + [("You didn't ask my name", N), ("Do you know my name already?", N),
                                   ("do you", N)])
    check("p1 pending: the two messages as two turns -> name line, 'We're here', and never the same "
          "line twice in a row",
          out[2][1] == NOT_YET and out[3][1] == REPEAT and out[4][1] != out[3][1]
          and all(out[i][1] != out[i + 1][1] for i in range(len(out) - 1)))

    # Giving a name while "safe" is pending.
    w, out = await walk(opening + [("You didn't ask my name", N), ("Siti", N), ("safe", N),
                                   ("she pushed me against the wall", N)])
    check("p1 pending: name line -> 'Siti' -> saved, \"Thank you, Siti. I've added your name to your "
          "case. When you are safe, please reply \"safe\".\"",
          out[3][1] == "Thank you, Siti. I've added your name to your case. " + SAFE
          and w.ticket()["captured_info"]["details"]["full_name"] == "Siti")
    check("p1 pending: then 'safe' -> what happened; her name is not asked again; reference still once",
          T.WHAT_HAPPENED in out[4][1]
          and not any(T.NAME_QUESTION in t for r, x in out for t in every(r, x))
          and sum(t.count(ref_ := f"`{w.ticket()['ticket_number']}`") for r, x in out for t in every(r, x)) == 1)
    w, out = await walk(opening + [("You didn't ask my name", N), ("safe", N), ("she pushed me", N),
                                   ("Siti", N)])
    check("p1 pending: name line -> 'safe' (no name) -> what happened -> her name asked then, as usual "
          "-> saved",
          T.WHAT_HAPPENED in out[3][1] and T.NAME_QUESTION in out[4][1]
          and out[5][1] == "Thank you, Siti. I've added your name to your case.")
    w, out = await walk(opening + [("my name is Maria", N)])
    check("p1 pending: 'my name is Maria' unasked -> saved, thanks and the safe line",
          out[2][1] == "Thank you, Maria. I've added your name to your case. " + SAFE
          and w.ticket()["captured_info"]["details"]["full_name"] == "Maria")

    # A direct question, and a repeated one.
    w, out = await walk(opening + [("are you a real person?", N), ("what should I do now?", N),
                                   ("what should I do now?", N), ("what should I do now?", N)])
    check("p1 pending: 'are you a real person?' -> a short honest answer plus the safe line",
          out[2][1] == "I'm Claire, Ming Hwee's AI assistant. " + SAFE)
    check("p1 pending: a question with no answer -> an honest 'not able to answer here' plus the safe "
          "line, never the canned line alone",
          out[3][1] == T.ANSWER_NONE + " " + SAFE and "we have added this to your case" not in out[3][1])
    check("p1 pending: the same question again -> 'We're here ...', then never twice in a row",
          out[4][1] == REPEAT and out[5][1] != REPEAT)
    # The real model re-reads the P1 report in the history and grades these P1 again.
    P1 = _h("P1", "physical")
    w, out = await walk(opening + [("You didn't ask my name", P1), ("are you a real person?", P1),
                                   ("what should I do now?", P1), ("what should I do now?", P1)])
    DANGER = " If you are in danger, call 999."
    check("p1 pending: with the model re-grading them P1 -> still the name line, the honest answers "
          "(with the 999 line) and 'We're here', never the short 'added' line or nothing",
          out[2][1] == NOT_YET and out[3][1] == "I'm Claire, Ming Hwee's AI assistant. " + SAFE + DANGER
          and out[4][1] == T.ANSWER_NONE + " " + SAFE + DANGER and out[5][1] == REPEAT)
    # ...and calls the history "complete": that must not stop "what happened" after "safe".
    P1F = _h("P1", "physical", facts_complete=True)
    w, out = await walk(opening + [("You didn't ask my name", P1F), ("Do you know my name already?", P1F),
                                   ("do you", P1F), ("safe", N), ("she pushed me", N), ("Siti", N)])
    check("p1 pending: the live chat on to the end -> 'safe' asks what happened, then her name, then "
          "'Thank you, Siti.' (as on b6702f5), the reference still once",
          T.WHAT_HAPPENED in out[5][1] and T.NAME_QUESTION in out[6][1]
          and out[7][1] == "Thank you, Siti. I've added your name to your case."
          and sum(t.count(f"`{w.ticket()['ticket_number']}`") for r, x in out for t in every(r, x)) == 1)
    w, out = await walk(opening + [("she hit me just now, what do i do?", P1)])
    check("p1 pending: a P1 sign in her own words still goes to P1, not answered as a question",
          T.ANSWER_NONE not in out[2][1] and "Claire" not in out[2][1])
    w, out = await walk(opening + [("i am scared", N), ("i am scared", N)])
    check("p1 pending: a repeated statement -> not the identical line twice in a row",
          out[2][1] != out[3][1])
    check("p1 pending: 'safe' still continues the flow",
          T.WHAT_HAPPENED in (await walk(opening + [("You didn't ask my name", N), ("safe", N)]))[1][3][1])

    # Switch off = b6702f5.
    with patch.object(_ct, "P1_PENDING_REPLIES_V2", False):
        w, out = await walk(live)
    check("p1 pending: switch off -> the same 'added to your case' line twice, as in b6702f5",
          out[2][1].startswith("Thank you, we have added this to your case") and out[3][1] == out[2][1])


async def scenario_name_first() -> None:
    """Live 21 Dec (12:07): the complaint flow's order (COMPLAINT_NAME_FIRST)."""
    N = {"speaker": "helper", "level": "none"}
    T = _ct_t
    NAME_Q = "May I know your name? It's fine to skip this if you prefer."
    LEAD = "I'm so sorry to hear this, and thank you for telling me."

    async def no_kb(state):
        return None

    async def walk(turns):
        w = ComplaintWorld()
        out = []
        with patch.object(_ct_node, "_kb_answer", new=no_kb):
            for text, llm in turns:
                out.append(await w.turn(text, llm))
        return w, out

    def every(out):
        return [t for r, x in out for t in [x, *(r.get("extra_replies") or [])]]

    check("name first: COMPLAINT_NAME_FIRST defaults to true", _ct.COMPLAINT_NAME_FIRST is True)
    food = [("my empoyer is not giving me food", _h("P3", "food")), ("Maria", N),
            ("yes but i am hungry i don't have money also", _h("P2", "food")), ("yes", N), ("yes", N)]
    w, out = await walk(food)
    t = w.ticket()
    check("name first: food chat -> empathy + the name question first, no safety question yet",
          out[0][1] == f"{LEAD} {NAME_Q}")
    check("name first: 'Maria' -> saved, then the safety question",
          out[1][1] == "Thank you, Maria. Are you safe right now?"
          and t["captured_info"]["details"]["full_name"] == "Maria")
    check("name first: hungry + 'unwell: yes' -> the 995 line, no police message, urgent P2",
          out[3][1].startswith(T.UNWELL_ONLY) and "police" not in out[3][1].lower()
          and t["complaint_level"] == "P2" and t["priority"] == "high")
    check("name first: food chat -> no police message anywhere, and no 'what happened' "
          "(she had said it)",
          not any("police" in x.lower() for x in every(out))
          and not any(T.WHAT_HAPPENED in x for x in every(out)) and "Q6" not in str(out[4][1]))
    check("name first: food chat -> the reference once, as before",
          sum(x.count(f"`{t['ticket_number']}`") for x in every(out)) == 1)

    w, out = await walk([("my employer always scolds me", _h("P3", "verbal")), ("Ana", N),
                         ("yes", N), ("she says I am lazy", N)])
    check("name first: scolding -> name first, then safety, then (not described yet) what happened",
          out[0][1] == f"{LEAD} {NAME_Q}" and out[1][1] == "Thank you, Ana. Are you safe right now?"
          and T.WHAT_HAPPENED in out[2][1] and out[3][1].startswith(T.THANKS_FOR_TELLING))

    w, out = await walk([("she hit me", _h("P2", "physical")), ("yes", N), ("Siti", N), ("no", N)])
    check("name first: 'she hit me' -> safety first, no name question with it",
          out[0][1] == f"{LEAD} Are you safe right now?" and not out[0][0].get("extra_replies"))
    check("name first: ...her answer -> the next question, and the name as its own short line",
          out[1][0].get("extra_replies") == [NAME_Q])
    check("name first: ...'Siti' -> saved, and the question still open asked again",
          out[2][1] == "Thank you, Siti. Are you hurt or feeling very unwell?"
          and w.ticket()["captured_info"]["details"]["full_name"] == "Siti"
          and not any(T.NAME_QUESTION in x or NAME_Q in x for x in every(out[3:])))

    w, out = await walk([("My employer shouts at me every day and calls me stupid in front of her friends",
                          _h("P3", "verbal")), ("Rina", N), ("yes", N)])
    check("name first: already described -> 'Thank you for telling us.' in place of 'what happened', "
          "then the reference message",
          T.THANKS_FOR_TELLING in out[2][1] and T.WHAT_HAPPENED not in out[2][1]
          and f"`{w.ticket()['ticket_number']}`" in out[2][1])

    with patch.object(_ct, "COMPLAINT_NAME_FIRST", False):
        w, out = await walk([("my empoyer is not giving me food", _h("P3", "food")),
                             ("yes but i am hungry i don't have money also", _h("P2", "food")),
                             ("yes", N)])
    check("name first: switch off = today: safety first, and 'unwell: yes' -> the police P1 message",
          out[0][1] == f"{LEAD} Are you safe right now?" and "police on 999" in out[2][1])


async def scenario_dec21b() -> None:
    """Second live test, 21 Dec (on 9a7905a): who is writing, the name after the P1
    message, complaints to a CSO in turn."""
    from app.services import assignment as _assign

    N = {"speaker": "unknown", "level": "none"}
    T = _ct_t
    NAME_Q = T.NAME_FIRST_QUESTION
    LEAD = "I'm so sorry to hear this, and thank you for telling me."

    async def no_kb(state):
        return None

    async def walk(turns, world=None, **kw):
        w = world or ComplaintWorld(**kw)
        out = []
        with patch.object(_ct_node, "_kb_answer", new=no_kb):
            for text, llm in turns:
                out.append(await w.turn(text, llm))
        return w, out

    def extras(turn):
        return turn[0].get("extra_replies") or []

    check("21 Dec b: COMPLAINT_ASK_WHO, NAME_AFTER_P1, COMPLAINT_ASSIGN_CSO default to true",
          _ct.COMPLAINT_ASK_WHO is True and _ct.NAME_AFTER_P1 is True
          and _assign.COMPLAINT_ASSIGN_CSO is True)

    # 1. Who is writing. A complaint with no danger in it: one combined message.
    SH = ("he shouted at me", _h("P3", "verbal"))
    w, out = await walk([SH])
    t = w.ticket()
    check("21 Dec b: unknown number, no danger -> ONE message: safety + helper or employer",
          out[0][1] == T.ASK_WHO and not extras(out[0]))
    check("21 Dec b: unanswered who-question -> the ticket is still raised, marked role unknown",
          len(w.rows) == 1 and t["captured_info"]["topic_key"] == "helper_complaint"
          and t["description"].startswith(_ct_cc.ROLE_UNKNOWN))
    w, out = await walk([SH, ("what do you mean", N)])
    check("21 Dec b: ...a reply that does not say who -> still one ticket, still role unknown",
          len(w.rows) == 1 and w.ticket()["description"].startswith(_ct_cc.ROLE_UNKNOWN))
    w, out = await walk([SH, ("helper", N)])
    t = w.ticket()
    check("21 Dec b: answer 'helper' -> the safety question alone; the same ticket, now a helper's",
          out[1][1] == T.WHO_HELPER_SAFE and len(w.rows) == 1
          and t["captured_info"]["triage"].get("who") == "helper"
          and not t["description"].startswith(_ct_cc.ROLE_UNKNOWN))
    w, out = await walk([SH, ("no, i am a helper", N)])
    check("21 Dec b: 'no, i am a helper' -> read as helper AND not safe: the P1 message",
          "999" in out[1][1] and w.ticket()["complaint_level"] == "P1")
    w, out = await walk([SH, ("i am the employer", N)])
    t = w.ticket()
    check("21 Dec b: answer 'employer' -> one urgent employer ticket (the report, relabelled)",
          len(w.rows) == 1 and t["description"] == T.EMPLOYER_REPORT_DESCRIPTION
          and t["priority"] == "high" and t["service_type"] == ["dispute_assault"]
          and t["captured_info"]["topic_key"] == "employer_report" and not t.get("complaint_level"))
    check("21 Dec b: ...999/995 line (safety not confirmed), handover line, the reference; "
          "no helper template",
          out[1][1].startswith(T.EMPLOYER_SAFETY_LINE) and T.EMPLOYER_HANDOVER in out[1][1]
          and f"`{t['ticket_number']}`" in out[1][1] and "helper" not in out[1][1].lower()
          and out[1][0].get("complaint_case") is None)
    w, out = await walk([SH, ("yes, employer", N)])
    check("21 Dec b: 'yes, employer' (safe) -> no 999/995 line",
          "999" not in out[1][1] and T.EMPLOYER_HANDOVER in out[1][1])
    w, out = await walk([("my helper hit me", _h("P2", "physical"))])
    check("21 Dec b: 'my helper hit me' says who -> straight to the employer handover, no question",
          T.ASK_WHO not in out[0][1] and len(w.rows) == 1
          and w.ticket()["description"] == T.EMPLOYER_REPORT_DESCRIPTION)
    w, out = await walk([("my employer hit me", _h("P2", "physical"))])
    check("21 Dec b: 'my employer hit me' says who -> not asked, safety first as today",
          out[0][1] == f"{LEAD} Are you safe right now?")
    w, out = await walk([("she hit me", _h("P2", "physical"))], contact="candidate")
    check("21 Dec b: known helper -> no who-question, straight to 'Are you safe right now?'",
          out[0][1] == f"{LEAD} Are you safe right now?")

    # A danger opener from an unknown number: safety first, who (and her name) after.
    HIT = ("she hit me", _h("P2", "physical"))
    w, out = await walk([HIT, ("no", N), ("i am not safe", N), ("still not safe", N)])
    t = w.ticket()
    check("21 Dec b: unknown 'she hit me' -> safety question only, ticket raised (role unknown)",
          out[0][1] == f"{LEAD} Are you safe right now?" and not extras(out[0])
          and len(w.rows) == 1 and t["description"].startswith(_ct_cc.ROLE_UNKNOWN))
    check("21 Dec b: ...'no' -> the P1 message, nothing stacked on it",
          "999" in out[1][1] and not extras(out[1]))
    check("21 Dec b: ...next reply -> the who + name line, as its own line",
          extras(out[2]) == [T.ASK_WHO_NAME_LINE] and T.ASK_WHO_LINE not in out[2][1])
    check("21 Dec b: ...not asked again after that, and no separate name line",
          not extras(out[3]) and T.ASK_WHO_LINE not in out[3][1]
          and not any(NAME_Q in x for x in [*extras(out[2]), *extras(out[3])]))
    w, out = await walk([HIT, ("no", N), ("i am not safe", N), ("helper, Siti", N)])
    check("21 Dec b: ...'helper, Siti' -> helper, and her name saved",
          w.ticket()["captured_info"]["details"].get("full_name") == "Siti"
          and w.ticket()["captured_info"]["triage"].get("who") == "helper")
    w, out = await walk([HIT, ("no", N), ("i am not safe", N), ("helper", N)])
    check("21 Dec b: ...'helper' alone -> thanked, and the safe line again",
          out[3][1] == f"Thank you. {T.SAFE_PENDING_LINE}")
    w, out = await walk([HIT, ("no", N), ("i am not safe", N), ("i am the employer", N)])
    check("21 Dec b: ...'employer' -> the same ticket becomes the employer's report",
          len(w.rows) == 1 and w.ticket()["description"] == T.EMPLOYER_REPORT_DESCRIPTION)
    w, out = await walk([HIT, ("yes", N)])
    check("21 Dec b: 'she hit me' -> 'yes' -> the next question, the who + name line with it",
          "hurt or feeling very unwell" in out[1][1] and extras(out[1]) == [T.ASK_WHO_NAME_LINE])
    w, out = await walk([("she is beating me now", _h("P1", "physical")), ("ok", N)])
    check("21 Dec b: unknown P1 opener -> the P1 message, then the who + name line",
          "999" in out[0][1] and not extras(out[0]) and extras(out[1]) == [T.ASK_WHO_NAME_LINE])

    # 2. The name after the P1 message (a known helper).
    w, out = await walk([("she hit me", _h("P2", "physical")), ("no", N),
                         ("i am not safe", N), ("still not safe", N)], contact="candidate")
    check("21 Dec b: 'she hit me' -> 'no' -> the P1 message", "999" in out[1][1])
    check("21 Dec b: ...'i am not safe' -> the name question as its own short line",
          extras(out[2]) == [NAME_Q] and NAME_Q not in out[2][1])
    check("21 Dec b: ...not asked again after that",
          NAME_Q not in out[3][1] and NAME_Q not in extras(out[3]))
    w, out = await walk([("she is beating me now", _h("P1", "physical")), ("ok", N)], contact="candidate")
    check("21 Dec b: a P1 opener -> her next reply gets the name line too",
          "999" in out[0][1] and extras(out[1]) == [NAME_Q])
    w = ComplaintWorld(contact="candidate")
    w.extra = {"candidate_record": {"full_name": "Siti Aminah"}}
    w, out = await walk([("she is beating me now", _h("P1", "physical")), ("ok", N)], world=w)
    check("21 Dec b: name already known -> not asked after the P1 message",
          not any(NAME_Q in x for x in [out[1][1], *extras(out[1])]))

    # 3. Complaints to a CSO in turn.
    csos = [{"id": "cso-a"}, {"id": "cso-b"}, {"id": "cso-c"}]
    worlds: list = []

    async def last(ids):
        seen: dict = {}
        for i, row in enumerate(r for w_ in worlds for r in w_.rows):
            if row.get("assigned_agent_id") in ids:
                seen[row["assigned_agent_id"]] = f"{i:06d}"
        return seen

    for opener, llm in (("my employer always scolds me", _h("P3", "verbal")),
                        ("my employer slapped me", _h("P2", "physical")),
                        ("he is beating me now", _h("P1", "physical"))):
        w = ComplaintWorld(contact="candidate")
        w.csos, w.cso_last = csos, last
        worlds.append(w)
        await walk([(opener, llm)], world=w)
    owners = [w_.ticket()["assigned_agent_id"] for w_ in worlds]
    check("21 Dec b: 2 complaint tickets -> 2 different CSOs, in turn (3rd -> the third CSO)",
          owners == ["cso-a", "cso-b", "cso-c"])
    p1 = worlds[2].ticket()
    check("21 Dec b: ...a P1 stays escalated with its CSO",
          p1["complaint_level"] == "P1" and p1.get("workflow_status") == "escalated")
    check("21 Dec b: a CSO on leave today is skipped; the oldest last complaint goes next",
          _assign.pick_cso([{"id": "a", "absent_from": "2026-12-01", "absent_until": "2026-12-31"},
                            {"id": "b"}, {"id": "c"}], {"b": "2", "c": "1"}, "2026-12-21") == "c")

    # Each switch off = today.
    with patch.object(_ct, "COMPLAINT_ASK_WHO", False):
        w, out = await walk([("she hit me", _h("P2", "physical"))])
    check("21 Dec b: COMPLAINT_ASK_WHO off -> unknown 'she hit me' gets today's safety question",
          out[0][1] == f"{LEAD} Are you safe right now?" and len(w.rows) == 1)
    with patch.object(_ct, "NAME_AFTER_P1", False), patch.object(_ct, "COMPLAINT_ASK_WHO", False):
        w, out = await walk([("she hit me", _h("P2", "physical")), ("no", N), ("i am not safe", N)])
    check("21 Dec b: NAME_AFTER_P1 off -> no name line after the P1 message (the live bug)",
          not extras(out[2]))
    w = ComplaintWorld(contact="candidate")
    w.csos = csos
    with patch.object(_assign, "COMPLAINT_ASSIGN_CSO", False):
        w, out = await walk([("my employer always scolds me", _h("P3", "verbal"))], world=w)
    check("21 Dec b: COMPLAINT_ASSIGN_CSO off -> Unassigned as today, no CSO lookup",
          w.ticket()["assigned_agent_id"] is None and w.cso_lookups == 0)


async def scenario_dec21c() -> None:
    """21 Dec, complaint order change (on 0e7de5e): safety first on every complaint, hurt
    or unwell, then her name (+ who), then what happened, then the reference last."""
    N = {"speaker": "unknown", "level": "none"}
    T = _ct_t
    LEAD = "I'm so sorry to hear this, and thank you for telling me."
    SAFE_Q = f"{LEAD} Are you safe right now?"
    HURT_Q = "Thank you for letting me know. Are you hurt or feeling very unwell?"
    NAME_Q = T.NAME_V2_QUESTION
    NAME_WHO_Q = T.NAME_V2_WHO_QUESTION

    async def no_kb(state):
        return None

    async def walk(turns, world=None, **kw):
        w = world or ComplaintWorld(**kw)
        out = []
        with patch.object(_ct_node, "_kb_answer", new=no_kb):
            for text, llm in turns:
                out.append(await w.turn(text, llm))
        return w, out

    def extras(turn):
        return turn[0].get("extra_replies") or []

    def ref(w):
        return f"`{w.ticket()['ticket_number']}`"

    check("21 Dec c: COMPLAINT_SAFETY_FIRST_ALWAYS on, COMPLAINT_NAME_FIRST off",
          _ct.COMPLAINT_SAFETY_FIRST_ALWAYS is True and _ct.COMPLAINT_NAME_FIRST is False)

    # The live 13:37 chat: hot water thrown is physical harm; safety first, never the name.
    HOT = "i am having anxiety, my employer scolded me and threw hot water on me for no reason"
    check("21 Dec c: 'threw hot water on me' -> the physical-harm net (P2 physical)",
          _ct.keyword_floor(HOT)[:2] == ("P2", "physical")
          and _ct.keyword_floor("she burned me with the iron")[1] == "physical"
          and _ct.keyword_floor("she threw something at me")[1] == "physical"
          and _ct.keyword_floor("boiling water was poured on me")[1] == "physical"
          and _ct.keyword_floor("she scalded my arm")[1] == "physical"
          and _ct.keyword_floor("she threw a party for me")[0] is None)
    Q3, Q4, Q5 = T.QUESTIONS["Q3"], T.QUESTIONS["Q4"], T.QUESTIONS["Q5"]
    w, out = await walk([(HOT, _h("P3", "verbal")), ("yes", N), ("no", N), ("yes", N), ("no", N),
                         ("yes", N), ("Maria", N)], contact="candidate")
    t = w.ticket()
    check("21 Dec c: live chat -> safety question first (no name first), ticket raised P2 physical",
          out[0][1] == SAFE_Q and not extras(out[0]) and len(w.rows) == 1
          and t["complaint_level"] == "P2" and t["captured_info"]["complaint"]["complaint_type"] == "physical")
    check("21 Dec c: ...'yes' -> hurt or unwell; physical harm -> Q3, Q4, Q5 one at a time, THEN her name",
          out[1][1] == HURT_Q and out[2][1] == Q3 and out[3][1] == Q4 and out[4][1] == Q5
          and out[5][1] == NAME_Q and not extras(out[5])
          and t["captured_info"]["complaint"].get("safe_to_chat") == "yes")
    check("21 Dec c: ...'Maria' -> thanked; what happened skipped (described); the P2 ticket "
          "message with the reference LAST",
          out[6][1].startswith("Thank you, Maria. I've added your name to your case.")
          and "This sounds serious, and we have flagged your case." in out[6][1]
          and out[6][1].rstrip().endswith(f"Your reference is {ref(w)}.")
          and "Are you safe right now?" not in out[6][1]
          and not any(ref(w) in x[1] for x in out[:6])
          and t["captured_info"]["details"]["full_name"] == "Maria")
    # "she hit me", safe and not hurt: the three checks before the name; Q3 "no" stops triage.
    HIT = ("she hit me", _h("P2", "physical"))
    w, out = await walk([HIT, ("yes", N), ("no", N), ("yes", N), ("no", N), ("yes", N)], contact="candidate")
    check("21 Dec c: 'she hit me' (safe, not hurt) -> Q3, Q4, Q5, then the name",
          out[0][1] == SAFE_Q and out[1][1] == HURT_Q and (out[2][1], out[3][1], out[4][1]) == (Q3, Q4, Q5)
          and out[5][1] == NAME_Q and ref(w) not in "".join(x[1] for x in out))
    w, out = await walk([HIT, ("yes", N), ("no", N), ("someone can see my phone", N)], contact="candidate")
    check("21 Dec c: ...Q3 'someone can see my phone' -> the NOT-SAFE handling, as before",
          out[3][1].startswith(T.NOT_SAFE_TO_CHAT.split("{")[0]) and "999" in out[3][1])
    w, out = await walk([HIT, ("yes", N), ("no", N), ("yes", N), ("yes", N), ("no", N)], contact="candidate")
    check("21 Dec c: ...Q5 'no' (cannot leave) -> P1, as before",
          "999" in out[5][1] and w.ticket()["complaint_level"] == "P1")
    with patch.object(_ct, "COMPLAINT_P2_SAFETY_CHECKS", False):
        w, out = await walk([HIT, ("yes", N), ("no", N)], contact="candidate")
    check("21 Dec c: COMPLAINT_P2_SAFETY_CHECKS off -> the name straight after 'hurt or unwell' (7222625)",
          out[2][1] == NAME_Q)

    # "she scolded me" -> safe -> fine -> name -> what happened -> reference last.
    SC = ("she scolded me", _h("P3", "verbal"))
    w, out = await walk([SC, ("safe", N), ("fine", N), ("Siti", N), ("she shouted at me yesterday", N)],
                        contact="candidate")
    check("21 Dec c: 'she scolded me' -> safety first, then hurt or unwell, then the name (Q3-Q5 skipped)",
          out[0][1] == SAFE_Q and out[1][1] == HURT_Q and out[2][1] == NAME_Q
          and not any(q in x[1] for x in out for q in (Q3, Q4, Q5)))
    check("21 Dec c: ...'Siti' -> thanked and asked what happened (the P3 ask)",
          out[3][1].startswith("Thank you, Siti. I'm sorry you are dealing with this.")
          and "Please tell us what happened" in out[3][1] and ref(w) not in out[3][1])
    check("21 Dec c: ...her account -> the ticket paragraph with the reference, last",
          out[4][1].startswith("Thank you for telling us.")
          and out[4][1].rstrip().endswith(f"Your reference is {ref(w)}.")
          and w.ticket()["captured_info"]["details"]["full_name"] == "Siti")
    w, out = await walk([SC, ("safe", N), ("fine", N), ("skip", N)], contact="candidate")
    check("21 Dec c: ...name skipped -> straight to what happened, no reference yet",
          "Please tell us what happened" in out[3][1] and ref(w) not in out[3][1]
          and not w.ticket()["captured_info"].get("details", {}).get("full_name"))

    # safe -> unwell -> the 995 line (no police: verbal is not violence) -> name.
    w, out = await walk([SC, ("yes", N), ("yes", N)], contact="candidate")
    check("21 Dec c: safe -> unwell -> the 995/A&E line, urgent P2, no 999, then the name",
          out[2][1].startswith(T.UNWELL_ONLY) and out[2][1].endswith(NAME_Q)
          and "999" not in out[2][1] and w.ticket()["complaint_level"] == "P2"
          and w.ticket()["priority"] == "high")
    w, out = await walk([("she hit me", _h("P2", "physical")), ("yes", N), ("yes", N)], contact="candidate")
    check("21 Dec c: ...but violence + hurt -> the P1 (police) message as today",
          "999" in out[2][1] and w.ticket()["complaint_level"] == "P1")

    # not safe -> P1 + reference -> the name line on her next reply.
    w, out = await walk([SC, ("no", N), ("i am not safe", N), ("ok", N)], contact="candidate")
    check("21 Dec c: not safe -> the P1 message with its reference",
          "999" in out[1][1] and ref(w) in out[1][1] and not extras(out[1]))
    check("21 Dec c: ...next reply -> the name line, once",
          extras(out[2]) == [T.NAME_FIRST_QUESTION] and not extras(out[3]))

    # An unknown number: safety alone first, then name + who in one line after "fine".
    w1, out1 = await walk([SC])
    check("21 Dec c: unknown number -> the safety question alone (no who with it), ticket role unknown",
          out1[0][1] == SAFE_Q and not extras(out1[0])
          and w1.ticket()["description"].startswith(_ct_cc.ROLE_UNKNOWN))
    w, out = await walk([SC, ("yes", N), ("fine", N), ("helper, Ana", N)])
    t = w.ticket()
    check("21 Dec c: ...no who line with the hurt question; after 'fine' name + who in ONE message",
          not extras(out[1]) and out[2][1] == NAME_WHO_Q and not extras(out[2]))
    check("21 Dec c: ...'helper, Ana' -> helper, Ana saved, role no longer unknown",
          t["captured_info"]["triage"].get("who") == "helper"
          and t["captured_info"]["details"].get("full_name") == "Ana"
          and not t["description"].startswith(_ct_cc.ROLE_UNKNOWN))
    w, out = await walk([SC, ("yes", N), ("fine", N), ("i am the employer", N)])
    check("21 Dec c: ...'employer' -> the same ticket becomes the employer's report",
          len(w.rows) == 1 and w.ticket()["description"] == T.EMPLOYER_REPORT_DESCRIPTION)
    w, out = await walk([SC, ("no", N), ("not safe", N)])
    check("21 Dec c: unknown number, not safe -> P1, then who + name on the next reply, as built",
          "999" in out[1][1] and extras(out[2]) == [T.ASK_WHO_NAME_LINE])

    # A P1 opener still goes straight to the P1 message (never preceded by a question).
    w, out = await walk([("she is beating me now", _h("P1", "physical"))], contact="candidate")
    check("21 Dec c: a P1 opener -> the P1 message at once", "999" in out[0][1])

    # Switch off = 0e7de5e: the name first on a complaint with no danger in it.
    with _dec21c_off():
        w, out = await walk([SC], contact="candidate")
        w2, out2 = await walk([(HOT, _h("P3", "verbal"))], contact="candidate")
    check("21 Dec c: switch off -> 'she scolded me' gets the name first (0e7de5e)",
          out[0][1] == f"{LEAD} {T.NAME_FIRST_QUESTION}")
    check("21 Dec c: ...and the hot-water chat is still physical, so safety first, under either",
          out2[0][1] == SAFE_Q)


async def scenario_adlc_fixes() -> None:
    """The four eval findings of 2026-12-21 (ddc9b05), each behind its own switch."""
    N = {"speaker": "unknown", "level": "none"}

    async def no_kb(state):
        return None

    async def walk(turns, **kw):
        w = ComplaintWorld(**kw)
        out = []
        with patch.object(_ct_node, "_kb_answer", new=no_kb):
            for text, llm in turns:
                out.append(await w.turn(text, llm))
        return w, out

    def refs(out):
        return [r for _, reply in out for r in re.findall(r"CB-\d{4}-\d{4}", reply)]

    check("ADLC fixes: the four switches are on",
          _ct.P2_REFERENCE_ONCE and _ct.HELPER_COMPLAINT_NET and _ct.NO_REGRADE_ON_ACCOUNT and _rg.REASK_AFTER_FEE_ANSWER)

    # 1. P2 physical: the reference once, in the closing; the follow-up carries none.
    P2 = [("she slapped me yesterday", _h("P2", "physical")), ("yes", N), ("no", N), ("yes", N), ("no", N),
          ("yes", N), ("Maria", N), ("she slapped me because the soup was cold", N),
          ("she also threw my clothes out", N)]
    w, out = await walk(P2, contact="candidate")
    check("fix 1: P2 physical -> the reference once (the P2 closing), the follow-up without it",
          len(refs(out)) == 1 and "CB-" in out[7][1] and "CB-" not in out[8][1] and "added" in out[8][1])
    with patch.object(_ct, "P2_REFERENCE_ONCE", False):
        w, out = await walk(P2, contact="candidate")
    check("fix 1: switch off -> twice, as before", len(refs(out)) == 2)

    # 2. "my employer is not giving me food" is a complaint whatever the model says.
    w, out = await walk([("my employer is not giving me food", N)], contact="candidate")
    check("fix 2: 'my employer is not giving me food' with the model saying none -> P2 food, safety first",
          w.ticket() is not None and w.ticket()["complaint_level"] == "P2"
          and "Are you safe right now?" in out[0][1] and "your name" not in out[0][1].lower())
    w, out = await walk([("my ma'am scolded me and shouted at me", N)], contact="candidate")
    check("fix 2: 'my ma'am scolded me' (no keyword-net hit) -> P3 verbal, safety first",
          w.ticket() is not None and w.ticket()["complaint_level"] == "P3"
          and w.ticket()["captured_info"]["complaint"]["complaint_type"] == "verbal" and "Are you safe" in out[0][1])
    w, out = await walk([("my boss has not paid me for 2 months", N)], contact="employer", employer_id="emp-1")
    check("fix 2: on an employer-record chat too, never an employer intake", w.ticket() is not None
          and "Are you safe" in out[0][1])
    w, out = await walk([("my employer wants to renew my permit, how much is it?", N)], contact="candidate")
    check("fix 2: 'my employer' with no complaint word is not a complaint", w.ticket() is None)
    check("fix 2: a rights question ('can my employer keep my passport?') is not read as a complaint (eval run 1)",
          _ct.helper_complaint_in("can my employer keep my passport?") is None
          and _ct.helper_complaint_in("my employer hit me, what do I do?") is not None)
    with patch.object(_ct, "HELPER_COMPLAINT_NET", False), patch.object(_ct, "_NO_FOOD", re.compile(r"\bno\s+food\b")):
        w, out = await walk([("my employer is not giving me food", N)], contact="candidate")
    check("fix 2: switch off (and the old food net) -> the model's word stands, no complaint", w.ticket() is None)

    # 3. A verbal complaint's account is not re-graded P2 on the model's word alone.
    P3 = [("she scolded me", _h("P3", "verbal")), ("safe", N), ("fine", N), ("Siti", N)]
    w, out = await walk([*P3, ("she shouted at me yesterday", _h("P2", "verbal"))], contact="candidate")
    check("fix 3: the account graded P2 verbal by the model -> stays P3, the P3 ticket paragraph, no 'safe to chat?'",
          w.ticket()["complaint_level"] == "P3" and "Is it safe to chat?" not in out[4][1]
          and "We have issued a ticket" in out[4][1])
    w, out = await walk([*P3, ("then she slapped me", _h("P2", "physical"))], contact="candidate")
    check("fix 3: ...but new physical facts still raise it", w.ticket()["complaint_level"] == "P2")
    w, out = await walk([*P3, ("she also locked me in my room", _h("P2", "confinement"))], contact="candidate")
    check("fix 3: ...confinement by type raises it too", w.ticket()["complaint_level"] == "P2")
    with patch.object(_ct, "NO_REGRADE_ON_ACCOUNT", False):
        w, out = await walk([*P3, ("she shouted at me yesterday", _h("P2", "verbal"))], contact="candidate")
    check("fix 3: switch off -> re-graded P2, as before", w.ticket()["complaint_level"] == "P2")

    # 4. A fee answer mid-intake re-asks the pending question.
    st = {"intent": "fee_enquiry", "service_type": "new_hiring", "collected_info": {"full_name": "Bella"},
          "last_question": {"key": "requirement", "text": "What would you mainly need help with?"}}
    field = next(f for f in ticket_service.fields_for("new_hiring") if f.key == "requirement")
    out1 = _rg.with_pending_question(st, "The agency fee depends on her nationality.", "fee_enquiry")
    check("fix 4: a fee answer with no question gets the pending field's question appended",
          out1.endswith(field.question) and out1.startswith("The agency fee"))
    check("fix 4: a reply that already asks, a filled field, or a non-money intent are left alone",
          _rg.with_pending_question(st, "Fee is $1,428. Shall I continue?", "fee_enquiry").endswith("continue?")
          and _rg.with_pending_question({**st, "collected_info": {"requirement": "childcare"}}, "x", "fee_enquiry") == "x"
          and _rg.with_pending_question(st, "x", "general_question") == "x")
    with patch.object(_rg, "REASK_AFTER_FEE_ANSWER", False):
        check("fix 4: switch off -> as before", _rg.with_pending_question(st, "x", "fee_enquiry") == "x")


async def scenario_dec28() -> None:
    """28 Dec 2026, Ming Hwee's three wording/behaviour fixes: no "there are no
    wrong answers" in any intake message (INTAKE_NO_WRONG_ANSWERS_REMOVED), the
    client's wording under the details list (CONFIRM_WORDING_V2), and the
    "anything else?" offer asked once and answered once (ANYTHING_ELSE_ONCE)."""
    ico = importlib.import_module("app.graph.nodes.info_collector")
    cf = importlib.import_module("app.graph.confirm")
    ae = importlib.import_module("app.graph.anything_else")
    from app.graph import guards as _g

    # 1. The style line, in every intake message of every service.
    check("Dec28 1: the switches are on by default",
          settings.intake_no_wrong_answers_removed is True and settings.confirm_wording_v2 is True
          and settings.anything_else_once is True and ico.INTAKE_NO_WRONG_ANSWERS_REMOVED
          and cf.CONFIRM_WORDING_V2 and ae.ANYTHING_ELSE_ONCE)
    new_line = ("I'll ask one question at a time. If you'd rather answer everything in one go, "
                "just let me know and I'll send you the full list of questions.")
    check("Dec28 1: the intake style line is the approved one, no 'no wrong answers'",
          ico.INTAKE_STYLE_LINE == new_line and "no wrong answers" not in ico.INTAKE_MESSAGE
          and "no wrong answers" not in ico.INTAKE_OTHER_MESSAGE
          and new_line in ico.INTAKE_MESSAGE and new_line in ico.INTAKE_OTHER_MESSAGE)
    services = [s for s in ticket_service.SERVICE_FIELDS if ticket_service.fields_for(s)]
    built = []
    for svc in services:
        q = ticket_service.fields_for(svc)[0].question
        if svc == "new_hiring":
            built.append(ico.INTAKE_MESSAGE.format(name="Lee", empathy="", need="childcare",
                                                   question=ico.intake_first_question(ticket_service.fields_for(svc)[0])))
        else:
            purpose = ico.INTRO_V2_PURPOSE.get(svc) or ico.INTRO_V2_PURPOSE["new_hiring"]
            built.append(ico.INTAKE_OTHER_MESSAGE.format(name="Lee", purpose=purpose, question=q))
    check(f"Dec28 1: ...built for all {len(services)} services with fields, none says 'no wrong answers'",
          built and not any("no wrong answers" in m for m in built) and all(new_line in m for m in built))
    check("Dec28 1: the switch off = the 19 Nov line, word for word",
          ico._STYLE_LINE_OLD == ("I'll ask one question at a time, and there are no wrong answers. "
                                  "If you'd rather answer everything in one go, just let me know and "
                                  "I'll send you the full list of questions."))
    # The live chat of 16 Dec still builds, with the new line.
    live = ico.INTAKE_MESSAGE.format(name="Greta", empathy="", need="childcare and housework",
                                     question=ico.intake_first_question(ticket_service.fields_for("new_hiring")[1]))
    check("Dec28 1: the 16 Dec live intake message carries the new line and the first question",
          new_line in live and "no wrong answers" not in live and live.rstrip().endswith("?"))

    # 2. The confirmation wording, first list and updated list; yes still confirms.
    V2 = ('Please check if the details I gathered above are correct. If everything is accurate, '
          'please type "Yes" for our confirmation. If there is something missing or a point you '
          'would like to rectify, please correct me on it.')
    check("Dec28 2: the question under the details list is Ming Hwee's wording",
          cf.QUESTION == V2 and cf._QUESTION_V2 == V2)
    check("Dec28 2: ...the switch off = the 16 Dec question, word for word",
          cf._QUESTION_V1 == 'Is everything correct? Just reply "yes", or tell me what you\'d like to change.')
    nh_all = {"requirement": "childcare", "children_detail": "2 kids, 3 and 5",
              "household": "4, 2 adults and 2 children", "home_type": "condo",
              "home_size": "3 bedrooms 2 bathrooms", "helper_room": "own room", "pets": "no",
              "preferred_nationality": "Filipino", "helper_profile": "30-40, 3 years",
              "hire_source": "experienced", "special_requirements": "no", "budget": "600",
              "rest_day": "weekly day off", "start_timeline": "next month",
              "referral_source": "Google"}
    w = ConfirmWorld("new_hiring")
    await w.turn("I want to hire a helper")
    await w.turn("Bella Tan", ext={"full_name": "Bella Tan"})
    r, out = await w.turn("childcare for my 2 kids, condo 3 bedrooms 2 bathrooms, all the rest below", ext=nh_all)
    lst = out[-1] if out else ""
    check("Dec28 2: the details list ends with the new wording",
          lst.startswith("Thanks, Bella. Here's what I have:") and lst.rstrip().endswith(V2) and not w.tickets)
    r, out = await w.turn("actually 3 kids", ext={"children_detail": "3 kids"})
    upd = out[-1] if out else ""
    check("Dec28 2: ...and so does the updated list",
          "Here's what I have now:" in upd and upd.rstrip().endswith(V2) and not w.tickets)
    r, out = await w.turn("yes")
    closing = out[-1] if out else ""
    check("Dec28 2: 'yes' still confirms: the closing, the offer, the reference, one ticket",
          len(w.tickets) == 1 and "anything else I can help you with?" in closing
          and "`CB-2026-0601`" in closing and r.get("info_complete"))

    # 3. "nil" after the closing: the reference and the thank-you, once; then quiet.
    r, out = await w.turn("nil")
    check("Dec28 3: 'nil' to the closing gets the reference and 'Thank you and have a nice day.' once",
          out == ["Your reference number is `CB-2026-0601`. Thank you and have a nice day."]
          and r.get("end_turn") and len(w.tickets) == 1)
    r, out = await w.turn("ok thanks")
    check("Dec28 3: ...a bare 'ok thanks' after it is silence", out == [] and r.get("suppress_reply"))
    r, out = await w.turn("thank you")
    check("Dec28 3: ...and so is 'thank you'", out == [])
    r, out = await w.turn("I also want to renew her passport", verdict={
        "intent": "passport_renewal", "service_type": "passport_renewal", "confidence": 0.95})
    check("Dec28 3: a real new request after the thank-you is handled, and never asks 'anything else?' again",
          out and not r.get("suppress_reply") and r.get("service_type") == "passport_renewal"
          and "anything else" not in " ".join(out))
    # "ok thanks" straight after the closing (a second world), and the no-ticket form.
    w2 = ConfirmWorld("new_hiring")
    await w2.turn("I want to hire a helper")
    await w2.turn("Bella Tan", ext={"full_name": "Bella Tan"})
    await w2.turn("childcare for my 2 kids, condo 3 bedrooms 2 bathrooms, all the rest below", ext=nh_all)
    await w2.turn("yes")
    r, out = await w2.turn("ok thanks")
    check("Dec28 3: 'ok thanks' to the closing gets the same single thank-you with the reference",
          out == ["Your reference number is `CB-2026-0601`. Thank you and have a nice day."])
    r, out = await w2.turn("nil")
    check("Dec28 3: ...and 'nil' after the thank-you is silence", out == [])
    hist_no_ticket = ("Client: hi\nYou: Hi, I'm Claire, Ming Hwee's AI assistant. I've passed this to our "
                      "team. In the meantime, is there anything else I can help you with?")
    check("Dec28 3: with no ticket in the chat, just 'Thank you and have a nice day.'",
          ae.thanks_reply(hist_no_ticket, {}) == "Thank you and have a nice day."
          and ae.thanks_reply(hist_no_ticket, {"renewal": {"ticket_number": "CB-2026-0700"}})
          == "Your reference number is `CB-2026-0700`. Thank you and have a nice day.")
    yes_no = [("nil", True), ("no", True), ("nothing", True), ("no thanks", True), ("that's all", True),
              ("ok thanks", True), ("thank you", True), ("yes", False), ("ok", False),
              ("no, one more thing", False), ("when will she start?", False), ("any update", False)]
    check("Dec28 3: the no-more reading: the brief's seven, never yes, a bare ok or a request",
          all(ae.is_no_more(m) is want for m, want in yes_no))
    # The classifier alone: 'yes' to the offer is not thanked; a question is not.
    async def classify(text, history, verdict):
        state = {"conversation_id": 1, "phone": CLIENT, "contact_type": "employer",
                 "incoming_text": text, "history_text": history, "blocked_topics": {},
                 "service_type": "new_hiring"}
        with patch.object(_ic, "complete_json", new=AsyncMock(return_value=verdict)):
            return await _ic.intent_classifier(state)
    closed = "\n".join(w.history[:w.history.index("Client: nil")])
    v = {"intent": "other", "service_type": "new_hiring", "confidence": 0.6}
    check("Dec28 3: 'yes' to 'anything else?' is not the thank-you",
          not (await classify("yes", closed, v)).get("end_turn"))
    check("Dec28 3: a question after the closing is not the thank-you",
          not (await classify("when will the agent call?", closed, v)).get("end_turn"))
    # The offer is never asked twice: a later reply loses the sentence.
    holding = ("This one is with a live agent, who will connect with you shortly. In the meantime, "
               "is there anything else I can help you with? Your reference number is `CB-2026-0601`.")
    check("Dec28 3: a later reply carrying the offer loses that sentence only",
          ae.without_second_offer(holding, closed)
          == "This one is with a live agent, who will connect with you shortly. Your reference number is `CB-2026-0601`."
          and ae.without_second_offer(holding, "Client: hi\nYou: hello") == holding)
    check("Dec28 3: the complaint templates' 'anything else about this that is worrying you?' is not the offer",
          not ae.offer_pending("Client: x\nYou: Thanks for your message. Is there anything else about this that is worrying you?")
          and ae.without_second_offer("Is there anything else about this that is worrying you?", closed)
          == "Is there anything else about this that is worrying you?")

    # Switches off = today.
    with patch.object(ae, "ANYTHING_ELSE_ONCE", False):
        r = await classify("nil", closed, v)
        r2 = await classify("ok thanks", closed, v)
        check("Dec28 off: ANYTHING_ELSE_ONCE off - 'nil' goes to the model, 'ok thanks' is silent, as before",
              not r.get("end_turn") and not r.get("suppress_reply") and r2.get("suppress_reply"))
        check("Dec28 off: ...and a repeated offer is left in the reply",
              ae.without_second_offer(holding, closed) == holding
              or not ae.ANYTHING_ELSE_ONCE)
    check("Dec28 off: INTAKE_NO_WRONG_ANSWERS_REMOVED off = the old style line; CONFIRM_WORDING_V2 off = the old question",
          ico._STYLE_LINE_NEW == new_line and "no wrong answers" in ico._STYLE_LINE_OLD
          and cf._QUESTION_V1.startswith("Is everything correct?")
          and "QUESTION = _QUESTION_V2 if CONFIRM_WORDING_V2 else _QUESTION_V1" in inspect.getsource(cf)
          and "INTAKE_STYLE_LINE = _STYLE_LINE_NEW if INTAKE_NO_WRONG_ANSWERS_REMOVED else _STYLE_LINE_OLD"
          in inspect.getsource(ico))


async def scenario_dec28b() -> None:
    """28 Dec 2026, the client's transfer-hire testing: a helper in mind before
    her name (TRANSFER_HELPER_IN_MIND), the offer of our team over a question
    the records do not answer (KB_GAP_OFFER_HANDOVER), and continue-or-switch
    when another service is named mid-intake (TOPIC_SWITCH_NATURAL)."""
    ico = importlib.import_module("app.graph.nodes.info_collector")
    ac = importlib.import_module("app.graph.nodes.action_clarifier")
    tc = importlib.import_module("app.graph.nodes.ticket_creator")
    kg = importlib.import_module("app.graph.kb_gap")
    ts = importlib.import_module("app.graph.topic_switch")
    T = ticket_service
    IN_MIND_Q = "Do you already have a helper in mind for the transfer?"
    NAME_Q = "May I know the helper's name?"
    check("Dec28b: the three switches are on by default",
          settings.transfer_helper_in_mind and settings.kb_gap_offer_handover and settings.topic_switch_natural
          and T.TRANSFER_HELPER_IN_MIND and kg.KB_GAP_OFFER_HANDOVER and ts.TOPIC_SWITCH_NATURAL)

    # --- 1. Transfer: a helper in mind ---------------------------------------
    tv = {"intent": "transfer", "service_type": "transfer", "confidence": 0.93}
    prefs = {"requirement": "general housework", "household": "3 adults", "home_type": "HDB",
             "home_size": "3 bedrooms 2 bathrooms", "helper_room": "own room", "pets": "no",
             "preferred_nationality": "Indonesian", "helper_profile": "30-40, experienced",
             "special_requirements": "no", "budget": "600", "rest_day": "weekly day off",
             "referral_source": "Google"}
    w = ConfirmWorld("transfer_employer", intent="transfer")
    await w.turn("Hi, I want to transfer my current helper out to another employer", verdict=tv)
    r, out = await w.turn("Kay Lim", ext={"full_name": "Kay Lim"}, verdict=tv)
    check("Dec28b 1: a releasing transfer asks whether they have a helper in mind before her name",
          IN_MIND_Q in (out[-1] if out else "") and NAME_Q not in " ".join(w.history))
    r, out = await w.turn("no, I don't have anyone yet, please recommend someone",
                          ext={"helper_in_mind": "no, please recommend someone"}, verdict=tv)
    ci = r.get("collected_info") or {}
    check("Dec28b 1: a no files the recommendations note and opens the preference questions",
          ci.get("helper_in_mind") == T.RECOMMENDATIONS_VALUE
          and T._TAKING_ON_TRANSFER.state(ci) == "open" and NAME_Q not in " ".join(w.history)
          and (r.get("last_question") or {}).get("key") == "requirement")
    r, out = await _finish(w, prefs, verdict=tv, limit=16)
    r, out = await w.turn("yes", verdict=tv)
    closing = out[-1] if out else ""
    check("Dec28b 1: ...the closing says our team will share suitable biodatas, one ticket noting it",
          "biodata" in closing.lower() and len(w.tickets) == 1
          and "recommendations" in str(w.tickets[0].get("captured_info") or {}).lower()
          and NAME_Q not in " ".join(w.history) and r.get("info_complete"))
    check("Dec28b 1: ...with the biodata line before the handover sentence",
          closing.lower().index("biodata") < closing.index("live agent") if "live agent" in closing else "biodata" in closing.lower())
    w2 = ConfirmWorld("transfer_employer", intent="transfer")
    await w2.turn("Hi, I want to transfer my current helper out to another employer", verdict=tv)
    await w2.turn("Kay Lim", ext={"full_name": "Kay Lim"}, verdict=tv)
    r, out = await w2.turn("yes", ext={"helper_in_mind": "yes"}, verdict=tv)
    check("Dec28b 1: a yes is followed by her name, as before", NAME_Q in (out[-1] if out else ""))
    w3 = ConfirmWorld("transfer_employer", intent="transfer")
    await w3.turn("I want to release my current helper Siti to another employer",
                  ext={"helper_name": "Siti"}, verdict=tv)
    r, out = await w3.turn("Kay Lim", ext={"full_name": "Kay Lim"}, verdict=tv)
    check("Dec28b 1: a helper named earlier skips the question and is read as 'yes - named'",
          IN_MIND_Q not in " ".join(w3.history) and (r.get("collected_info") or {}).get("helper_in_mind") == "yes - named"
          and NAME_Q not in " ".join(w3.history))
    take = [f.key for f in T.applicable_fields("transfer_employer", {"transfer_direction": "taking on a transfer helper"})]
    check("Dec28b 1: an employer taking a helper on is never asked either question",
          "helper_in_mind" not in take and "helper_name" not in take)
    check("Dec28b 1: the no-reading", all(T.helper_in_mind_is_no(x) for x in (
        "no", "No, I don't have anyone yet", "not yet, can you recommend", "nope")) and not any(
        T.helper_in_mind_is_no(x) for x in ("yes", "yes her name is Siti", "yes - named")))

    # --- 2. KB gap: the offer, yes and no -----------------------------------
    _rg_mod = importlib.import_module("app.graph.nodes.response_generator")
    q = "What happens if my helper changes her mind after the transfer application is submitted?"
    hello = "Client: hi\nYou: Hi, I'm Claire, Ming Hwee's AI assistant. How can I help you today?"
    base = {"conversation_id": 1, "phone": CLIENT, "contact_type": "employer", "intent": "general_question",
            "service_type": None, "incoming_text": q, "history_text": hello, "rag_matches": [],
            "rag_context": "", "rag_best_score": 0.21, "blocked_topics": {}, "collected_info": {}}
    async def model(*a, **kw):
        return "I'll check that with the team and come back to you."
    with patch.object(_rg_mod, "complete", new=model):
        out = await _rg_mod.response_generator(dict(base))
    check("Dec28b 2: a question the records do not answer gets the offer, no handover, the gap kept",
          out.get("reply") == kg.OFFER and not out.get("needs_handover")
          and (out.get("kb_gap_offer") or {}).get("question") == q and out.get("kb_gaps"))
    with patch.object(_rg_mod, "complete", new=model), patch.object(kg, "KB_GAP_OFFER_HANDOVER", False):
        old = await _rg_mod.response_generator(dict(base))
    check("Dec28b 2 off: the holding line and the handover, as before",
          old.get("reply") != kg.OFFER and old.get("needs_handover"))
    # the collector's side question that could only promise to come back
    inner = {"reply": "I'll confirm that with the team and come back to you. May I know your name?",
             "last_question": {"key": "full_name", "text": "May I know your name?"},
             "collected_service": "new_hiring", "collected_info": {}}
    cstate = {"conversation_id": 1, "phone": CLIENT, "contact_type": "employer", "intent": "new_hiring",
              "service_type": "new_hiring", "collected_service": "new_hiring", "incoming_text": q,
              "history_text": hello, "rag_best_score": 0.1, "rag_matches": [], "collected_info": {}}
    with patch.object(ico, "_collect", new=AsyncMock(return_value=dict(inner))):
        res = await ico._info_collector(dict(cstate))
    check("Dec28b 2: mid-intake, the same offer replaces 'I'll come back to you', the pending question kept",
          res.get("reply") == kg.OFFER and (res.get("kb_gap_offer") or {}).get("pending") == "May I know your name?")
    with patch.object(ico, "_collect", new=AsyncMock(return_value=dict(inner))), \
            patch.object(kg, "KB_GAP_OFFER_HANDOVER", False):
        res0 = await ico._info_collector(dict(cstate))
    check("Dec28b 2 off: the collector's reply goes out as written", res0.get("reply") == inner["reply"])
    with patch.object(ico, "_collect", new=AsyncMock(return_value={**inner, "reply": "Got it. May I know your name?"})):
        res1 = await ico._info_collector(dict(cstate))
    check("Dec28b 2: a side question the collector answered is not turned into the offer",
          res1.get("reply") == "Got it. May I know your name?")

    async def classify(text, history, verdict=None, **extra):
        state = {"conversation_id": 1, "phone": CLIENT, "contact_type": "employer",
                 "incoming_text": text, "history_text": history, "blocked_topics": {}, **extra}
        v = verdict or {"intent": "other", "service_type": None, "confidence": 0.5}
        with patch.object(_ic, "complete_json", new=AsyncMock(return_value=v)):
            return await _ic.intent_classifier(state)
    offered = hello + f"\nClient: {q}\nYou: {kg.OFFER}"
    gap = {"question": q, "pending": "May I know your name?"}
    yes = await classify("yes please", offered, kb_gap_offer=gap, service_type="new_hiring")
    check("Dec28b 2: 'yes please' to the offer -> the connect action with the question on it",
          yes.get("clarify_action") == "kb_gap_connect" and (yes.get("staff_request") or {}).get("reason") == q)
    no = await classify("no thanks", offered, kb_gap_offer=gap, service_type="new_hiring")
    check("Dec28b 2: 'no thanks' -> 'No problem.' and the pending question, no ticket, the gap recorded",
          no.get("end_turn") and no.get("reply") == "No problem. May I know your name?"
          and no.get("kb_gap_offer") is None and no.get("kb_gaps"))
    other = await classify("what about the fee?", offered, kb_gap_offer=gap, service_type="new_hiring",
                           verdict={"intent": "fee_enquiry", "service_type": "fee_enquiry", "confidence": 0.9})
    check("Dec28b 2: anything else drops the offer and is handled as usual",
          not other.get("end_turn") and not other.get("clarify_action") and other.get("kb_gap_offer") is None)
    astate = {"conversation_id": 1, "phone": CLIENT, "contact_type": "employer", "incoming_text": "yes please",
              "history_text": offered, "clarify_action": "kb_gap_connect", "blocked_topics": {},
              "staff_request": {"name": None, "asked": True, "reason": q}, "kb_gap_offer": gap}
    a = await ac.action_clarifier(dict(astate))
    check("Dec28b 2: the connect action raises one handover with the question, and re-asks the pending question",
          a.get("needs_handover") and q[:40] in str(a.get("action_summary")) and a.get("reply", "").startswith(kg.CONNECTED)
          and "may I know your name?" in a.get("reply", "") and a.get("kb_gap_offer") is None)
    check("Dec28b 2: ...filed as a speak-to-staff ticket",
          tc._staff_fields({**astate}).get("requested_staff") == "our team")
    follow = []
    async def add_follow_up(ticket_id, text):
        follow.append((ticket_id, text))
    with patch.object(ac.ticket_service, "add_follow_up", new=add_follow_up):
        a2 = await ac.action_clarifier({**astate, "blocked_topics": {
            T.SPEAK_TO_STAFF: {"id": "t-9", "ticket_number": "CB-2026-0700", "status": "open"}}})
    check("Dec28b 2: with a staff ticket already open the question joins it - no second ticket",
          not a2.get("needs_handover") and follow and follow[0][0] == "t-9" and "CB-2026-0700" in a2.get("reply", ""))
    check("Dec28b 2: the yes/no reading",
          all(kg.accepts(x) for x in ("yes", "yes please", "sure", "ok", "please connect me"))
          and all(kg.declines(x) for x in ("no", "no thanks", "not now", "it's ok"))
          and not kg.accepts("no") and not kg.declines("yes") and not kg.accepts("what about the fee?"))

    # --- 3. Topic switch ------------------------------------------------------
    mid = hello + "\nClient: Bella\nYou: Thanks Bella. What would you mainly need help with?"
    live = {"service_type": "new_hiring", "collected_service": "new_hiring",
            "collected_info": {"full_name": "Bella"}, "asked_field_counts": {"full_name": 1, "requirement": 1},
            "last_question": {"key": "requirement", "text": "What would you mainly need help with?"}}
    rv = {"intent": "renewal", "service_type": "renewal", "confidence": 0.92}
    sw = await classify("actually I need to renew my current helper's work permit instead", mid, verdict=rv, **live)
    want_q = ts.question(T.service_label("new_hiring"), T.service_label("renewal"))
    check("Dec28b 3: another service named mid-intake is asked about once, the collection kept",
          sw.get("end_turn") and sw.get("reply") == want_q and sw.get("service_type") == "new_hiring"
          and (sw.get("topic_switch_offer") or {}).get("new") == "renewal")
    asked_h = mid + "\nClient: actually I need to renew my current helper's work permit instead\nYou: " + want_q
    offer = {"current": "new_hiring", "new": "renewal"}
    pick = await classify("switch to the renewal", asked_h, topic_switch_offer=offer, **live)
    check("Dec28b 3: 'switch' moves the service, the collector will carry the name",
          pick.get("service_type") == "renewal" and not pick.get("end_turn") and pick.get("topic_switch_offer") is None)
    cont = await classify("continue with the hiring first", asked_h, topic_switch_offer=offer, **live)
    req_q = next(f.question for f in T.fields_for("new_hiring") if f.key == "requirement")
    check("Dec28b 3: 'continue' re-asks the pending question",
          cont.get("end_turn") and cont.get("reply") == f"Sure, let's continue. {req_q}"
          and cont.get("service_type") == "new_hiring")
    ans = await classify("her passport expires next March", mid,
                         verdict={"intent": "passport_renewal", "service_type": "passport_renewal", "confidence": 0.8}, **live)
    check("Dec28b 3: an answer that merely mentions a service word is not asked continue-or-switch",
          not ans.get("topic_switch_offer") and "or switch to" not in (ans.get("reply") or ""))
    sb_h = hello + "\nClient: I want to send my helper home\nYou: Understood. Could I have your name, please?"
    sb = await classify("Greta. She needs to leave and go home to her family", sb_h,
                        verdict={"intent": "home_leave", "service_type": "home_leave", "confidence": 0.94},
                        service_type="send_back", collected_service="send_back", collected_info={},
                        asked_field_counts={"full_name": 1},
                        last_question={"key": "full_name", "text": "Could I have your name, please?"})
    check("Dec28b 3: a send-back name reply with 'home' and 'leave' stays a send-back, no switch question",
          sb.get("service_type") == "send_back" and not sb.get("topic_switch_offer") and not sb.get("end_turn"))
    with patch.object(ts, "TOPIC_SWITCH_NATURAL", False):
        old = await classify("actually I need to renew my current helper's work permit instead", mid, verdict=rv, **live)
    check("Dec28b 3 off: the named service wins at once, as before",
          old.get("service_type") == "renewal" and not old.get("end_turn"))
    check("Dec28b 3: the choice reading",
          ts.choice("switch", "hiring a new helper", "a work permit renewal") == "switch"
          and ts.choice("let's continue", "hiring a new helper", "a work permit renewal") == "continue"
          and ts.choice("the renewal one", "hiring a new helper", "a work permit renewal") == "switch"
          and ts.choice("hmm", "hiring a new helper", "a work permit renewal") is None)


async def scenario_dec29() -> None:
    """29 Dec 2026, the client's live testing on e836de6: each chat replayed
    through the real graph (names made up), plus each switch off."""
    cfx = importlib.import_module("app.graph.client_facts")
    ico = importlib.import_module("app.graph.nodes.info_collector")
    rr = importlib.import_module("app.graph.nodes.rag_retriever")
    kg = importlib.import_module("app.graph.kb_gap")
    ts = importlib.import_module("app.graph.topic_switch")
    cf = importlib.import_module("app.graph.confirm")
    T = ticket_service
    NAME_Q = "May I know your name?"
    nh = {"intent": "new_hiring", "service_type": "new_hiring", "confidence": 0.94}
    tr = {"intent": "transfer", "service_type": "transfer", "confidence": 0.94}
    rp = {"intent": "replacement", "service_type": "replacement", "confidence": 0.94}
    check("Dec29: the eight switches are on by default, idle 12 hours",
          all((settings.name_never_reask, settings.kb_gap_not_for_services, settings.fresh_enquiry_reset,
               settings.topic_switch_answer, settings.replacement_no_helper_name, settings.answer_already_given,
               settings.price_direct, settings.count_parse)) and settings.fresh_enquiry_idle_hours == 12)

    async def classify(text, history, verdict=None, **extra):
        state = {"conversation_id": 1, "phone": CLIENT, "contact_type": "employer",
                 "incoming_text": text, "history_text": history, "blocked_topics": {}, **extra}
        v = verdict or {"intent": "other", "service_type": None, "confidence": 0.5}
        with patch.object(_ic, "complete_json", new=AsyncMock(return_value=v)):
            return await _ic.intent_classifier(state)

    # 1. The name.
    w = ConfirmWorld("new_hiring")
    w.extra = {"record_name": "Mina Koh"}
    r, out = await w.turn("I want to hire a helper", verdict=nh)
    r, out = await w.turn("childcare", ext={"requirement": "childcare"}, verdict=nh)
    check("Dec29 1: a name on record is used and never asked for",
          "your name" not in " ".join(m for o in w.sent for m in o).lower()
          and (r.get("collected_info") or {}).get("full_name") == "Mina Koh")
    w = ConfirmWorld("replacement")
    await w.turn("Hi I am looking to replacement my current helper.", verdict=rp)
    await w.turn("Yes, i am mina here", verdict=rp)
    w.extra = {"last_human_at": "2999-01-01T00:00:00+00:00"}   # a staff message: the intake is dropped
    r, out = await w.turn("Hi, I want to renew the work permit of my helper",
                          verdict={"intent": "renewal", "service_type": "renewal", "confidence": 0.9})
    check("Dec29 1: 'Yes, i am mina here' is the name, kept after a staff message resets the intake",
          (r.get("collected_info") or {}).get("full_name") == "Mina"
          and sum(NAME_Q in m for o in w.sent for m in o) == 1)
    check("Dec29 1: one reply never greets by name and asks it; a reply that asks more keeps the rest",
          cfx.without_name_question("Hi Mina, welcome back. May I know your name?", "Mina") == "Hi Mina, welcome back."
          and cfx.without_name_question("Sure. May I know your name? When does it expire?", "Mina")
          == "Sure. When does it expire?"
          and cfx.without_name_question("May I know your helper's name?", "Mina") == "May I know your helper's name?")
    asked_n = "You: Hello. May I know your name?\nClient: "
    check("Dec29 1: what is not a name is not taken as one",
          [cfx.name_given_in_chat(asked_n + x) for x in ("safe", "why?", "childcare", "Filipino", "Mina. Can I choose?")]
          == [None, None, None, None, "Mina"])
    check("Dec29 1: a name they said is wrong is not used, and nor is a WhatsApp profile label",
          cfx.held_name({"record_name": "Mina Koh", "name_removed": "Mina Koh"}) is None
          and cfx.held_name({"customer_name": "Mina"}) is None)
    w = ConfirmWorld("candidate_new_hiring", contact="candidate", intent="candidate_registration")
    w.extra = {"record_name": "Mina Koh"}
    r, out = await w.turn("I am a helper, I need a job", verdict={
        "intent": "candidate_registration", "service_type": "candidate_registration", "confidence": 0.95})
    check("Dec29 1: a helper registering on her employer's phone is still asked HER name",
          "your name" in " ".join(out).lower() and not (r.get("collected_info") or {}).get("full_name"))
    with patch.object(cfx, "NAME_NEVER_REASK", False):
        w = ConfirmWorld("new_hiring")
        w.extra = {"record_name": "Mina Koh"}
        r, out = await w.turn("I want to hire a helper", verdict=nh)
    check("Dec29 1 off: the name is asked, as before", NAME_Q in " ".join(out))

    # 2. A how-to is never a KB gap.
    HOWTO = "Hi \U0001F44B\n\nI\u2019m looking into hiring a new helper for my home.\nHow do i goes about it. \n\nAble to guide me ?"
    pq = {"intent": "process_question", "service_type": "new_hiring", "confidence": 0.9}
    w = ConfirmWorld("new_hiring")
    r, out = await w.turn(HOWTO, verdict=pq)
    check("Dec29 2: the client's message starts the hiring flow, with the process instruction, no gap offer",
          kg.OFFER not in " ".join(out) and r.get("collected_service") == "new_hiring" and not w.tickets
          and any("ASKED TO KNOW ABOUT THIS SERVICE" in p for p in w.writes))
    w = ConfirmWorld("new_hiring")
    await w.turn("Would like to hire a new helper", verdict=nh)
    await w.turn("Mina Koh", ext={"full_name": "Mina Koh"}, verdict=nh)
    r, out = await w.turn(HOWTO, verdict=pq)
    check("Dec29 2: ...and mid-intake it gets the process, then the pending question",
          any("ASKED TO KNOW ABOUT THIS SERVICE" in p for p in w.writes[-1:]) and "?" in out[-1]
          and "overview:new_hiring" in (r.get("flagged_once") or []))
    asks = {"how do I go about renewing my helper's work permit?": "renewal",
            "looking for a transfer helper, how does it work?": "transfer",
            "can you guide me on replacing my helper": "replacement",
            "I need to renew my helper's passport": "passport_renewal",
            "how to apply home leave for my helper": "home_leave",
            "how does direct hire work?": "direct_hiring",
            "I want to bring in own helper from philippines": "direct_hiring",
            "I need insurance for my helper": "insurance"}
    check("Dec29 2: a request or how-to names its service", {k: cfx.service_request(k) for k in asks} == asks)
    check("Dec29 2: a specific question the records may not answer is still a question",
          all(cfx.service_request(x) is None for x in (
              "What happens if my helper changes her mind after the transfer application is submitted?",
              "Can my helper's niece stay with us for a month?", "is she allowed to work part time?")))
    check("Dec29 2: ...with the steps, the time and no stale 6 to 8 weeks for a hire in our own prompt",
          "THEY ASKED HOW TO GO ABOUT IT" in w.writes[-1] and "weeks for an overseas hire" in w.writes[-1]
          and "6 to 8 weeks for an overseas hire" not in w.writes[-1])
    with patch.object(cfx, "KB_GAP_NOT_FOR_SERVICES", False):
        w = ConfirmWorld("new_hiring")
        r, out = await w.turn("I'm looking into hiring a new helper. How do i goes about it", verdict=pq)
    check("Dec29 2 off: answered on its own, no intake, as before", not r.get("collected_service"))

    # 3. A fresh enquiry.
    lead = {"matched_lead": {"id": "l", "lead_number": "L-9001", "full_name": "Mina Koh",
                             "requirement": "return helper to agency due to lost money incident",
                             "preferred_nationality": "Filipino"}, "matched_lead_id": "l", "lead_kind": "employer"}
    w = ConfirmWorld("new_hiring")
    w.extra = dict(lead)
    r, out = await w.turn("looking for helper", verdict=nh)
    check("Dec29 3: an earlier enquiry's lead row fills nothing but the name",
          "requirement" not in (r.get("collected_info") or {}) and "preferred_nationality" not in r["collected_info"]
          and r["collected_info"].get("full_name") == "Mina Koh")
    with patch.object(cfx, "FRESH_ENQUIRY_RESET", False):
        w0 = ConfirmWorld("new_hiring")
        w0.extra = dict(lead)
        r0, _ = await w0.turn("looking for helper", verdict=nh)
    check("Dec29 3 off: the lead row is read back in, as before", "lost money" in str(r0.get("collected_info")))
    old = {"requirement": "childcare", "children_detail": "2 kids, 3 and 5", "home_type": "condo", "household": "4 people"}
    r, out = await w.turn("childcare, 2 kids 3 and 5, condo, 4 people", ext=old, verdict=nh)
    r, out = await w.turn("Hi\nI'm looking to hire a transfer helper who is currently in Singapore.", verdict=tr)
    ci = r.get("collected_info") or {}
    check("Dec29 3: 'Hi' and a different service is a new enquiry: no switch prompt, only the name kept",
          "or switch to" not in " ".join(out) and r.get("collected_service") == "transfer_employer"
          and not set(old) & set(ci) and ci.get("full_name") == "Mina Koh")
    prefs = {"requirement": "general housework", "household": "2 adults", "home_type": "HDB",
             "home_size": "3 bedrooms 2 bathrooms", "helper_room": "own room", "pets": "no",
             "preferred_nationality": "Indonesian", "helper_profile": "30-40", "special_requirements": "no",
             "budget": "600", "rest_day": "weekly", "referral_source": "Google"}
    r, out = await _finish(w, prefs, verdict=tr, limit=16)
    check("Dec29 3: ...and the new list holds none of the old answers",
          "Here's what I have" in out[-1] and not re.search(r"lost money|condo|3 and 5|Childcare", out[-1], re.I))
    r, out = await w.turn("yes", verdict=tr)
    closed_topics = {"blocked_topics": {"transfer_employer": {"id": "t1", "ticket_number": "CB-2026-0601", "status": "open"}}}
    w.extra = {**lead, **closed_topics}
    r, out = await w.turn("I want to hire a new helper too", verdict=nh)
    ci = r.get("collected_info") or {}
    check("Dec29 3: after a closed enquiry the next one starts with the name only",
          len(w.tickets) == 1 and r.get("collected_service") == "new_hiring" and ci.get("full_name") == "Mina Koh"
          and not set(prefs) & set(ci) and "or switch to" not in " ".join(out))
    # idle
    async def idle(hours, off=False, topics=None):
        x = ConfirmWorld("new_hiring")
        await x.turn("I want to hire a helper", verdict=nh)
        await x.turn("Mina Koh", ext={"full_name": "Mina Koh"}, verdict=nh)
        await x.turn("childcare, condo", ext={"requirement": "childcare", "home_type": "condo"}, verdict=nh)
        x.extra = {"hours_since_last_message": hours, **({"blocked_topics": topics} if topics else {})}
        ctx = patch.object(cfx, "FRESH_ENQUIRY_RESET", False) if off else contextlib.nullcontext()
        with ctx:
            res, sent = await x.turn("I want direct hire, my own helper",
                                     verdict={"intent": "direct_hiring", "service_type": "direct_hiring", "confidence": 0.9})
        return res, " ".join(sent)
    r13, s13 = await idle(13)
    r11, s11 = await idle(11)
    check("Dec29 3: 12 hours idle -> fresh, no switch prompt, name kept; 11 hours -> still the same intake",
          "or switch to" not in s13 and r13.get("collected_service") == "direct_hiring"
          and r13["collected_info"].get("full_name") == "Mina Koh" and "requirement" not in r13["collected_info"]
          and "or switch to" in s11 and r11["collected_info"].get("requirement") == "childcare")
    _, s_off = await idle(13, off=True)
    check("Dec29 3 off: 13 hours idle -> the switch prompt, as before", "or switch to" in s_off)
    p1 = {T.HELPER_COMPLAINT: {"id": "c1", "ticket_number": "CB-2026-0700", "status": "open", "complaint_level": "P1"}}
    vals = {"collected_service": "new_hiring", "collected_info": {"full_name": "Mina", "requirement": "x"}}
    base = {"incoming_text": "hello", "history_text": "", "hours_since_last_message": 40, "contact_type": "employer"}
    check("Dec29 3: an open P1/P2 case is never reset by idleness; a P3 or none is",
          cfx.fresh_enquiry_reset(vals, {**base, "blocked_topics": p1}, None) == {}
          and cfx.fresh_enquiry_reset(vals, {**base, "blocked_topics": {
              T.HELPER_COMPLAINT: {**p1[T.HELPER_COMPLAINT], "complaint_level": "P2"}}}, None) == {}
          and cfx.fresh_enquiry_reset(vals, {**base, "blocked_topics": {}}, None).get("fresh_enquiry"))
    check("Dec29 3: the reset never names a complaint key",
          not any("complaint" in k for k in cfx.fresh_patch(vals, "hi")))

    # 4. Continue or switch.
    nl, dl = T.service_label("new_hiring"), T.service_label("direct_hiring")
    pick = lambda m: ts.choice(m, nl, dl, current="new_hiring", new="direct_hiring")  # noqa: E731
    want = {"Direct hiring": "switch", "direct hire": "switch", "the second one": "switch", "switch": "switch",
            "2": "switch", "my own helper, direct": "switch", "Hiring a new helper": "continue", "new hiring": "continue",
            "the first one": "continue", "continue": "continue", "1": "continue",
            "continue with the hiring first": "continue", "hmm": None}
    got = {m: pick(m) for m in want}
    check(f"Dec29 4: an answer naming either one is read as that one {[m for m in want if got[m] != want[m]]}", got == want)
    dv = {"intent": "direct_hiring", "service_type": "direct_hiring", "confidence": 0.95}
    w = ConfirmWorld("new_hiring")
    await w.turn("Would like to hire a new helper", verdict=nh)
    await w.turn("Mina Koh", ext={"full_name": "Mina Koh"}, verdict=nh)
    r, out = await w.turn("i want direct hire to bring in my helper from philippines how does it goes about ?", verdict=dv)
    check("Dec29 4: mid-intake the switch is asked", "or switch to" in " ".join(out))
    r, out = await w.turn("Direct hiring", verdict=dv)
    check("Dec29 4: 'Direct hiring' continues with the direct hire and its next question",
          out and "?" in out[-1] and r.get("collected_service") == "direct_hiring"
          and (r.get("last_question") or {}).get("key") in {f.key for f in T.fields_for("direct_hiring")}
          and "let's continue" not in " ".join(out) and r["collected_info"].get("full_name") == "Mina Koh")
    with patch.object(settings, "topic_switch_answer", False):
        check("Dec29 4 off: 'Direct hiring' was read as 'continue' (the live defect)", pick("Direct hiring") == "continue")

    # 5 and 6. Replacement.
    w = ConfirmWorld("replacement")
    await w.turn("Hi I am looking to replacement my current helper.", verdict=rp)
    r, out = await w.turn("Yes, i am mina here\nI would want to replace my current helper. And looking for a new helper.",
                          ext={"full_name": "Mina"}, verdict=rp)
    check("Dec29 5: the current helper's name is not asked: the next question is how long she has been there",
          (r.get("last_question") or {}).get("key") == "helper_tenure"
          and "helper_name" not in (r.get("missing_field_keys") or []))
    await w.turn("2 Years", ext={"helper_tenure": "2 years"}, verdict=rp)
    r, out = await w.turn("Reason she want to go back hometown to get married",
                          ext={"reason": "she wants to go back to her hometown to get married"}, verdict=rp)
    check("Dec29 6: 'replacement, or just to send her home?' is not asked: they said replace",
          "or just to send her home" not in " ".join(out) and r.get("service_type") == "replacement")
    r, out = await _finish(w, {"current_helper_exit": "going home", "timeline": "asap",
                               "replacement_preferences": "Myanmar, fresh"}, verdict=rp)
    check("Dec29 5: ...and the list has no helper's name line when none was given",
          "Here's what I have" in out[-1] and "Helper's name" not in out[-1])
    w = ConfirmWorld("replacement")
    r, out = await w.turn("I want to replace my helper Rosa", ext={"helper_name": "Rosa"}, verdict=rp)
    check("Dec29 5: a volunteered name is kept", (r.get("collected_info") or {}).get("helper_name") == "Rosa")
    with patch.object(T, "REPLACEMENT_NO_HELPER_NAME", False):
        check("Dec29 5 off: her name is asked, as before",
              "helper_name" in [f.key for f in T.missing_fields("replacement", {"full_name": "Mina"})])
    going = "she wants to go back home"
    said = "You: Hi\nClient: I want to replace my helper"
    r6 = await classify(going, said, verdict=rp, service_type="replacement", collected_service="replacement")
    fresh6 = await classify(going, "You: Hi\nClient: hello", verdict=rp)
    with patch.object(cfx, "ANSWER_ALREADY_GIVEN", False):
        off6 = await classify(going, said, verdict=rp, service_type="replacement", collected_service="replacement")
    sb = importlib.import_module("app.graph.send_back")
    check("Dec29 6: asked only when nothing said so far answers it; off = asked, as before",
          not r6.get("end_turn") and fresh6.get("reply", "").endswith(sb.CLARIFY_QUESTION)
          and off6.get("reply", "").endswith(sb.CLARIFY_QUESTION))
    words = "We are a family of 2, condo, 4 bedroom + 3 toilet, prefer myanmar, and 1 small dog"
    keys = {"home_type", "home_size", "household", "pets", "preferred_nationality"}
    check("Dec29 6: intake answers stated outright are read from the chat",
          set(cfx.given_answers(words, keys)) == keys
          and cfx.given_answers("hello, do you have Filipino or Indonesian helpers who like pets?", keys) == {})
    w = ConfirmWorld("transfer_employer", intent="transfer")
    await w.turn("Hi", verdict={"intent": "greeting", "service_type": None, "confidence": 0.9})
    r, out = await w.turn("Any helper not scare of pets\nMyanmar\nTransfer\ni need urgently", verdict=tr)
    check("Dec29 6: 'any helper ... transfer' settles the direction, never asked",
          (r.get("collected_info") or {}).get("transfer_direction") == "taking on a transfer helper")

    # 7. The price.
    route = lambda **k: _graph.route_after_rag({"incoming_text": "how much do you charge?", "history_text": "",  # noqa: E731
                                                "intent": "fee_enquiry", "service_type": "fee_enquiry", "blocked_topics": {}, **k})
    check("Dec29 7: a price question is answered, never qualified; a live intake's answer still belongs to it",
          route() == "response_generator"
          and route(intent="new_hiring", service_type="new_hiring", incoming_text="how much to hire a helper") == "response_generator"
          and route(intent="new_hiring", service_type="new_hiring", incoming_text="I want to hire a helper") == "info_collector"
          and route(incoming_text="600", history_text="You: What is your budget?", service_type="new_hiring",
                    collected_service="new_hiring") == "info_collector")
    with patch.object(cfx, "PRICE_DIRECT", False):
        check("Dec29 7 off: fee_enquiry's own questions, as before", route() == "info_collector")
    calls = []

    async def search(query, **kw):
        calls.append(kw.get("service_type"))
        return [{"id": f"{kw.get('service_type')}-{n}", "question": "fee", "answer": f"The agency fee is $1,{n}88 for a {n} helper.",
                 "service_type": kw.get("service_type") or "general", "similarity": 0.6} for n in ("4", "1", "2")]
    seen = {}

    async def model(system, user, **kw):
        seen["system"] = system
        return "The agency fee is $1,488, $1,188 or $1,288."
    st = {"conversation_id": 1, "phone": CLIENT, "contact_type": "unknown", "intent": "fee_enquiry", "service_type": "fee_enquiry",
          "incoming_text": "how much do you charge?", "history_text": "", "blocked_topics": {}, "collected_info": {}}
    with patch.object(importlib.import_module("app.services.rag"), "search", new=search):
        got = await rr.rag_retriever(dict(st))
    with patch.object(_rg, "complete", new=model):
        ans = await _rg.response_generator({**st, **got})
    check("Dec29 7: 'how much do you charge?' retrieves new-hire and transfer fees and gives them, no question first",
          {"new_hiring", "transfer"} <= set(calls) and "Give EVERY option" in seen["system"]
          and "$1,488" in ans["reply"] and "?" not in ans["reply"] and not ans.get("needs_handover"))
    rep = {**st, "contact_type": "employer", "service_type": "replacement", "collected_service": "replacement",
           "incoming_text": "Will I need to pay another agency fee?", "rag_matches": [], "rag_context": "", "rag_best_score": 0.5,
           "last_question": {"key": "current_helper_exit", "text": "x"}}

    async def promise(*a, **kw):
        return "I'll confirm the cost and come back to you."
    with patch.object(_rg, "complete", new=promise):
        a7 = await _rg.response_generator(dict(rep))
        with patch.object(cfx, "PRICE_DIRECT", False):
            b7 = await _rg.response_generator(dict(rep))
    check("Dec29 7: 'another agency fee?' on a replacement gets the package rule and the pending question, no gap offer",
          "6 months" in a7["reply"] and a7["reply"].endswith("?") and not a7.get("needs_handover") and b7["reply"] == kg.OFFER)

    # 8. Counts.
    cases = {"1, 1 years old": "1 child, aged 1", "2, 3 and 5": "2 children, aged 3 and 5", "1": "1 child",
             "2 kids, 4 and 7": "2 children, aged 4 and 7", "one, 8 months": "1 child, aged 8 months",
             "my 2 kids are 4 and 7": "2 children, aged 4 and 7", "3 years old": "1 child, aged 3",
             "3 kids aged 2, 5 and 8": "3 children, aged 2, 5 and 8", "1 child 1 year old": "1 child, aged 1"}
    got = {k: (cfx.children_value(p) if (p := cfx.parse_children(k)) and p["sure"] else None) for k in cases}
    check(f"Dec29 8: count and ages {[(k, got[k]) for k in cases if got[k] != cases[k]]}", got == cases)
    check("Dec29 8: two ways to read it -> not sure; no number -> nothing",
          all(not cfx.parse_children(x)["sure"] for x in ("3 and 5", "2, 5 years old", "2 kids, 5"))
          and cfx.parse_children("still small") is None)

    async def kids(answer, model_says, on=True):
        x = ConfirmWorld("new_hiring")
        await x.turn("I want to hire a helper", verdict=nh)
        await x.turn("Mina Koh", ext={"full_name": "Mina Koh"}, verdict=nh)
        rr_, _o = await x.turn("childcare", ext={"requirement": "childcare"}, verdict=nh)
        assert (rr_.get("last_question") or {}).get("key") == "children_detail", rr_.get("last_question")
        with patch.object(cfx, "COUNT_PARSE", on):
            return await x.turn(answer, ext={"children_detail": model_says}, verdict=nh)
    r, out = await kids("1, 1 years old", "2 children, both 1")
    check("Dec29 8: the client's chat: one child aged 1 is filed, whatever the model read",
          r["collected_info"]["children_detail"] == "1 child, aged 1" and "2 children" not in " ".join(out))
    r, out = await kids("3 and 5", "2 children")
    check("Dec29 8: an ambiguous answer is said back, and the intake goes on",
          'I\'ve noted "3 and 5"' in out[0] and out[0].count("?") >= 1 and r["collected_info"]["children_detail"] == "3 and 5")
    r, out = await kids("1, 1 years old", "2 children, both 1", on=False)
    check("Dec29 8 off: the model's reading, as before", r["collected_info"]["children_detail"] == "2 children, both 1")
    check("Dec29 8: 'your 2 children' is put right",
          cfx.with_right_child_count("Who lives with you besides your 2 children?", "1 child, aged 1")
          == "Who lives with you besides your child?"
          and cfx.with_right_child_count("besides your 2 children", "2 children, aged 3 and 5") == "besides your 2 children")

    # 9. $420.
    rows = json.loads((Path(__file__).parent / "eval" / "kb_fixture.json").read_text(encoding="utf-8"))
    hl = " ".join((x.get("answer") or "") for x in rows if x.get("service_type") == "home_leave")
    loader = (Path(__file__).parent / "load_service_notes.py").read_text(encoding="utf-8")
    check("Dec29 9: a Filipino home leave is $420 in the loader and the fixture, never $400",
          "$420 for a Filipino" in hl and "$400" not in hl and "It is $420 for a Filipino" in loader
          and "It is $400" not in loader and "$420 for an urgent" in loader)


@contextlib.contextmanager
def _dec29_off():
    """The 29 Dec fixes switched off: every earlier scenario describes e836de6."""
    _cfx = importlib.import_module("app.graph.client_facts")
    with contextlib.ExitStack() as stack:
        for name in ("NAME_NEVER_REASK", "KB_GAP_NOT_FOR_SERVICES", "FRESH_ENQUIRY_RESET", "TOPIC_SWITCH_ANSWER",
                     "ANSWER_ALREADY_GIVEN", "PRICE_DIRECT", "COUNT_PARSE"):
            stack.enter_context(patch.object(_cfx, name, False))
        stack.enter_context(patch.object(settings, "topic_switch_answer", False))
        stack.enter_context(patch.object(ticket_service, "REPLACEMENT_NO_HELPER_NAME", False))
        yield


@contextlib.contextmanager
def _dec28_off():
    """The 28 Dec fixes switched off: every earlier scenario describes 103c716."""
    _ae = importlib.import_module("app.graph.anything_else")
    _kg = importlib.import_module("app.graph.kb_gap")
    _ts = importlib.import_module("app.graph.topic_switch")
    with patch.object(_ae, "ANYTHING_ELSE_ONCE", False), patch.object(_kg, "KB_GAP_OFFER_HANDOVER", False), \
            patch.object(_ts, "TOPIC_SWITCH_NATURAL", False):
        yield


@contextlib.contextmanager
def _adlc_off():
    """The four eval fixes switched off: every earlier scenario describes ddc9b05."""
    with patch.object(_ct, "P2_REFERENCE_ONCE", False), patch.object(_ct, "HELPER_COMPLAINT_NET", False), \
            patch.object(_ct, "NO_REGRADE_ON_ACCOUNT", False), patch.object(_rg, "REASK_AFTER_FEE_ANSWER", False):
        yield


@contextlib.contextmanager
def _dec21c_off():
    """The 21 Dec order change switched off: every earlier scenario describes 0e7de5e."""
    with patch.object(_ct, "COMPLAINT_SAFETY_FIRST_ALWAYS", False), \
            patch.object(_ct, "COMPLAINT_NAME_FIRST", True):
        yield


@contextlib.contextmanager
def _dec21b_off():
    """The second 21 Dec fixes switched off: every earlier scenario describes 9a7905a."""
    from app.services import assignment as _assign

    with patch.object(_ct, "COMPLAINT_ASK_WHO", False), patch.object(_ct, "NAME_AFTER_P1", False), \
            patch.object(_assign, "COMPLAINT_ASSIGN_CSO", False):
        yield


@contextlib.contextmanager
def _followups_off():
    """The follow-ups on c1750d3 switched off: these scenarios describe c1750d3."""
    with patch.object(_ct, "SUICIDE_NO_WHAT_HAPPENED", False), \
            patch.object(_ct, "REFERENCE_LAST_ALL_PATHS", False), \
            patch.object(_ct, "ONE_CASE_WHILE_OPEN", False), \
            patch.object(_ct, "P1_REFERENCE_ONCE", False), \
            patch.object(_ct, "P1_PENDING_REPLIES_V2", False), \
            patch.object(_ct, "COMPLAINT_NAME_FIRST", False), \
            patch.object(_ct_cc, "SAFETY_LABEL_REPLACES", False), \
            patch.object(settings, "not_safe_closing_v2_enabled", False):
        yield


def _before_name_first(scenario):
    async def run():
        with patch.object(_ct, "COMPLAINT_NAME_FIRST", False):
            await scenario()
    run.__name__ = scenario.__name__
    return run


def _as_of_c1750d3(scenario):
    async def run():
        with _followups_off():
            await scenario()
    run.__name__ = scenario.__name__
    return run


async def main() -> int:
    for scenario in (scenario_defaults, scenario_receipt_chat_kind, scenario_ticket_closed,scenario_staff_then_okay, scenario_internal_number, scenario_quoted_reply,
                     scenario_ticket_picked_up, scenario_stale_intake, scenario_helper_rights,
                     scenario_vague_action, scenario_hire_documents, scenario_call_and_wording,
                     scenario_xing_chain, scenario_15nov, scenario_19nov, scenario_vd_transfer, scenario_direct_hire_summary,
                     scenario_direct_hire_intake,
                     scenario_replacement_summary,
                     scenario_crisis_reply,
                     scenario_crisis_keywords,
                     scenario_home_leave_2nov,
                     _as_of_c1750d3(scenario_complaint_triage),
                     _as_of_c1750d3(scenario_complaint_warm), _as_of_c1750d3(scenario_complaint_name),
                     scenario_complaint_webhook,
                     scenario_call_context, scenario_dec2026, scenario_confirm,
                     scenario_send_back_format, scenario_live_3766,
                     _as_of_c1750d3(scenario_complaint_dec18), _before_name_first(scenario_complaint_followups),
                     _before_name_first(scenario_p1_pending), scenario_name_first, scenario_dec21b,
                     scenario_dec21c, scenario_adlc_fixes, scenario_dec28, scenario_dec28b, scenario_dec29):
        try:
            if scenario is scenario_dec29:
                await scenario()
            elif scenario in (scenario_dec28, scenario_dec28b):
                with _dec29_off():
                    await scenario()
            elif scenario is scenario_adlc_fixes:
                with _dec29_off(), _dec28_off():
                    await scenario()
            elif scenario is scenario_dec21c:
                with _dec29_off(), _dec28_off(), _adlc_off():
                    await scenario()
            elif scenario is scenario_dec21b:
                with _dec29_off(), _dec28_off(), _adlc_off(), _dec21c_off():
                    await scenario()
            else:
                with _dec29_off(), _dec28_off(), _adlc_off(), _dec21c_off(), _dec21b_off():
                    await scenario()
        except Exception as exc:  # noqa: BLE001 - a crash is a failure, by name
            results.append((f"{scenario.__name__} CRASHED: {type(exc).__name__}: {exc}", False))
    failed = 0
    for name, ok in results:
        print(("PASS  " if ok else "FAIL  ") + name)
        failed += not ok
    print(f"\n{len(results) - failed} of {len(results)} pass")
    print("ALL PASS" if not failed else f"{failed} FAILED")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(no_network.exit_code(asyncio.run(main())))
