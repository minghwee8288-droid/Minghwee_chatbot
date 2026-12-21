"""One scripted conversation through the REAL graph and the REAL model.

Everything that would leave the machine except the model is faked, in memory:
the database (a list of cb_tickets rows and nothing else), the knowledge-base
search (a word-overlap scorer over scripts/eval/kb_fixture.json, the live Q&A
rows exported read-only on 2026-12-21), Whapi (never called: run_turn does not
send), the lead service (nothing written). Nothing is written anywhere.

The world records, per turn, what the client said, every message the bot would
have sent, and the state the graph handed back, so a case can check BEHAVIOUR:
which service held, which questions were asked in what order, how many tickets
exist, which reference numbers went out, whether a figure was quoted.
"""

from __future__ import annotations

import contextlib
import importlib
import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from langgraph.checkpoint.memory import MemorySaver

from app.db.supabase import db as _db
from app.graph import complaint_triage as _ct
from app.graph import graph as _graph
from app.services import complaint_case as _cc
from app.services import rag as rag_service
from app.services import ticket as ticket_service

CLIENT = "+6590000777"  # a reserved number: not a real client
CONFIRM_HEAD_MARK = "Here's what I have"
KB_PATH = Path(__file__).with_name("kb_fixture.json")
_WORD = re.compile(r"[a-z$]{3,}|\d+")
_REF = re.compile(r"CB-\d{4}-\d{4}")
_MONEY = re.compile(r"(?:S?\$|SGD)\s?\d(?:[\d,]*\d)?")


_SYNONYMS = {"fee": "cost", "fees": "cost", "charge": "cost", "charges": "cost", "price": "cost",
             "pricing": "cost", "pay": "cost", "renewal": "renew", "renewing": "renew", "renewed": "renew",
             "maid": "helper", "mdw": "helper", "fdw": "helper", "worker": "helper", "boss": "employer",
             "ma'am": "employer", "madam": "employer", "sir": "employer"}


def _stem(word: str) -> str:
    word = _SYNONYMS.get(word, word)
    return word[:5] if len(word) > 5 else word


def _words(text: str) -> set[str]:
    """Lower-cased content words, stemmed to five letters, a few synonyms folded."""
    return {_stem(w) for w in _WORD.findall((text or "").lower()) if w not in _STOP}


_STOP = {"the", "and", "for", "you", "your", "can", "what", "how", "does", "with", "are", "this",
         "that", "have", "has", "our", "any", "will", "from", "about", "please", "want", "need"}


class FixtureKB:
    """rag.search over the exported Q&A rows: the same filters, a word score."""

    def __init__(self) -> None:
        self.rows = json.loads(KB_PATH.read_text(encoding="utf-8"))
        for row in self.rows:
            row["_q"] = _words(row["question"] or row.get("section_heading") or "")
            row["_a"] = _words((row["answer"] or "") + " " + (row.get("content") or ""))
        self.calls: list[dict] = []

    async def search(self, query: str, *, match_count: int | None = None, match_threshold=None,
                     namespace=None, service_type: str | None = None, contact_type: str | None = None,
                     nationality: str | None = None) -> list[dict]:
        self.calls.append({"query": query, "service": service_type, "contact": contact_type,
                           "nationality": nationality})
        q = _words(query)
        if not q:
            return []
        service = (service_type or "").strip().lower() or None
        contact = (contact_type or "").strip().lower()
        nat = _nat_code(nationality)
        scored = []
        for row in self.rows:
            if service and row["service_type"] not in (service, "general"):
                continue
            if contact in ("employer", "candidate") and row["contact_type"] not in ("all", contact):
                continue
            row_nat = _nat_code(row.get("nationality"))
            if nat and row_nat and row_nat != nat:
                continue
            hit_q = len(q & row["_q"]) / max(1, len(q))
            hit_a = len(q & row["_a"]) / max(1, len(q))
            score = 0.7 * hit_q + 0.3 * hit_a
            if score <= 0:
                continue
            scored.append((score, row))
        scored.sort(key=lambda s: -s[0])
        out = []
        for score, row in scored[: match_count or 5]:
            chunk = row.get("chunk_type") or "qa_pair"
            out.append({
                "id": f"kb-{id(row)}", "chunk_type": chunk,
                "question": row["question"] if chunk == "qa_pair" else None,
                "answer": row["answer"] if chunk == "qa_pair" else None,
                "content": (row.get("content") or None) if chunk != "qa_pair" else None,
                "service_type": row["service_type"],
                "contact_type": row["contact_type"], "nationality": row.get("nationality"),
                "source_document": row.get("source_document") or "Ming Hwee Service Notes",
                "section_heading": row.get("section_heading") or "",
                # Above the 0.40 floor from a modest overlap, as the vector search is.
                "similarity": round(min(0.85, 0.42 + 0.5 * score), 3),
            })
        return out


