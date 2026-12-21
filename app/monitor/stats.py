"""The numbers behind the dashboard: a day's summary, trends, the event feed and the
weekly review sample. Pure functions over a Reader (app/monitor/reader.py); every
query is a SELECT in a READ ONLY transaction. Counts and masked text only.

Definitions, since every number is a query:
  conversations        distinct chats with an inbound message in the window
  bot replies          outbound rows with is_bot true
  intakes started      chats the bot replied in whose service_type (set by the webhook
                       each turn) is one of the bot's services, by that service
  intakes completed    cb_tickets created in the window by first service_type, complaint
                       tickets excluded
  confirmation drop-offs  chats where the details list ("Here's what I have") went out and
                       no ticket was created on them afterwards in the window
  complaints           cb_tickets with a complaint_level, by level
  handovers            cb_handovers bot_to_human rows, by reason
  bot errors           handovers with reason bot_error (or the older bot_confused)
  failed sends         cb_bot_events of type send_failed (needs monitor_events_001)
  avg reply time       inbound -> next bot reply in the same chat, under 10 minutes
"""

from __future__ import annotations

import random
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from statistics import median
from typing import Any

from app.monitor import reader as rdb

BOT_SERVICES = ("new_hiring", "direct_hiring", "replacement", "transfer", "transfer_employer",
                "renewal", "home_leave", "passport_renewal", "fee_enquiry", "salary_enquiry",
                "candidate_new_hiring", "send_back", "insurance")
COMPLAINT_TYPES = ("dispute_salary", "dispute_assault")
CONFIRM_HEAD = "%Here's what I have%"
EVENT_TYPES = ("send_failed", "bot_error", "handover", "ticket_raised", "complaint_p1", "complaint_p2",
               "complaint_p3", "complaint_p4", "health_fail", "startup")

