"""ADLC hardening (2026-12-21): the event log, the monitoring API, the report scripts,
the approvals log and the pre-deploy gate, offline.

    python scripts/selfcheck_adlc.py

Runs the real event-log module with the database insert faked, the real FastAPI
app with MONITOR_API_KEY set and a FakeReader behind the monitoring routes, the
stats functions over canned rows, approvals.py over a sample, and
scripts/predeploy.sh with its suites replaced by `true`/`false` to prove the exit
codes. No network. Exit 1 on any failure.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import no_network  # noqa: E402,F401 - first: this suite cannot reach production

from app.config import settings  # noqa: E402
from app.monitor import reader as rdb  # noqa: E402
from app.monitor import stats  # noqa: E402
from app.services import monitor_events as ev  # noqa: E402
from app.utils import mask_phone, mask_text  # noqa: E402

import approvals  # noqa: E402

REPO = Path(__file__).resolve().parents[1]
results: list[tuple[str, bool, str]] = []
PHONE = "+6590001234"
LONG_DIGITS = re.compile(r"\d{7,}")


def check(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, bool(ok), detail))


# --- masking --------------------------------------------------------------------

def test_masking() -> None:
    check("mask_phone keeps the country code and the last four digits",
          mask_phone(PHONE) == "+65••••1234" and mask_phone("917970027379") == "+91••••••7379", mask_phone(PHONE))
    text = f"call {PHONE} or 9123 4567, mail a.b@example.com, NRIC S1234567A, ref CB-2026-0123, fee $1,688, 2 weeks"
    out = mask_text(text)
    check("mask_text hides numbers, emails and NRICs", "0001234" not in out and "example.com" not in out
          and "S1234567A" not in out and "9123 4567" not in out, out)
    check("mask_text keeps the ticket reference, money and short numbers",
          "CB-2026-0123" in out and "$1,688" in out and "2 weeks" in out, out)


# --- the event log --------------------------------------------------------------

async def test_events() -> None:
    from app.db.supabase import db

    ev.reset_for_tests()
    written: list[dict] = []

    async def slow_insert(table, row):
        await asyncio.sleep(0.4)
        written.append({"table": table, **row})
        return row

    with patch.object(settings, "monitor_events_enabled", True), patch.object(db, "insert", new=slow_insert):
        t0 = time.monotonic()
        ok = ev.record(ev.SEND_FAILED, conversation_id=26, reason=f"reply not delivered: WhapiError to {PHONE}",
                       details={"error": "WhapiError", "note": f"client {PHONE} mail a@b.com"})
        elapsed = time.monotonic() - t0
        bad = ev.record("not_a_type", conversation_id=1, reason="x")
        once1 = ev.record_once(ev.HEALTH_FAIL, "health_fail", reason="degraded: database")
        once2 = ev.record_once(ev.HEALTH_FAIL, "health_fail", reason="degraded: database")
        check("events: record() returns at once while the insert takes 0.4s", ok and elapsed < 0.1, f"{elapsed:.3f}s")
        check("events: an unknown type is refused", not bad)
        check("events: record_once writes once per window", once1 and not once2)
        await ev.drain()
    check("events: two rows written to cb_bot_events", len(written) == 2 and all(r["table"] == "cb_bot_events" for r in written),
          str(len(written)))
    row = written[0]
    check("events: the row carries type, conversation, masked reason, masked details; no phone or email",
          row["type"] == "send_failed" and row["conversation_id"] == 26 and "0001234" not in json.dumps(row)
          and "a@b.com" not in json.dumps(row) and "+65••••1234" in row["reason"] and row["details"]["error"] == "WhapiError",
          json.dumps(row)[:300])

    # the insert fails (table not applied): one ERROR, no retry, no exception
    ev.reset_for_tests()
    attempts = {"n": 0}

    async def failing(table, row):
        attempts["n"] += 1
        raise RuntimeError("relation cb_bot_events does not exist")

    records: list[logging.LogRecord] = []

    class Catch(logging.Handler):
        def emit(self, record):
            records.append(record)

    handler = Catch()
    logging.getLogger("app.services.monitor_events").addHandler(handler)
    try:
        with patch.object(settings, "monitor_events_enabled", True), patch.object(db, "insert", new=failing):
            ev.record(ev.BOT_ERROR, conversation_id=5, reason="unhandled exception in turn: KeyError")
            ev.record(ev.BOT_ERROR, conversation_id=6, reason="again")
            await ev.drain()
    finally:
        logging.getLogger("app.services.monitor_events").removeHandler(handler)
    errors = [r for r in records if r.levelno >= logging.ERROR]
    check("events: a failed insert is one ERROR per window, no retry, the turn unaffected",
          attempts["n"] == 2 and len(errors) == 1 and ev.stats["failed"] == 2, f"attempts={attempts['n']} errors={len(errors)}")

    ev.reset_for_tests()
    with patch.object(settings, "monitor_events_enabled", False), patch.object(db, "insert", new=slow_insert):
        off = ev.record(ev.SEND_FAILED, conversation_id=1, reason="x")
        await ev.drain()
    check("events: MONITOR_EVENTS_ENABLED=false writes nothing", not off and ev.stats["recorded"] == 0)

    # the hooks
    from app.api import webhook as _wh
    fired: list[tuple] = []
    with patch.object(ev, "record", side_effect=lambda kind, **kw: fired.append((kind, kw)) or True), \
            patch.object(_wh.handover_service, "to_human", new=AsyncMock(return_value={})):
        await _wh._fail_over_to_human({"id": 26, "customer_number": PHONE.lstrip("+")}, "unhandled exception in turn: KeyError")
    check("hook: a turn exception fires one bot_error event with the reason",
          [k for k, _ in fired] == [ev.BOT_ERROR] and "KeyError" in fired[0][1]["reason"], str(fired))

    from app.services import complaint_case as cc
    fired.clear()
    conv = {"id": 31, "customer_number": PHONE.lstrip("+")}
    with patch.object(ev, "record", side_effect=lambda kind, **kw: fired.append((kind, kw)) or True), \
            patch.object(cc.ticket_service, "create", new=AsyncMock(return_value={"id": "t1", "ticket_number": "CB-2026-0777"})), \
            patch.object(cc, "_mirror", new=AsyncMock()), patch.object(cc.assignment_service, "COMPLAINT_ASSIGN_CSO", False):
        await cc.raise_ticket(conv, {"level": "P1", "complaint_type": "physical"}, "she hit me", contact_type="candidate",
                              whatsapp_number=PHONE, whatsapp_name="")
        await cc.raise_ticket(conv, {"level": "P3", "complaint_type": "verbal"}, "she scolded me", contact_type="candidate",
                              whatsapp_number=PHONE, whatsapp_name="")
    check("hook: complaint tickets fire complaint_p1 / complaint_p3 with the reference",
          [k for k, _ in fired] == ["complaint_p1", "complaint_p3"] and fired[0][1]["ticket_ref"] == "CB-2026-0777"
          and "0001234" not in json.dumps(fired, default=str), str(fired)[:200])

    from app.services import handover as _ho
    fired.clear()
    with patch.object(ev, "record", side_effect=lambda kind, **kw: fired.append((kind, kw)) or True), \
            patch.object(_ho.db, "insert", new=AsyncMock(return_value={})):
        await _ho._log(26, _ho.BOT_TO_HUMAN, _ho.REASON_BOT_ERROR, ticket_id=None)
    check("hook: every handover row fires a handover event with its reason",
          fired and fired[0][0] == ev.HANDOVER and fired[0][1]["reason"] == "bot_error", str(fired))

    from app.services import ticket as _tk
    fired.clear()

    async def insert_numbered(table, row, *, number_field, next_number):
        return {**row, "id": "t9", number_field: "CB-2026-0909"}

    with patch.object(ev, "record", side_effect=lambda kind, **kw: fired.append((kind, kw)) or True), \
            patch.object(_tk.db, "insert_numbered", new=insert_numbered):
        await _tk.create(conversation={"id": 40, "contact_type": "employer"}, service_type="renewal",
                         captured_info={}, assigned_agent_id=None, assignment_rule="none")
    check("hook: a created ticket fires ticket_raised with the reference and service",
          fired and fired[0][0] == ev.TICKET_RAISED and fired[0][1]["ticket_ref"] == "CB-2026-0909"
          and fired[0][1]["details"]["service"] == "renewal", str(fired)[:200])

    from app.api import health as _health

    class Req:
        headers: dict = {}
        client = None

    fired.clear()
    with patch.object(ev, "record_once", side_effect=lambda kind, key, **kw: fired.append((kind, kw)) or True), \
            patch.object(_health.db, "healthcheck", new=AsyncMock(return_value=False)), \
            patch.object(_health, "_whapi_channel_ok", new=AsyncMock(return_value=True)), \
            patch.object(settings, "whapi_api_token", "x"):
        body = await _health.readiness(Req())
    check("hook: a degraded health check records health_fail (once per window) naming the failing check",
          body["status"] == "degraded" and fired and fired[0][0] == ev.HEALTH_FAIL and "database" in fired[0][1]["reason"],
          str(fired)[:200])


# --- model pinning ----------------------------------------------------------------

def test_pinning() -> None:
    def pinned(slug: str) -> bool:
        with patch.object(settings, "openrouter_model", slug):
            return settings.model_is_pinned

    check("pinning: a versioned slug is pinned, an alias is not",
          pinned("openai/gpt-5.6-luna") and pinned("moonshotai/kimi-k3") and pinned("anthropic/claude-sonnet-5")
          and not pinned("~openai/gpt-luna-latest") and not pinned("openai/gpt-luna-latest") and not pinned(""))
    main_src = (REPO / "app" / "main.py").read_text(encoding="utf-8")
    check("pinning: the model id is logged at startup and an alias refused in production",
          "LLM model: %s" in main_src and "model_is_pinned" in main_src and "raise RuntimeError(message)" in main_src)
    check("pinning: startup records a startup event with the version and model",
          "monitor_events.STARTUP" in main_src)


# --- the stats over a fake database -------------------------------------------------

def _day_rows(day: date) -> dict:
    start, _ = rdb.day_bounds(day)
    t = lambda m: start + timedelta(minutes=m)  # noqa: E731
    return {
        "conversations": [(7,)],
        "bot_replies": [(19,)],
        "intakes_started": [("new_hiring", 3), ("renewal", 1), ("junk", 2)],
        "tickets": [("new_hiring", None, 2), ("renewal", None, 1), ("dispute_assault", "P1", 1), ("dispute_salary", "P3", 2)],
        "confirm_lists": [(101, t(10)), (102, t(20)), (103, t(30))],
        "tickets_by_conversation": [(101, t(12)), (103, t(5))],
        "handovers": [("agent_takeover", 4), ("bot_error", 1), ("ticket_raised", 2)],
        "reply_times": [(101, t(1), t(1) + timedelta(seconds=20)), (102, t(2), t(2) + timedelta(seconds=40)),
                        (103, t(3), None), (104, t(4), t(4) + timedelta(seconds=5000))],
        "events_by_type": [("send_failed", 2), ("startup", 1)],
    }


def test_daily() -> None:
    day = date(2026, 12, 20)
    reader = rdb.FakeReader(_day_rows(day))
    data = stats.gather_day(reader, day)
    text = stats.render_day(data)
    check("daily: counts (chats 7, replies 19, started new_hiring 3, completed 3, complaints P1 1 P3 2, failed sends 2)",
          data["conversations"] == 7 and data["bot_replies"] == 19 and data["intakes_started"] == {"new_hiring": 3, "renewal": 1}
          and data["intakes_completed"] == {"new_hiring": 2, "renewal": 1}
          and data["complaints"] == {"P1": 1, "P2": 0, "P3": 2, "P4": 0} and data["failed_sends"] == 2, str(data))
    check("daily: drop-offs = lists with no ticket after them (102 none, 103 ticket before the list)",
          data["confirm_lists"] == 3 and data["confirm_dropoffs"] == 2, str(data["confirm_dropoffs"]))
    check("daily: handovers by reason and bot errors", data["handovers"]["agent_takeover"] == 4 and data["bot_errors"] == 1)
    check("daily: reply time ignores no-reply and >10 min (avg of 20 and 40)",
          data["reply_seconds_avg"] == 30.0 and data["replies_measured"] == 2, str(data["reply_seconds_avg"]))
    check("daily: the report has no phone number, email or message text", not LONG_DIGITS.search(text) and "@" not in text
          and "Here's what I have" not in text, text[:200])
    check("daily: every query was a SELECT (FakeReader asserts)", set(reader.asked) >= {"conversations", "tickets", "handovers"})
    # the events table missing must not take the summary down
    broken = rdb.FakeReader(_day_rows(day))
    real_fetch = broken.fetch

    def fetch(name, sql, params):
        if name == "events_by_type":
            raise RuntimeError("relation cb_bot_events does not exist")
        return real_fetch(name, sql, params)

    broken.fetch = fetch  # type: ignore[method-assign]
    data2 = stats.gather_day(broken, day)
    check("daily: with cb_bot_events unapplied the summary still answers (failed sends 0)",
          data2["conversations"] == 7 and data2["failed_sends"] == 0)


def _week_rows() -> tuple[dict, datetime, datetime]:
    end = datetime(2026, 12, 21, 4, tzinfo=timezone.utc)
    start = end - timedelta(days=7)
    t = lambda h: start + timedelta(hours=h)  # noqa: E731
    rows = {
        "bot_chats": [
            (1, "Bella Tan", "new_hiring", "open", 5, t(10), t(11)),
            (2, "Mr Lim", "renewal", "open", 2, t(20), t(21)),
            (3, "Siti", None, "open", 3, t(30), t(31)),
            (4, "", "home_leave", "open", 1, t(40), t(39)),
        ],
        "chat_tickets": [(1, "CB-2026-0101", ["new_hiring"], None, "open", {"details": {"full_name": "Bella Tan", "helper_name": "Rosa"}}),
                         (3, "CB-2026-0103", ["dispute_assault"], "P1", "open", {"details": {"full_name": "Siti"}})],
        "chat_handovers": [(4, "bot_error"), (1, "ticket_raised")],
        "messages": [
            (1, "inbound", False, "customer", f"hi I am Bella Tan, call me at {PHONE}, mail bella@example.com", t(10)),
            (1, "outbound", True, "bot", "Thanks, Bella. Is this for Rosa? Your reference is CB-2026-0101.", t(10.1)),
            (2, "inbound", False, "customer", "renew permit", t(20)),
            (2, "outbound", True, "bot", "May I know your name?", t(21)),
            (3, "inbound", False, "customer", "she hit me, my name is Siti", t(30)),
            (3, "outbound", True, "bot", "Are you safe right now?", t(30.1)),
            (3, "outbound", False, "agent", "Hello Siti, this is Shirley", t(31)),
            (3, "outbound", False, "whatsapp_auto", "Thank you for contacting Ming Hwee Agency!", t(31.1)),
            (4, "inbound", False, "customer", "home leave for my helper S1234567A", t(40)),
        ],
    }
    return rows, start, end


def test_weekly() -> None:
    rows, start, end = _week_rows()
    reader = rdb.FakeReader(rows)
    data = stats.review_sample(reader, start=start, end=end, sample=15, seed=1)
    kinds = {c["conversation_id"]: c["kind"] for c in data["chats"]}
    check("weekly: the four chats land in their buckets",
          kinds == {1: "completed", 2: "dropped", 3: "complaint", 4: "handover"}, str(kinds))
    text = stats.render_review(data) + json.dumps(data)
    check("weekly: numbers, emails, NRICs masked and every held name replaced (file and JSON)",
          "0001234" not in text and "example.com" not in text and "S1234567A" not in text
          and "Bella" not in text and "Rosa" not in text and "Siti" not in text and "[name]" in text, text[:300])
    md = stats.render_review(data)
    check("weekly: the reference and the checklist survive", "CB-2026-0101" in md and "Right flow" in md
          and md.count("- [ ]") == 4 * len(data["chats"]))
    who = {m["who"] for c in data["chats"] for m in c["messages"]}
    check("weekly: lines labelled CLIENT / CLAIRE / STAFF / AUTO-REPLY", who == {"CLIENT", "CLAIRE", "STAFF", "AUTO-REPLY"}, str(who))


# --- the monitoring API --------------------------------------------------------------

async def test_api() -> None:
    import httpx

    from app import main as app_main
    from app.api import health as _health
    from app.db.supabase import db
    from app.monitor import router as mrouter

    day = date(2026, 12, 20)
    rows, start, end = _week_rows()
    rows.update(_day_rows(day))
    now = datetime.now(timezone.utc)
    rows["events"] = [("e1", now, "send_failed", 26, None, None, "reply not delivered: WhapiError", {"error": "WhapiError"}),
                      ("e2", now, "complaint_p1", 31, "CB-2026-0777", "P1", "complaint raised (physical)", {})]
    rows["daily_series"] = [(date(2026, 12, 20), 7, 19, 3, 3, 1, 7), (date(2026, 12, 21), 2, 5, 0, 0, 0, 1)]
    rows["last_inbound"] = [(now,)]
    rows["last_bot_reply"] = [(now,)]
    rows["last_startup"] = [(now, {"version": "0.1.0"})]
    rows["open_complaints"] = [("P1", 1), ("P3", 2)]
    rows["recent_complaints"] = [("CB-2026-0777", "P1", "high", "open", "escalated", now, "physical", "not_safe", 31)]
    fake = rdb.FakeReader(rows)

    with patch.object(settings, "monitor_api_key", "k" * 32), patch.object(settings, "supabase_db_url", "postgres://fake"), \
            patch.object(mrouter, "_reader", new=lambda: fake), \
            patch.object(db, "healthcheck", new=AsyncMock(return_value=True)), \
            patch.object(_health, "_whapi_channel_ok", new=AsyncMock(return_value=True)):
        app = app_main.create_app()
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            head = {"X-Monitor-Key": "k" * 32}
            r = await client.get("/internal/monitor/status")
            check("api: no key -> 401", r.status_code == 401, str(r.status_code))
            r = await client.get("/internal/monitor/status", headers={"X-Monitor-Key": "wrong"})
            check("api: wrong key -> 401", r.status_code == 401)
            r = await client.get("/internal/monitor/status", headers=head)
            body = r.json()
            check("api: status carries version, model, checks, open complaints and last message times",
                  r.status_code == 200 and body["version"] and body["model"] == settings.openrouter_model
                  and body["checks"]["database"] is True and body["open_complaints"]["P1"] == 1
                  and body["last_inbound_at"], json.dumps(body)[:300])
            r = await client.get("/internal/monitor/summary", params={"date": "2026-12-20"}, headers=head)
            check("api: summary for a day", r.status_code == 200 and r.json()["conversations"] == 7
                  and r.json()["failed_sends"] == 2, r.text[:200])
            r = await client.get("/internal/monitor/summary", params={"date": "nope"}, headers=head)
            check("api: a bad date -> 400", r.status_code == 400)
            r = await client.get("/internal/monitor/events", params={"type": "send_failed"}, headers=head)
            check("api: events filtered by type, masked", r.status_code == 200 and r.json()["count"] == 2
                  and "0001234" not in r.text, r.text[:200])
            r = await client.get("/internal/monitor/events", params={"type": "bogus"}, headers=head)
            check("api: an unknown event type -> 400", r.status_code == 400)
            r = await client.get("/internal/monitor/trends", params={"days": 7}, headers=head)
            check("api: trends series", r.status_code == 200 and len(r.json()["series"]) == 2
                  and r.json()["series"][0]["conversations"] == 7, r.text[:200])
            r = await client.get("/internal/monitor/complaints", headers=head)
            check("api: complaints list", r.status_code == 200 and r.json()["complaints"][0]["ticket_ref"] == "CB-2026-0777")
            r = await client.get("/internal/monitor/review-sample", params={"seed": 1}, headers=head)
            check("api: review sample is masked JSON", r.status_code == 200 and r.json()["total_chats"] == 4
                  and "0001234" not in r.text and "Bella" not in r.text and "[name]" in r.text, r.text[:200])
            r = await client.get("/internal/monitor/approvals", headers=head)
            check("api: approvals served from the generated JSON", r.status_code == 200 and "pending" in r.json())
            check("api: every query ran through the fake reader as a SELECT (no write)", len(fake.asked) >= 10)
    # no key: the routes do not exist
    with patch.object(settings, "monitor_api_key", ""):
        app = app_main.create_app()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            r = await client.get("/internal/monitor/status", headers={"X-Monitor-Key": "k" * 32})
            check("api: MONITOR_API_KEY empty -> 404, route not registered", r.status_code == 404)


# --- approvals --------------------------------------------------------------------

def test_approvals() -> None:
    sample = (
        "## Section A\n\nSome text. PENDING THOMAS APPROVAL: \"May I know your name?\" and `FOO_SWITCH`.\n\n"
        "## Section B\n\n| row | wording | PENDING THOMAS APPROVAL |\n\nAPPROVED. Sent as two messages (`BAR_ENABLED`).\n\n"
        "A line about `ticket.APPROVED_PAIRS_WIRED` which is not an approval.\n"
    )
    items = approvals.entries(sample)
    check("approvals: three entries, two pending, one approved, APPROVED_PAIRS is not one",
          len(items) == 3 and sum(e.status == "pending" for e in items) == 2 and items[2].status == "approved",
          str([(e.section, e.status) for e in items]))
    check("approvals: switch and wording extracted", items[0].switches == ["FOO_SWITCH"]
          and items[0].wording == ["May I know your name?"] and items[2].switches == ["BAR_ENABLED"], str(items[0]))
    real = approvals.entries()
    check("approvals: prompt.md has pending lines and the log renders them",
          sum(e.status == "pending" for e in real) >= 10 and "| pending |" in approvals.render(real), str(len(real)))
    current = (REPO / "docs" / "APPROVALS.md").read_text(encoding="utf-8") if (REPO / "docs" / "APPROVALS.md").exists() else ""
    current_json = approvals.OUT_JSON.read_text(encoding="utf-8") if approvals.OUT_JSON.exists() else ""
    check("approvals: docs/APPROVALS.md and app/monitor/approvals.json are current (run python scripts/approvals.py)",
          current == approvals.render(real) and current_json == approvals.render_json(real))


# --- the gate's exit codes ---------------------------------------------------------

def test_gate() -> None:
    bash = shutil.which("bash")
    if not bash:
        check("gate: bash available to run predeploy.sh", False, "bash not found")
        return
    script = REPO / "scripts" / "predeploy.sh"

    def run(suites: str, eval_cmd: str, *args: str) -> tuple[int, str]:
        env = {**os.environ, "PREDEPLOY_SUITES": suites, "PREDEPLOY_EVAL_CMD": eval_cmd}
        proc = subprocess.run([bash, str(script), *args], capture_output=True, text=True, env=env,
                              cwd=str(REPO), timeout=120)
        return proc.returncode, proc.stdout + proc.stderr

    code, out = run("true;true", "true")
    check("gate: all suites and the eval pass -> exit 0 with PASS", code == 0 and "RESULT: PASS" in out, out[-300:])
    code, out = run("true;false", "true")
    check("gate: one offline suite fails -> exit 1", code == 1 and "RESULT: FAIL" in out, out[-300:])
    code, out = run("true", "false")
    check("gate: the eval fails -> exit 1", code == 1 and "FAIL  eval set" in out, out[-300:])
    code, out = run("true", "false", "--skip-eval")
    check("gate: --skip-eval ignores the eval -> exit 0", code == 0 and "SKIP  eval set" in out, out[-300:])
    check("gate: the pending-approvals count is a WARN line", "WARN  wording lines still PENDING" in out)
    code, out = run("true", "true", "--bogus")
    check("gate: an unknown argument exits 2", code == 2)


async def main() -> int:
    test_masking()
    await test_events()
    test_pinning()
    test_daily()
    test_weekly()
    await test_api()
    test_approvals()
    test_gate()
    failed = 0
    for name, ok, detail in results:
        print(("PASS  " if ok else "FAIL  ") + name + (f"  [{detail}]" if detail and not ok else ""))
        failed += not ok
    print(f"\n{len(results) - failed} of {len(results)} pass")
    print("ALL PASS" if not failed else f"{failed} FAILED")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(no_network.exit_code(asyncio.run(main())))