def _nat_code(value: Any) -> str | None:
    v = (str(value or "")).strip().lower()
    if not v or v == "all":
        return None
    if v.startswith(("ph", "fil")):
        return "PH"
    if v.startswith(("id", "indo")):
        return "ID"
    if v.startswith(("mm", "my", "burm")):
        return "MM"
    return v.upper()


class FakeDB:
    """cb_tickets as a list; every other table empty. Writes nowhere."""

    def __init__(self, conversation_id: int) -> None:
        self.rows: list[dict] = []
        self.conversation_id = conversation_id

    async def insert_numbered(self, table, row, *, number_field, next_number):
        saved = {**row, "id": f"id-{len(self.rows) + 1}",
                 number_field: f"CB-2026-{len(self.rows) + 900:04d}"}
        self.rows.append(saved)
        return saved

    async def insert(self, table, payload):
        return {**payload, "id": f"row-{len(self.rows) + 1}"}

    async def select_one(self, table, columns="*", **filters):
        return next((r for r in self.rows if r["id"] == filters.get("id")), None)

    async def select_many(self, table, columns="*", limit=100, **filters):
        return [r for r in self.rows
                if all(r.get(k, self.conversation_id if k == "conversation_id" else None) == v
                       for k, v in filters.items())]

    async def update(self, table, payload, **filters):
        for r in self.rows:
            if r["id"] == filters.get("id"):
                r.update(payload)
        return self.rows

    async def execute(self, query):
        return SimpleNamespace(data=[])

    async def rpc(self, name, params=None):
        return None

    def open_topics(self) -> dict:
        topics = {}
        for row in self.rows:
            if row.get("status") in ticket_service.OPEN_STATUSES:
                info = row.get("captured_info") or {}
                topics[info.get("topic_key") or ticket_service.primary_service_type(row)] = row
        return topics


