"""Read-only database access and masking for the monitoring API and the two report scripts.

Every query runs inside `BEGIN READ ONLY`; the connection string is SUPABASE_DB_URL
and is never printed. `FakeReader` answers the same named queries from canned rows,
so everything above it is tested without a database (scripts/selfcheck_adlc.py).
Nothing here writes.
"""

from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Callable

from app.config import settings
from app.utils import mask_text

SGT = timezone(timedelta(hours=8))
_NAME_RE_CACHE: dict[str, re.Pattern] = {}


def day_bounds(day: date) -> tuple[datetime, datetime]:
    """[start, end) of a Singapore calendar day, in UTC."""
    start = datetime.combine(day, time.min, tzinfo=SGT).astimezone(timezone.utc)
    return start, start + timedelta(days=1)


def yesterday_sgt(now: datetime | None = None) -> date:
    now = now or datetime.now(timezone.utc)
    return (now.astimezone(SGT) - timedelta(days=1)).date()


def today_sgt(now: datetime | None = None) -> date:
    now = now or datetime.now(timezone.utc)
    return now.astimezone(SGT).date()


class Reader:
    """psycopg, one connection, one READ ONLY transaction per `run`."""

    def __init__(self, url: str | None = None) -> None:
        self.url = url or settings.supabase_db_url
        if not self.url:
            raise RuntimeError("SUPABASE_DB_URL is not set")
        self._cur: Any = None

    def run(self, work: Callable[["Reader"], Any]) -> Any:
        import psycopg

        with psycopg.connect(self.url, connect_timeout=10) as conn:
            with conn.cursor() as cur:
                cur.execute("BEGIN READ ONLY")
                self._cur = cur
                try:
                    return work(self)
                finally:
                    cur.execute("ROLLBACK")

    def fetch(self, name: str, sql: str, params: dict[str, Any]) -> list[tuple]:
        self._cur.execute(sql, params)
        return list(self._cur.fetchall())


class FakeReader:
    """Answers each named query from `rows[name]`; records what was asked."""

    def __init__(self, rows: dict[str, list[tuple]]) -> None:
        self.rows = rows
        self.asked: list[str] = []

    def run(self, work: Callable[["FakeReader"], Any]) -> Any:
        return work(self)

    def fetch(self, name: str, sql: str, params: dict[str, Any]) -> list[tuple]:
        self.asked.append(name)
        lowered = sql.lower()
        assert "select" in lowered and not re.search(r"\b(insert|update|delete|drop|alter|truncate)\b", lowered), name
        return list(self.rows.get(name, []))


def mask_names(text: str, names: list[str]) -> str:
    """Replace every known name (a client's, a helper's) and each of its words with [name]."""
    out = text or ""
    pieces = {n.strip() for n in names if n and len(n.strip()) >= 2}
    pieces |= {w for n in pieces for w in re.findall(r"[^\W\d_]{3,}", n)}
    for name in sorted(pieces, key=len, reverse=True):
        rx = _NAME_RE_CACHE.get(name.lower())
        if rx is None:
            rx = re.compile(r"\b" + re.escape(name) + r"\b", re.IGNORECASE)
            _NAME_RE_CACHE[name.lower()] = rx
        out = rx.sub("[name]", out)
    return out


def mask_all(text: str, names: list[str] = ()) -> str:
    return mask_names(mask_text(text), list(names))


def names_in_ticket(captured: dict | None) -> list[str]:
    """Every value filed under a *name* key in a ticket's captured_info."""
    out: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                if isinstance(v, str) and "name" in str(k).lower() and 2 <= len(v) <= 60:
                    out.append(v)
                else:
                    walk(v)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(captured or {})
    return out