Q = {
    "conversations": """
        SELECT COUNT(DISTINCT conversation_id) FROM wp_chat_messages
        WHERE direction = 'inbound' AND created_at >= %(start)s AND created_at < %(end)s""",
    "bot_replies": """
        SELECT COUNT(*) FROM wp_chat_messages
        WHERE direction = 'outbound' AND is_bot = true AND created_at >= %(start)s AND created_at < %(end)s""",
    "intakes_started": """
        SELECT c.service_type, COUNT(DISTINCT c.id) FROM wp_chat_conversations c
        JOIN wp_chat_messages m ON m.conversation_id = c.id
        WHERE m.direction = 'outbound' AND m.is_bot = true
          AND m.created_at >= %(start)s AND m.created_at < %(end)s AND c.service_type IS NOT NULL
        GROUP BY c.service_type""",
    "tickets": """
        SELECT COALESCE(service_type[1], 'unknown'), complaint_level, COUNT(*) FROM cb_tickets
        WHERE created_at >= %(start)s AND created_at < %(end)s
        GROUP BY 1, 2""",
    "confirm_lists": """
        SELECT m.conversation_id, MIN(m.created_at) FROM wp_chat_messages m
        WHERE m.direction = 'outbound' AND m.is_bot = true AND m.body LIKE %(head)s
          AND m.created_at >= %(start)s AND m.created_at < %(end)s
        GROUP BY m.conversation_id""",
    "tickets_by_conversation": """
        SELECT conversation_id, MAX(created_at) FROM cb_tickets
        WHERE created_at >= %(start)s AND created_at < %(end)s GROUP BY conversation_id""",
    "handovers": """
        SELECT reason, COUNT(*) FROM cb_handovers
        WHERE direction = 'bot_to_human' AND created_at >= %(start)s AND created_at < %(end)s
        GROUP BY reason""",
    "reply_times": """
        SELECT i.conversation_id, i.created_at,
               (SELECT MIN(o.created_at) FROM wp_chat_messages o
                 WHERE o.conversation_id = i.conversation_id AND o.direction = 'outbound'
                   AND o.is_bot = true AND o.created_at > i.created_at)
        FROM wp_chat_messages i
        WHERE i.direction = 'inbound' AND i.created_at >= %(start)s AND i.created_at < %(end)s""",
    "events_by_type": """
        SELECT type, COUNT(*) FROM cb_bot_events
        WHERE at >= %(start)s AND at < %(end)s GROUP BY type""",
    "events": """
        SELECT id::text, at, type, conversation_id, ticket_ref, level, reason, details FROM cb_bot_events
        WHERE at >= %(since)s
          AND (%(type)s IS NULL OR type = %(type)s)
          AND (%(conversation_id)s IS NULL OR conversation_id = %(conversation_id)s)
        ORDER BY at DESC LIMIT %(limit)s""",
    "daily_series": """
        SELECT d::date,
          (SELECT COUNT(DISTINCT conversation_id) FROM wp_chat_messages m
            WHERE m.direction = 'inbound' AND m.created_at >= d AND m.created_at < d + interval '1 day'),
          (SELECT COUNT(*) FROM wp_chat_messages m
            WHERE m.direction = 'outbound' AND m.is_bot = true AND m.created_at >= d AND m.created_at < d + interval '1 day'),
          (SELECT COUNT(*) FROM cb_tickets t WHERE t.complaint_level IS NULL
            AND t.created_at >= d AND t.created_at < d + interval '1 day'),
          (SELECT COUNT(*) FROM cb_tickets t WHERE t.complaint_level IS NOT NULL
            AND t.created_at >= d AND t.created_at < d + interval '1 day'),
          (SELECT COUNT(*) FROM cb_handovers h WHERE h.direction = 'bot_to_human'
            AND h.reason IN ('bot_error', 'bot_confused') AND h.created_at >= d AND h.created_at < d + interval '1 day'),
          (SELECT COUNT(*) FROM cb_handovers h WHERE h.direction = 'bot_to_human'
            AND h.created_at >= d AND h.created_at < d + interval '1 day')
        FROM generate_series(%(start)s::timestamptz, %(end)s::timestamptz - interval '1 day', interval '1 day') AS d""",
    "last_inbound": """
        SELECT MAX(created_at) FROM wp_chat_messages WHERE direction = 'inbound'""",
    "last_bot_reply": """
        SELECT MAX(created_at) FROM wp_chat_messages WHERE direction = 'outbound' AND is_bot = true""",
    "last_startup": """
        SELECT MAX(at), (SELECT details FROM cb_bot_events WHERE type = 'startup' ORDER BY at DESC LIMIT 1)
        FROM cb_bot_events WHERE type = 'startup'""",
    "open_complaints": """
        SELECT complaint_level, COUNT(*) FROM cb_tickets
        WHERE complaint_level IS NOT NULL AND status IN ('open', 'in_progress') GROUP BY complaint_level""",
    "recent_complaints": """
        SELECT ticket_number, complaint_level, priority, status, workflow_status, created_at,
               captured_info -> 'complaint' ->> 'complaint_type',
               captured_info -> 'complaint' ->> 'safe_status', conversation_id
        FROM cb_tickets WHERE complaint_level IS NOT NULL AND created_at >= %(start)s
        ORDER BY created_at DESC LIMIT 50""",
    # the weekly sample
    "bot_chats": """
        SELECT c.id, c.customer_name, c.service_type, c.status,
               COUNT(*) FILTER (WHERE m.direction = 'inbound') AS inbound,
               MAX(m.created_at) FILTER (WHERE m.direction = 'inbound') AS last_in,
               MAX(m.created_at) FILTER (WHERE m.direction = 'outbound' AND m.is_bot) AS last_bot
        FROM wp_chat_conversations c
        JOIN wp_chat_messages m ON m.conversation_id = c.id
        WHERE m.created_at >= %(start)s AND m.created_at < %(end)s
          AND EXISTS (SELECT 1 FROM wp_chat_messages b WHERE b.conversation_id = c.id
                      AND b.direction = 'outbound' AND b.is_bot = true
                      AND b.created_at >= %(start)s AND b.created_at < %(end)s)
        GROUP BY c.id, c.customer_name, c.service_type, c.status""",
    "chat_tickets": """
        SELECT conversation_id, ticket_number, service_type, complaint_level, status, captured_info
        FROM cb_tickets WHERE created_at >= %(start)s AND created_at < %(end)s""",
    "chat_handovers": """
        SELECT conversation_id, reason FROM cb_handovers
        WHERE direction = 'bot_to_human' AND created_at >= %(start)s AND created_at < %(end)s""",
    "messages": """
        SELECT conversation_id, direction, is_bot, sent_by, body, created_at FROM wp_chat_messages
        WHERE conversation_id = ANY(%(ids)s) AND created_at >= %(start)s AND created_at < %(end)s
        ORDER BY conversation_id, created_at""",
}


def _one(rows) -> int:
    return int(rows[0][0]) if rows and rows[0] and rows[0][0] is not None else 0


def _safe(reader, name: str, params: dict) -> list[tuple]:
    """A query on cb_bot_events must not take the summary down while the table is unapplied."""
    try:
        return reader.fetch(name, Q[name], params)
    except Exception:  # noqa: BLE001
        return []