class EvalWorld:
    def __init__(self, *, contact: str = "unknown", conversation_id: int = 7001,
                 payload: dict | None = None, kb: FixtureKB | None = None) -> None:
        self.contact = contact
        self.conversation_id = conversation_id
        self.extra = dict(payload or {})
        self.kb = kb or FixtureKB()
        self.db = FakeDB(conversation_id)
        self.model = _graph.build_graph(MemorySaver())
        self.thread = f"eval-{conversation_id}-{id(self)}"
        self.history: list[str] = []
        self.turns: list[dict] = []
        self.asked_keys: list[str] = []
        self._counts: dict[str, int] = {}

    # -- what the case reads -------------------------------------------------
    @property
    def tickets(self) -> list[dict]:
        return self.db.rows

    @property
    def replies(self) -> list[str]:
        return [m for t in self.turns for m in t["out"]]

    @property
    def last(self) -> str:
        return self.turns[-1]["out"][-1] if self.turns and self.turns[-1]["out"] else ""

    @property
    def last_out(self) -> list[str]:
        return self.turns[-1]["out"] if self.turns else []

    @property
    def last_result(self) -> dict:
        return self.turns[-1]["result"] if self.turns else {}

    def references(self) -> list[str]:
        return [m for r in self.replies for m in _REF.findall(r)]

    def figures(self) -> list[str]:
        return [m for r in self.replies for m in _MONEY.findall(r)]

    def service_now(self) -> str | None:
        return self.last_result.get("service_type")

    def last_question_key(self) -> str | None:
        return (self.last_result.get("last_question") or {}).get("key")

    # -- one turn ------------------------------------------------------------
    async def turn(self, text: str) -> tuple[dict, list[str]]:
        ico = importlib.import_module("app.graph.nodes.info_collector")
        _tc = importlib.import_module("app.graph.nodes.ticket_creator")
        _hx = importlib.import_module("app.graph.nodes.handover_executor")
        _ctn = importlib.import_module("app.graph.nodes.complaint_triage")
        payload = {
            "conversation_id": self.conversation_id, "phone": CLIENT, "customer_name": "",
            "record_name": "", "contact_type": self.contact, "matched_employer_id": None,
            "matched_candidate_id": None, "matched_cases": [], "prior_hires": 0,
            "placed_helper": None, "known_helpers": [], "completed_topics": [],
            "recent_tickets": [], "blocked_topics": self.db.open_topics(),
            "incoming_text": text, "history_text": "\n".join(self.history), "media_items": [],
            **self.extra,
        }
        with contextlib.ExitStack() as stack:
            p = stack.enter_context
            p(patch.object(_graph, "_graph", self.model))
            p(patch.object(_graph, "PREFETCH_SEARCH_EMBEDDING", False))
            p(patch.object(ico, "_open_lead_early", new=AsyncMock(return_value={})))
            p(patch.object(rag_service, "search", new=self.kb.search))
            p(patch.object(rag_service, "embed_query", new=AsyncMock(return_value=[0.0] * 8)))
            for name in ("insert_numbered", "insert", "select_one", "select_many", "update",
                         "execute", "rpc"):
                p(patch.object(_db, name, new=getattr(self.db, name)))
            p(patch.object(_db, "table", new=MagicMock()))
            p(patch.object(_tc.assignment_service, "resolve_agent",
                           new=AsyncMock(return_value=(None, "none"))))
            p(patch.object(_tc, "_finish_lead", new=AsyncMock(return_value=None)))
            p(patch.object(_tc, "_maybe_create_lead", new=AsyncMock(return_value=None)))
            p(patch.object(_hx.handover_service, "log_escalation", new=AsyncMock(return_value={})))
            p(patch.object(_hx.handover_service, "to_human", new=AsyncMock(return_value={}), create=True))
            p(patch.object(_hx.assignment_service, "resolve_agent",
                           new=AsyncMock(return_value=(None, "round_robin"))))
            p(patch.object(_ctn.handover_service, "_log", new=AsyncMock()))
            p(patch.object(_cc.assignment_service, "_cso_profiles", new=AsyncMock(return_value=[])))
            p(patch.object(_cc.assignment_service, "_cso_last_assigned", new=AsyncMock(return_value={})))
            p(patch.object(_cc, "RETRY_PAUSE_SECONDS", 0))
            p(patch.object(_ct, "SAFETY_WINDOW_SECONDS", 0, create=True))
            result = await _graph.run_turn(self.thread, payload)
        out = [*(result.get("lead_replies") or []), result.get("reply") or "",
               *(result.get("extra_replies") or [])]
        out = [m for m in out if m]
        counts = dict(result.get("asked_field_counts") or {})
        asked_now = [k for k, v in counts.items() if v > self._counts.get(k, 0)]
        self._counts = counts
        self.asked_keys.extend(asked_now)
        self.turns.append({"text": text, "out": out, "result": result, "asked": asked_now})
        self.history.append(f"Client: {text}")
        for m in out:
            self.history.append(f"You: {m}")
        return result, out
