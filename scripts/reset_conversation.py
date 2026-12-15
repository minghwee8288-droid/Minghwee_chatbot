"""Hand a conversation back to the bot, for repeat testing.

    python scripts/reset_conversation.py +917970027379
    python scripts/reset_conversation.py +917970027379 --keep-history
    python scripts/reset_conversation.py +917970027379 --wipe-lead

FULL CLEAR (RESET_FULL_CLEAR_ENABLED, default on; set it to false for the older
reset below, exactly as before): every row linked to the number, deleted children
first in ONE transaction -- the conversation's messages, tickets, handovers,
summary and checkpoint, AND every lead on the number with its whole subtree
(matching-engine profiles and runs, case links, notes, activities, flags...).
See scripts/full_clear_plan.json. A row shared with something else is kept and
only unlinked; a lead another conversation holds is left in place. Without
--yes it only prints what it would do. A JSON backup of every touched row is
written to --backup-dir (default ../Minghwee_backups/resets, outside the repo).
Needs SUPABASE_DB_URL. Refuses a number not in BOT_ALLOWED_NUMBERS unless
--allow-any-number.

By default this is a full clean slate for ONE conversation: its stored messages,
tickets and handovers are deleted, bot_status goes back to 'bot_active', the
identity fields are cleared and a fresh LangGraph thread is started.

Every delete is filtered by the conversation_id resolved from the phone number
you passed, so no other number is ever in range and no table is ever emptied.
``cleared wp_chat_messages (92 row(s))`` means 92 rows on that one conversation.

Deleting the messages is the part that actually matters. The bot does not read
its memory out of the LangGraph checkpoint alone — every turn rebuilds
``history_text`` from the last ``history_limit`` messages of wp_chat_messages
(20 by default, see app/services/message.py) and it does not care which thread
they belong to. A new thread id on its own leaves the whole previous test
sitting there, so the bot picks the old enquiry up as if nothing had happened.

That transcript is also the portal's, which is why this is TEST NUMBERS ONLY.

This also deletes the conversation's old LangGraph checkpoint rows
(cb_checkpoints / cb_checkpoint_blobs / cb_checkpoint_writes, keyed by thread_id) —
without it, resetting the conversation row still leaves collected_info,
asked_field_counts and everything else the checkpointer tracked sitting under
the abandoned thread id forever. Harmless to the next run, which gets a fresh
thread id either way, but it is real state from a "deleted" conversation still
sitting in the database, and it accumulates by one orphaned thread per reset.

``--keep-history`` deletes nothing: the transcript, tickets and handovers all
stay, and only the routing state is reset. Use it to test how the bot resumes an
existing thread. ``--keep-tickets`` is accepted as a synonym.

``--wipe-lead`` additionally deletes this number's ``leads_candidate`` row.
That table is keyed by phone and has no conversation_id, so the ordinary wipe
above cannot reach it — and §1B makes a lead permanent, so without this the
second test run is always a returning client and the first-contact flow cannot
be tested twice. Left off by default.

``leads`` is NEVER touched, with or without the flag. The employer lead table
holds real sales pipeline the team works from, and a test number colliding with
it is not a reason to delete a row nobody can get back. If an employer lead is
genuinely in the way, delete it by hand knowing what it is.

TEST NUMBERS ONLY — this deletes rows the WhatsApp portal also owns.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import settings  # noqa: E402
from app.db.supabase import db  # noqa: E402
from app.services import conversation as conversation_service  # noqa: E402
from app.services import lead as lead_service  # noqa: E402
from app.utils import digits_only, normalize_phone  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
import full_clear  # noqa: E402

# RESET_FULL_CLEAR_ENABLED, default on. 'false' runs the older per-table reset
# below, unchanged.
FULL_CLEAR = os.environ.get("RESET_FULL_CLEAR_ENABLED", "true").strip().lower() != "false"
DEFAULT_BACKUP_DIR = Path(__file__).resolve().parents[2] / "Minghwee_backups" / "resets"

# Deleted child-first: cb_handovers and cb_tickets reference the conversation,
# and cb_handovers rows point at a ticket. wp_chat_messages last — nothing
# references it, and it is the one the bot actually reads back.
#
# Every one of these is deleted with .eq("conversation_id", cid) below. There is
# no unscoped delete in this file, and there must never be one: wp_chat_messages
# is the portal's transcript table for every client, not just the test numbers.
WIPE_TABLES = ("cb_handovers", "cb_tickets", "wp_chat_messages")

# LangGraph's own tables, all keyed by thread_id. The cb_ prefix is ours: the
# library hardcodes unprefixed names and app/graph/checkpointer.py rewrites them,
# so these must stay in step with _NAMES over there. Created over a raw psycopg
# connection, not through the Supabase project — so they are not necessarily in
# PostgREST's schema cache and db.table(...) is not a reliable way to reach them.
# This script connects to SUPABASE_DB_URL directly instead, the same DSN the
# checkpointer itself uses.
CHECKPOINT_TABLES = ("cb_checkpoints", "cb_checkpoint_blobs", "cb_checkpoint_writes")


async def _count(table: str, conversation_id: int) -> int:
    """How many rows this conversation owns in one table.

    An exact server-side count rather than len(rows): a long-running test number
    can hold more messages than any page limit would return, and a reported "500
    row(s)" on a delete that actually removed 900 is the kind of thing you only
    notice much later.
    """
    result = await db.execute(
        db.table(table)
        .select("id", count="exact")
        .eq("conversation_id", conversation_id)
        .limit(1)
    )
    return result.count or 0


def _wipe_checkpoints(thread_id: str | None) -> None:
    """Delete the abandoned thread's rows from LangGraph's checkpoint tables.

    Synchronous on purpose: psycopg's async mode cannot run on Windows'
    default ProactorEventLoop (see run.py), and a one-off CLI script has no
    reason to fight that for a handful of DELETEs. A plain blocking connect
    is instant here — nothing else is running concurrently.
    """
    if not thread_id:
        return
    if not settings.supabase_db_url:
        print("  SUPABASE_DB_URL not set — checkpoints are in-memory only, nothing to clear")
        return

    import psycopg

    try:
        with psycopg.connect(settings.supabase_db_url, autocommit=True) as conn:
            with conn.cursor() as cur:
                total = 0
                for table in CHECKPOINT_TABLES:
                    cur.execute(f"DELETE FROM {table} WHERE thread_id = %s", (thread_id,))
                    total += cur.rowcount
                print(f"  cleared LangGraph checkpoint for thread {thread_id} ({total} row(s))")
                # Its rows are gone, so a record of it is too. Only this thread's:
                # an older replaced thread still has rows, and its record is what
                # lets pruning find them. The table may not be applied yet.
                cur.execute("SELECT to_regclass('public.cb_replaced_threads')")
                if cur.fetchone()[0]:
                    cur.execute("DELETE FROM cb_replaced_threads WHERE thread_id = %s", (thread_id,))
    except Exception as exc:  # noqa: BLE001 - an uninitialised checkpointer must not block the reset
        print(f"  could not clear checkpoint rows for thread {thread_id}: {exc}")


async def _wipe_candidate_lead(phone: str) -> None:
    """Delete this number's leads_candidate row, if it has one.

    Deliberately narrow: find_by_phone is asked for the candidate table by name,
    so an employer lead on the same number is found by nothing here and cannot
    be deleted by accident.
    """
    lead = await lead_service.find_by_phone(phone, lead_service.CANDIDATE)
    if not lead:
        print("  no leads_candidate row for this number")
        return
    await db.execute(
        db.table(lead_service.CANDIDATE_TABLE).delete().eq("id", lead["id"])
    )
    print(f"  cleared leads_candidate ({lead.get('lead_number')} — {lead.get('full_name')})")


def _backup_dir() -> Path:
    for arg in sys.argv:
        if arg.startswith("--backup-dir="):
            return Path(arg.split("=", 1)[1])
    return DEFAULT_BACKUP_DIR


def _full_clear(phone: str, conversation: dict | None, *, apply: bool, backup_dir: Path) -> None:
    """Preview, or run, the full clear in one transaction. Prints table + count only."""
    import psycopg

    cid = conversation["id"] if conversation else None
    ctx = {
        "conv": cid,
        "thread": (conversation or {}).get("langgraph_thread_id"),
        "tenant": settings.tenant_id,
        "tail8": digits_only(phone)[-8:],
        "new_thread": conversation_service.new_thread_id(cid) if cid is not None else None,
    }
    with psycopg.connect(settings.supabase_db_url) as conn:
        with conn.cursor() as cur:
            if not apply:
                conn.execute("SET TRANSACTION READ ONLY")
                plan = full_clear.prepare(cur, ctx)
                conn.rollback()
            else:
                with conn.transaction():
                    plan = full_clear.run(cur, ctx)
    verb = "cleared" if apply else "would clear"
    print(f"conversation {cid if cid is not None else '(none)'}: {verb}")
    for item in plan["items"]:
        how = "deleted" if item["action"] == "delete" else (
            f"unlinked {item['column']} (shared, row kept)" if item["action"] == "unlink" else "updated")
        print(f"  {item['table']:<30} {item['count']:>6}  {how}")
    for b in plan["blocked"]:
        print(f"  lead {b['id']} left in place: {b['reason']}")
    if not apply:
        print("Nothing changed. Run again with --yes to clear.")
        return
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out = backup_dir / f"reset-backup-conversation-{cid if cid is not None else 'none'}-{stamp}.json"
    out.write_text(json.dumps({"cleared_at": stamp, "tables": plan["backup"]}, default=str, indent=1), encoding="utf-8")
    print(f"  backup: {out}")
    print("  -> bot_status='bot_active', fresh thread. Send another message to test.")


async def main() -> None:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    keep_history = "--keep-history" in sys.argv or "--keep-tickets" in sys.argv
    wipe_lead = "--wipe-lead" in sys.argv
    if not args:
        print(__doc__)
        return

    phone = normalize_phone(args[0])

    # Test numbers only: the number must be on BOT_ALLOWED_NUMBERS (fails closed
    # when the gate is off), unless the operator says otherwise in so many words.
    if "--allow-any-number" not in sys.argv and not (
        settings.gate_enabled and phone in settings.allowed_numbers
    ):
        print("Refused: this number is not in BOT_ALLOWED_NUMBERS. Pass --allow-any-number to override.")
        return

    if FULL_CLEAR and not keep_history:
        if not settings.supabase_db_url:
            print("Full clear needs SUPABASE_DB_URL; set RESET_FULL_CLEAR_ENABLED=false for the older reset.")
            return
        conversation = await conversation_service.get_by_phone(phone)
        _full_clear(phone, conversation, apply="--yes" in sys.argv, backup_dir=_backup_dir())
        return

    conversation = await conversation_service.get_by_phone(phone)
    if not conversation:
        print(f"No conversation for {phone}")
        return

    cid = conversation["id"]
    old_thread_id = conversation.get("langgraph_thread_id")
    print(f"conversation {cid} ({phone}) was bot_status={conversation.get('bot_status')!r}")

    if keep_history:
        for table in WIPE_TABLES:
            print(f"  --keep-history: {await _count(table, cid)} {table} row(s) left in place")
        print("  the bot will still see the previous enquiry in its history")
    else:
        for table in WIPE_TABLES:
            deleted = await _count(table, cid)
            await db.execute(db.table(table).delete().eq("conversation_id", cid))
            print(f"  cleared {table} ({deleted} row(s)) for conversation {cid} only")

    # A fresh thread id is minted below regardless of --keep-history, so the
    # old thread's checkpoint is abandoned either way — always clear it.
    _wipe_checkpoints(old_thread_id)

    # What a phone call told the bot goes too. The row stays, marked and emptied,
    # or the job would read the same call straight back. The table may not be
    # applied yet.
    try:
        await db.update(
            "cb_call_context",
            {"match_status": "cleared", "analysis": None, "speakers": None, "mentioned_at": None},
            conversation_id=cid,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"  cb_call_context not cleared ({type(exc).__name__}) - fine if it is not applied")

    if wipe_lead:
        await _wipe_candidate_lead(phone)

    await conversation_service.update(
        cid,
        bot_status=conversation_service.BOT_ACTIVE,
        status="open",
        langgraph_thread_id=conversation_service.new_thread_id(cid),
        intent=None,
        service_type=None,
        assignment_rule=None,
        last_message_body=None,
        last_bot_reply_at=None,
        # Identity too, or the next run inherits it. contact_type is only
        # re-derived while it is unknown, so a number left branded 'candidate'
        # by an earlier test had every later enquiry — including "I am looking
        # for a maid" — routed down the candidate flow.
        contact_type=None,
        matched_employer_id=None,
        matched_candidate_id=None,
        matched_supplier_id=None,
        matched_case_id=None,
    )
    print("  -> bot_status='bot_active', fresh thread. Send another message to test.")


if __name__ == "__main__":
    asyncio.run(main())
