"""The bot's event log: cb_bot_events (ADLC hardening, 2026-12-21).

One row per thing worth seeing on a dashboard, written after the reply path and
never awaited by it:

  send_failed    a reply the bot could not deliver (a Whapi error, or a timeout with no echo)
  bot_error      an unhandled exception in a turn (also the bot_error handover)
  handover       every cb_handovers row the bot writes (reason in `reason`)
  ticket_raised  every ticket the bot creates (service, priority in details)
  complaint_p1..p4  a complaint ticket raised at, or a case raised to, that level
  health_fail    /health/ready answered degraded (once per window, not every 30 s)
  startup        the process started (version, model, environment)

No phone number and no message text, ever: `reason` goes through utils.mask_text
and `details` holds ids, keys and counts only. MONITOR_EVENTS_ENABLED=false
writes nothing. A failed insert (the table not applied yet, the database down) is
one ERROR line per window and never a retry; the reply it followed is unaffected.

Read by the monitoring API (app/monitor/). The migration is
scripts/sql/monitor_events_001_create.sql.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from app.config import settings
from app.utils import mask_text

logger = logging.getLogger(__name__)

TABLE = "cb_bot_events"
SEND_FAILED = "send_failed"
BOT_ERROR = "bot_error"
HANDOVER = "handover"
TICKET_RAISED = "ticket_raised"
HEALTH_FAIL = "health_fail"
STARTUP = "startup"
TYPES = frozenset({SEND_FAILED, BOT_ERROR, HANDOVER, TICKET_RAISED, HEALTH_FAIL, STARTUP,
                   "complaint_p1", "complaint_p2", "complaint_p3", "complaint_p4"})

# Tasks are kept until done so the loop cannot garbage-collect one mid-insert.
_TASKS: set[asyncio.Task] = set()
_ONCE: dict[str, float] = {}
_ERROR_WINDOW_SECONDS = 600.0
_last_error_at: float | None = None

# Counts only, for the self-checks.
stats = {"recorded": 0, "written": 0, "failed": 0, "skipped": 0}


def enabled() -> bool:
    return bool(settings.monitor_events_enabled)


def complaint_type(level: str | None) -> str | None:
    """P1 -> complaint_p1; anything else None."""
    lvl = (level or "").strip().lower()
    return f"complaint_{lvl}" if lvl in {"p1", "p2", "p3", "p4"} else None


def record(kind: str, *, conversation_id: Any = None, ticket_ref: str | None = None,
           level: str | None = None, reason: str = "", details: dict[str, Any] | None = None) -> bool:
    """Schedule one event row. Returns True if scheduled. Never raises, never awaits."""
    try:
        if not enabled() or kind not in TYPES:
            stats["skipped"] += 1
            return False
        row = {
            "type": kind,
            "conversation_id": int(conversation_id) if _is_int(conversation_id) else None,
            "ticket_ref": (ticket_ref or None),
            "level": (level or None),
            "reason": mask_text(" ".join(str(reason or "").split()))[:300],
            "details": _clean(details or {}),
        }
        if settings.tenant_id:
            row["tenant_id"] = settings.tenant_id
        stats["recorded"] += 1
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is None:
            asyncio.run(_write(row))
            return True
        task = loop.create_task(_write(row))
        _TASKS.add(task)
        task.add_done_callback(_TASKS.discard)
        return True
    except Exception:  # noqa: BLE001 - an event must never cost a reply
        logger.exception("Event %s could not be scheduled", kind)
        return False


def record_once(kind: str, key: str, window_seconds: float = 600.0, **kw: Any) -> bool:
    """`record`, at most once per key per window (the health check runs every 30 s)."""
    now = time.monotonic()
    last = _ONCE.get(key)
    if last is not None and now - last < window_seconds:
        stats["skipped"] += 1
        return False
    _ONCE[key] = now
    return record(kind, **kw)


async def _write(row: dict[str, Any]) -> bool:
    global _last_error_at
    from app.db.supabase import db

    try:
        await db.insert(TABLE, row)
    except Exception as exc:  # noqa: BLE001 - one ERROR per window, no retry
        stats["failed"] += 1
        now = time.monotonic()
        if _last_error_at is None or now - _last_error_at >= _ERROR_WINDOW_SECONDS:
            _last_error_at = now
            logger.error("cb_bot_events insert failed (%s): is monitor_events_001 applied? "
                         "Further failures are not logged for %d s", type(exc).__name__,
                         int(_ERROR_WINDOW_SECONDS))
        return False
    stats["written"] += 1
    return True


def _is_int(value: Any) -> bool:
    try:
        int(value)
        return value is not None and not isinstance(value, bool)
    except (TypeError, ValueError):
        return False


def _clean(details: dict[str, Any]) -> dict[str, Any]:
    """Strings masked, nested values kept simple; no body text should ever be here."""
    out: dict[str, Any] = {}
    for key, value in details.items():
        if isinstance(value, str):
            out[str(key)] = mask_text(value)[:200]
        elif isinstance(value, (int, float, bool)) or value is None:
            out[str(key)] = value
        elif isinstance(value, (list, tuple)):
            out[str(key)] = [mask_text(str(v))[:100] for v in value][:20]
        else:
            out[str(key)] = mask_text(str(value))[:200]
    return out


async def drain(timeout: float = 5.0) -> None:
    """Wait for writes in flight (shutdown and the self-checks)."""
    if _TASKS:
        await asyncio.wait(list(_TASKS), timeout=timeout)


def reset_for_tests() -> None:
    global _last_error_at
    _ONCE.clear()
    _last_error_at = None
    for key in stats:
        stats[key] = 0