# --- a day (or any window) ---------------------------------------------------------

def gather_window(reader, start: datetime, end: datetime) -> dict:
    p = {"start": start, "end": end, "head": CONFIRM_HEAD}

    def work(r):
        out: dict = {"start": start.isoformat(), "end": end.isoformat()}
        out["conversations"] = _one(r.fetch("conversations", Q["conversations"], p))
        out["bot_replies"] = _one(r.fetch("bot_replies", Q["bot_replies"], p))
        started = Counter()
        for service, n in r.fetch("intakes_started", Q["intakes_started"], p):
            if service in BOT_SERVICES:
                started[service] += int(n)
        out["intakes_started"] = dict(started)
        completed, complaints, by_service = Counter(), Counter(), Counter()
        for service, level, n in r.fetch("tickets", Q["tickets"], p):
            by_service[service] += int(n)
            if level:
                complaints[level] += int(n)
            elif service not in COMPLAINT_TYPES:
                completed[service] += int(n)
        out["intakes_completed"] = dict(completed)
        out["tickets_by_service"] = dict(by_service)
        out["complaints"] = {lvl: complaints.get(lvl, 0) for lvl in ("P1", "P2", "P3", "P4")}
        lists = dict(r.fetch("confirm_lists", Q["confirm_lists"], p))
        ticketed = dict(r.fetch("tickets_by_conversation", Q["tickets_by_conversation"], p))
        out["confirm_lists"] = len(lists)
        out["confirm_dropoffs"] = sum(1 for cid, when in lists.items()
                                      if cid not in ticketed or ticketed[cid] < when)
        handovers = Counter()
        for reason, n in r.fetch("handovers", Q["handovers"], p):
            handovers[reason or "unknown"] += int(n)
        out["handovers"] = dict(handovers)
        out["bot_errors"] = handovers.get("bot_error", 0) + handovers.get("bot_confused", 0)
        deltas = []
        for _cid, asked, replied in r.fetch("reply_times", Q["reply_times"], p):
            if asked and replied:
                seconds = (replied - asked).total_seconds()
                if 0 <= seconds <= 600:
                    deltas.append(seconds)
        out["reply_seconds_avg"] = round(sum(deltas) / len(deltas), 1) if deltas else None
        out["reply_seconds_median"] = round(median(deltas), 1) if deltas else None
        out["replies_measured"] = len(deltas)
        events = Counter()
        for kind, n in _safe(r, "events_by_type", p):
            events[kind] += int(n)
        out["events"] = dict(events)
        out["failed_sends"] = events.get("send_failed", 0)
        return out

    return reader.run(work)


def gather_day(reader, day: date) -> dict:
    start, end = rdb.day_bounds(day)
    out = gather_window(reader, start, end)
    out["day"] = day.isoformat()
    return out


def render_day(data: dict) -> str:
    """The daily numbers as plain text (scripts/daily_report.py prints and saves this)."""
    def table(d: dict) -> str:
        return ", ".join(f"{k} {v}" for k, v in sorted(d.items())) or "none"

    lines = [
        f"Claire daily report for {data.get('day', data['start'][:10])} (SGT)",
        f"conversations with a client message: {data['conversations']}",
        f"bot replies sent: {data['bot_replies']}",
        f"intakes started: {table(data['intakes_started'])}",
        f"intakes completed (tickets): {table(data['intakes_completed'])}",
        f"details lists shown: {data['confirm_lists']}, not confirmed (drop-offs): {data['confirm_dropoffs']}",
        f"tickets by service: {table(data['tickets_by_service'])}",
        "complaints: " + ", ".join(f"{k} {v}" for k, v in data["complaints"].items()),
        f"handovers to a human: {table(data['handovers'])}",
        f"bot errors (bot_error handovers): {data['bot_errors']}",
        f"failed sends (event log): {data['failed_sends']}",
    ]
    if data["reply_seconds_avg"] is not None:
        lines.append(f"reply time: avg {data['reply_seconds_avg']}s, median {data['reply_seconds_median']}s "
                     f"over {data['replies_measured']} replies")
    else:
        lines.append("reply time: no bot replies measured")
    return "\n".join(lines)


# --- trends -------------------------------------------------------------------------

