"""RESET_FULL_CLEAR_ENABLED: clear every row linked to one number, in one transaction.

The Python twin of reset-ui/lib/fullClear.ts. Both run the same plan,
scripts/full_clear_plan.json (reset-ui/lib/full-clear-plan.json is an identical
copy; scripts/selfcheck_reset_ui.py fails if they differ). Read the plan's
`_about` for the rules: children first, scoped to this number, shared rows only
unlinked, a lead another conversation holds left in place.

Takes a DB-API cursor whose connection is already inside a transaction. Nothing
here commits: an exception propagates and the caller rolls everything back.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

PLAN = json.loads((Path(__file__).with_name("full_clear_plan.json")).read_text(encoding="utf-8"))

_TOKEN = re.compile(r"(?<!:):(conv|leads|cleads|thread|tenant|tail8|new_thread)\b")
_UUID = re.compile(r"^[0-9a-f-]{36}$", re.I)


def compile_sql(sql: str) -> str:
    """`:name` tokens to psycopg's `%(name)s`."""
    return _TOKEN.sub(lambda m: f"%({m.group(1)})s", sql)


def _array(ids: list[str]) -> str:
    for i in ids:
        if not _UUID.match(i):
            raise ValueError(f"not a uuid: {i}")
    return "{" + ",".join(ids) + "}"


def _params(ctx: dict[str, Any], leads: list[str], cleads: list[str]) -> dict[str, Any]:
    return {
        "conv": ctx.get("conv"),
        "thread": ctx.get("thread"),
        "tenant": ctx.get("tenant"),
        "tail8": ctx.get("tail8"),
        "new_thread": ctx.get("new_thread"),
        "leads": _array(leads),
        "cleads": _array(cleads),
    }


def plan_tables() -> list[str]:
    seen: list[str] = []
    for step in PLAN["steps"]:
        if step["table"] not in seen:
            seen.append(step["table"])
    return seen


def _resolve(cur, ctx: dict[str, Any]):
    present: dict[str, bool] = {}

    def has(table: str) -> bool:
        if table not in present:
            cur.execute("SELECT to_regclass('public.' || %(t)s) IS NOT NULL AS ok", {"t": table})
            present[table] = bool(cur.fetchone()[0])
        return present[table]

    def ids(sql: str, table: str) -> list[str]:
        if len(ctx.get("tail8") or "") != 8 or not has(table):
            return []
        cur.execute(compile_sql(sql), _params(ctx, [], []))
        return [str(r[0]) for r in cur.fetchall()]

    leads = ids(PLAN["resolve"]["leads"], "leads")
    cleads = ids(PLAN["resolve"]["cleads"], "leads_candidate")

    blocked: list[dict[str, str]] = []
    for b in PLAN["blockers"]:
        if not leads or not has(b["table"]):
            continue
        cur.execute(compile_sql(b["sql"]), _params(ctx, leads, cleads))
        for (lead_id,) in cur.fetchall():
            if all(x["id"] != str(lead_id) for x in blocked):
                blocked.append({"id": str(lead_id), "table": b["table"], "reason": b["reason"]})
    leads = [i for i in leads if all(b["id"] != i for b in blocked)]
    missing = [t for t in plan_tables() if not has(t)]
    return leads, cleads, blocked, missing, has


def _item(step: dict[str, Any], count: int) -> dict[str, Any]:
    return {"table": step["table"], "action": step["action"], "column": step.get("column"),
            "shared": bool(step.get("shared")), "count": count}


def prepare(cur, ctx: dict[str, Any]) -> dict[str, Any]:
    """What one clear would touch, table by table. Read-only."""
    leads, cleads, blocked, missing, has = _resolve(cur, ctx)
    items = []
    for step in PLAN["steps"]:
        if not has(step["table"]):
            continue
        cur.execute(compile_sql(f"SELECT count(*)::int AS n FROM {step['table']} WHERE {step['where']}"),
                    _params(ctx, leads, cleads))
        n = int(cur.fetchone()[0])
        if n:
            items.append(_item(step, n))
    return {"leads": leads, "cleads": cleads, "blocked": blocked, "items": items, "missing": missing}


def run(cur, ctx: dict[str, Any]) -> dict[str, Any]:
    """Run the clear inside the caller's transaction; returns the items and the backup."""
    leads, cleads, blocked, missing, has = _resolve(cur, ctx)
    params = _params(ctx, leads, cleads)
    items, backup = [], []
    for step in PLAN["steps"]:
        table, where = step["table"], step["where"]
        if not has(table):
            continue
        cur.execute(compile_sql(f"SELECT to_jsonb(t) AS row FROM {table} t WHERE {where}"), params)
        rows = [r[0] for r in cur.fetchall()]
        if not rows:
            continue
        if step["action"] == "delete":
            sql = f"DELETE FROM {table} WHERE {where}"
        elif step["action"] == "unlink":
            sql = f"UPDATE {table} SET {step['column']} = NULL WHERE {where}"
        else:
            sql = f"UPDATE {table} SET {step['set']} WHERE {where}"
        cur.execute(compile_sql(sql), params)
        items.append(_item(step, len(rows)))
        backup.append({"table": table, "action": step["action"], "column": step.get("column"), "rows": rows})
    return {"leads": leads, "cleads": cleads, "blocked": blocked, "items": items,
            "missing": missing, "backup": backup}
