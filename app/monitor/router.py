"""GET /internal/monitor/* - the dashboard's read-only API (ADLC, 2026-12-21).

Protected the way POST /internal/suggest is: no MONITOR_API_KEY, no routes (app/main.py
does not register this router, so 404 and nothing in the schema); with one, the key
is checked in a route dependency, X-Monitor-Key, constant time, 401 otherwise.

Every endpoint is a SELECT in a BEGIN READ ONLY transaction (app/monitor/reader.py),
run off the event loop, inside readonly.read_only() as a second lock. Numbers and
masked text only. One request at a time per endpoint family (a semaphore), so a
dashboard refreshing cannot hold connections the webhook needs.

  GET /internal/monitor/status          bot, Whapi, last message, model, version, open complaints
  GET /internal/monitor/summary?date=   one SGT day's numbers (default today)
  GET /internal/monitor/events?type=&hours=&conversation_id=&limit=
  GET /internal/monitor/trends?days=7|30
  GET /internal/monitor/complaints?days=30
  GET /internal/monitor/review-sample?days=7&sample=15&seed=
  GET /internal/monitor/approvals       the wording approval log (app/monitor/approvals.json)

docs/MONITOR_API.md has the field lists.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from fastapi.responses import JSONResponse

from app import __version__, readonly
from app.config import settings
from app.monitor import reader as rdb
from app.monitor import stats

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/internal/monitor", tags=["monitor"])
APPROVALS_PATH = Path(__file__).with_name("approvals.json")
_gate = asyncio.Semaphore(2)
QUERY_TIMEOUT_SECONDS = 15.0


def require_key(x_monitor_key: str | None = Header(default=None)) -> None:
    key = settings.monitor_api_key
    if not key:
        raise HTTPException(status_code=404, detail="Not Found")
    if not hmac.compare_digest((x_monitor_key or "").encode(), key.encode()):
        raise HTTPException(status_code=401, detail="bad or missing X-Monitor-Key")


def _reader():
    return rdb.Reader()


async def _query(fn, *args, **kwargs) -> Any:
    """A blocking READ ONLY query, off the loop, capped, at most two at once."""
    if not settings.supabase_db_url:
        raise HTTPException(status_code=503, detail="SUPABASE_DB_URL is not set")
    async with _gate:
        with readonly.read_only():
            try:
                return await asyncio.wait_for(asyncio.to_thread(fn, _reader(), *args, **kwargs),
                                              timeout=QUERY_TIMEOUT_SECONDS)
            except asyncio.TimeoutError:
                raise HTTPException(status_code=504, detail="query timed out") from None
            except HTTPException:
                raise
            except Exception as exc:  # noqa: BLE001 - never the exception text (it can quote the URL)
                logger.exception("monitor query failed")
                raise HTTPException(status_code=500, detail=f"query failed: {type(exc).__name__}") from None


@router.get("/status", dependencies=[Depends(require_key)])
async def status() -> dict[str, Any]:
    from app.api import health as health_api
    from app.db.supabase import db
    from app.graph.graph import checkpointer_backend

    database_ok, whapi_ok = await asyncio.gather(db.healthcheck(), health_api._whapi_channel_ok())
    numbers: dict[str, Any] = {}
    try:
        numbers = await _query(stats.status_numbers)
    except HTTPException as exc:
        numbers = {"error": exc.detail}
    return {
        "now": datetime.now(timezone.utc).isoformat(),
        "version": __version__,
        "environment": settings.environment,
        "model": settings.openrouter_model,
        "model_pinned": settings.model_is_pinned,
        "checks": {"database": database_ok, "whapi_channel": whapi_ok,
                   "checkpointer_durable": checkpointer_backend() == "postgres"},
        "gate_enabled": settings.gate_enabled,
        "events_enabled": settings.monitor_events_enabled,
        **numbers,
    }


@router.get("/summary", dependencies=[Depends(require_key)])
async def summary(date_: str | None = Query(default=None, alias="date")) -> dict[str, Any]:
    try:
        day = date.fromisoformat(date_) if date_ else rdb.today_sgt()
    except ValueError:
        raise HTTPException(status_code=400, detail="date must be YYYY-MM-DD") from None
    return await _query(stats.gather_day, day)


@router.get("/events", dependencies=[Depends(require_key)])
async def events(type: str | None = None, hours: float = Query(default=24, ge=0.1, le=24 * 90),  # noqa: A002
                 conversation_id: int | None = None, limit: int = Query(default=200, ge=1, le=1000)) -> dict[str, Any]:
    if type is not None and type not in stats.EVENT_TYPES:
        raise HTTPException(status_code=400, detail=f"type must be one of {', '.join(stats.EVENT_TYPES)}")
    rows = await _query(stats.events, since_hours=hours, kind=type, conversation_id=conversation_id, limit=limit)
    return {"hours": hours, "type": type, "count": len(rows), "events": rows}


@router.get("/trends", dependencies=[Depends(require_key)])
async def trends(days: int = Query(default=7, ge=1, le=90)) -> dict[str, Any]:
    return await _query(stats.trends, days)


@router.get("/complaints", dependencies=[Depends(require_key)])
async def complaints(days: int = Query(default=30, ge=1, le=365)) -> dict[str, Any]:
    rows = await _query(stats.recent_complaints, days)
    return {"days": days, "count": len(rows), "complaints": rows}


@router.get("/review-sample", dependencies=[Depends(require_key)])
async def review_sample(days: int = Query(default=7, ge=1, le=60), sample: int = Query(default=15, ge=1, le=40),
                        seed: int | None = None) -> dict[str, Any]:
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=days)
    seed = seed if seed is not None else int(end.strftime("%Y%W"))
    return await _query(stats.review_sample, start=start, end=end, sample=sample, seed=seed)


@router.get("/approvals", dependencies=[Depends(require_key)])
async def approvals() -> Any:
    if not APPROVALS_PATH.exists():
        return JSONResponse(status_code=404, content={"error": "approvals.json not generated (scripts/approvals.py)"})
    return json.loads(APPROVALS_PATH.read_text(encoding="utf-8"))