def trends(reader, days: int, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    end = rdb.day_bounds(rdb.today_sgt(now))[1]
    start = end - timedelta(days=days)
    p = {"start": start, "end": end}

    def work(r):
        series = []
        for d, chats, replies, tickets, complaints, errors, handovers in r.fetch("daily_series", Q["daily_series"], p):
            series.append({"day": d.isoformat() if hasattr(d, "isoformat") else str(d), "conversations": int(chats or 0),
                           "bot_replies": int(replies or 0), "tickets": int(tickets or 0),
                           "complaints": int(complaints or 0), "bot_errors": int(errors or 0),
                           "handovers": int(handovers or 0)})
        failed = Counter()
        for kind, n in _safe(r, "events_by_type", p):
            failed[kind] += int(n)
        return {"days": days, "start": start.isoformat(), "end": end.isoformat(), "series": series,
                "events": dict(failed)}

    return reader.run(work)


# --- the event feed -----------------------------------------------------------------

def events(reader, *, since_hours: float = 24, kind: str | None = None, conversation_id: int | None = None,
           limit: int = 200, now: datetime | None = None) -> list[dict]:
    now = now or datetime.now(timezone.utc)
    p = {"since": now - timedelta(hours=since_hours), "type": kind, "conversation_id": conversation_id,
         "limit": max(1, min(int(limit), 1000))}

    def work(r):
        out = []
        for id_, at, type_, cid, ref, level, reason, details in _safe(r, "events", p):
            out.append({"id": id_, "at": at.isoformat() if at else None, "type": type_, "conversation_id": cid,
                        "ticket_ref": ref, "level": level, "reason": reason, "details": details or {}})
        return out

    return reader.run(work)


# --- status -------------------------------------------------------------------------

def status_numbers(reader) -> dict:
    def work(r):
        last_in = r.fetch("last_inbound", Q["last_inbound"], {})
        last_bot = r.fetch("last_bot_reply", Q["last_bot_reply"], {})
        startup = _safe(r, "last_startup", {})
        open_c = Counter()
        for level, n in r.fetch("open_complaints", Q["open_complaints"], {}):
            open_c[level] += int(n)
        return {
            "last_inbound_at": (last_in[0][0].isoformat() if last_in and last_in[0][0] else None),
            "last_bot_reply_at": (last_bot[0][0].isoformat() if last_bot and last_bot[0][0] else None),
            "last_startup_at": (startup[0][0].isoformat() if startup and startup[0][0] else None),
            "last_startup": (startup[0][1] if startup and len(startup[0]) > 1 else None) or {},
            "open_complaints": {lvl: open_c.get(lvl, 0) for lvl in ("P1", "P2", "P3", "P4")},
        }

    return reader.run(work)


def recent_complaints(reader, days: int = 30, now: datetime | None = None) -> list[dict]:
    now = now or datetime.now(timezone.utc)

    def work(r):
        out = []
        for number, level, priority, status, wf, created, ctype, safe, cid in r.fetch(
                "recent_complaints", Q["recent_complaints"], {"start": now - timedelta(days=days)}):
            out.append({"ticket_ref": number, "level": level, "priority": priority, "status": status,
                        "workflow_status": wf, "created_at": created.isoformat() if created else None,
                        "complaint_type": ctype, "safe_status": safe, "conversation_id": cid})
        return out

    return reader.run(work)


# --- the weekly review sample ------------------------------------------------------

CHECKLIST = (
    "Right flow for what the client asked?",
    "Any wrong, invented or out-of-place reply?",
    "Anything a client would find confusing or cold?",
    "Was a human needed, and did the handover happen at the right moment?",
)
_NOT_A_HUMAN_HANDOVER = ("agent_takeover", "agent_pause_expired", "agent_resolved", "ticket_raised",
                         "dispute_escalation")


def review_sample(reader, *, start: datetime, end: datetime, sample: int = 15, seed: int = 1) -> dict:
    """~15 chats, a mix of completed, dropped, complaints and handovers, masked."""
    p = {"start": start, "end": end}

    def work(r):
        chats = {row[0]: {"id": row[0], "customer_name": row[1] or "", "service_type": row[2],
                          "status": row[3], "inbound": int(row[4] or 0), "last_in": row[5], "last_bot": row[6]}
                 for row in r.fetch("bot_chats", Q["bot_chats"], p)}
        tickets = defaultdict(list)
        for cid, number, services, level, status, info in r.fetch("chat_tickets", Q["chat_tickets"], p):
            tickets[cid].append({"ticket_number": number, "service_type": list(services or []),
                                 "complaint_level": level, "status": status, "captured_info": info or {}})
        handovers = defaultdict(list)
        for cid, reason in r.fetch("chat_handovers", Q["chat_handovers"], p):
            handovers[cid].append(reason or "unknown")
        buckets: dict[str, list[int]] = {"complaint": [], "handover": [], "completed": [], "dropped": [], "other": []}
        for cid, chat in chats.items():
            tks = tickets.get(cid, [])
            if any(t["complaint_level"] for t in tks):
                buckets["complaint"].append(cid)
            elif any(h not in _NOT_A_HUMAN_HANDOVER for h in handovers.get(cid, [])):
                buckets["handover"].append(cid)
            elif tks:
                buckets["completed"].append(cid)
            elif chat["last_bot"] and (chat["last_in"] is None or chat["last_bot"] > chat["last_in"]):
                buckets["dropped"].append(cid)
            else:
                buckets["other"].append(cid)
        rng = random.Random(seed)
        quota = {"completed": 5, "dropped": 4, "complaint": 3, "handover": 3}
        chosen: list[tuple[str, int]] = []
        for kind, n in quota.items():
            ids = sorted(buckets[kind])
            rng.shuffle(ids)
            chosen += [(kind, cid) for cid in ids[:n]]
        if len(chosen) < sample:
            taken = {c for _, c in chosen}
            rest = [cid for kind in buckets for cid in sorted(buckets[kind]) if cid not in taken]
            rng.shuffle(rest)
            chosen += [("other", cid) for cid in rest[: sample - len(chosen)]]
        chosen = chosen[:sample]
        ids = [cid for _, cid in chosen]
        messages = defaultdict(list)
        if ids:
            for cid, direction, is_bot, sent_by, body, created in r.fetch("messages", Q["messages"], {**p, "ids": ids}):
                messages[cid].append({"direction": direction, "is_bot": bool(is_bot), "sent_by": sent_by,
                                      "body": body or "", "created_at": created})
        out_chats = []
        for kind, cid in chosen:
            chat = chats[cid]
            names = [chat["customer_name"]]
            for t in tickets.get(cid, []):
                names += rdb.names_in_ticket(t["captured_info"])
            lines = []
            for m in messages.get(cid, []):
                if m["direction"] == "inbound":
                    who = "CLIENT"
                elif m["is_bot"]:
                    who = "CLAIRE"
                elif m["sent_by"] == "whatsapp_auto":
                    who = "AUTO-REPLY"
                else:
                    who = "STAFF"
                lines.append({"who": who, "at": m["created_at"].isoformat() if m["created_at"] else None,
                              "text": rdb.mask_all(m["body"], names)[:600]})
            out_chats.append({
                "conversation_id": cid, "kind": kind, "service_type": chat["service_type"],
                "tickets": [{"ticket_ref": t["ticket_number"], "service_type": t["service_type"],
                             "complaint_level": t["complaint_level"], "status": t["status"]} for t in tickets.get(cid, [])],
                "handovers": handovers.get(cid, []), "messages": lines,
            })
        return {"start": start.isoformat(), "end": end.isoformat(), "total_chats": len(chats),
                "buckets": {k: len(v) for k, v in buckets.items()}, "checklist": list(CHECKLIST),
                "chats": out_chats}

    return reader.run(work)


def render_review(data: dict) -> str:
    """The sample as markdown (scripts/weekly_review.py writes this file)."""
    lines = [f"# Weekly chat review sample, {data['start'][:10]} to {data['end'][:10]}", "",
             f"Chats the bot took part in: {data['total_chats']} "
             f"({', '.join(f'{k} {v}' for k, v in data['buckets'].items())}). "
             f"Sample: {len(data['chats'])}. Numbers, emails and names are masked; the chat ids are internal.", "",
             "For each chat, tick the checklist and note anything to fix in the last line.", ""]
    for n, chat in enumerate(data["chats"], 1):
        tks = ", ".join(f"{t['ticket_ref']} ({'/'.join(t['service_type'])}"
                        f"{', ' + t['complaint_level'] if t['complaint_level'] else ''}, {t['status']})"
                        for t in chat["tickets"]) or "none"
        lines += [f"## {n}. Chat {chat['conversation_id']} - {chat['kind']}", "",
                  f"service: {chat['service_type'] or '-'}  tickets: {tks}  "
                  f"handovers: {', '.join(chat['handovers']) or 'none'}", ""]
        for m in chat["messages"]:
            when = (m["at"] or "")[5:16].replace("T", " ")
            lines.append(f"- {when} {m['who']}: {m['text'].replace(chr(10), ' / ')}")
        lines += ["", *[f"- [ ] {item}" for item in data["checklist"]], "- Notes: ", ""]
    return "\n".join(lines) + "\n"
