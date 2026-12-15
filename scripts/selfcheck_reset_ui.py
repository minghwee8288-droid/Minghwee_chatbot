"""Assert that reset-ui/ still clears everything reset_conversation.py clears.

    python scripts/selfcheck_reset_ui.py

The web UI is a SECOND implementation of the reset, in TypeScript, in its own
deployable folder. That is a deliberate trade: the alternative was making the
chatbot service a runtime dependency of a page on Vercel. The cost is the one
this codebase already knows well -- two copies of a rule drift apart, and
nobody notices until it matters (CLAUDE.md section 9.8, where
EMPLOYER_LEAD_SERVICES is defined twice and the copies DISAGREE).

So the drift is caught here instead of in production. Add a table to
WIPE_TABLES in the Python and forget the TypeScript, and this fails.

Three things are checked, and they are the three that would hurt:

  1. The tables wiped by conversation_id.
  2. The LangGraph checkpoint tables wiped by thread_id.
  3. The columns blanked on wp_chat_conversations. A field missed here is the
     bug that had a number branded 'candidate' route "I am looking for a maid"
     down the helper flow.

Phone normalisation is checked separately and by EXECUTION, not by reading:
lib/phone.ts is compiled and run against the same inputs as app/utils.py. A
mismatch there does not clear the wrong rows -- it fails to find the client at
all, or finds somebody else.

Read-only. Touches no database. Safe to run anywhere, any time.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PY_RESET = ROOT / "scripts" / "reset_conversation.py"
TS_RESET = ROOT / "reset-ui" / "lib" / "reset.ts"
TS_PHONE = ROOT / "reset-ui" / "lib" / "phone.ts"

sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import no_network  # noqa: E402,F401 - first: this suite cannot reach production

from app.utils import digits_only, normalize_phone, phone_variants  # noqa: E402

failures: list[str] = []
checks = 0


def check(label: str, condition: bool, detail: str = "") -> None:
    global checks
    checks += 1
    if condition:
        print(f"  PASS  {label:<52} {detail}")
    else:
        print(f"  FAIL  {label:<52} {detail}")
        failures.append(label)


def _tuple_literal(source: str, name: str) -> set[str]:
    """The string members of `NAME = (...)` or `const NAME = [...]`."""
    match = re.search(rf"{name}\s*(?::[^=]+)?=\s*[\(\[](.*?)[\)\]]", source, re.S)
    if not match:
        return set()
    return set(re.findall(r"['\"]([a-z_]+)['\"]", match.group(1)))


def main() -> int:
    py = PY_RESET.read_text(encoding="utf-8")
    ts = TS_RESET.read_text(encoding="utf-8")

    print("Tables cleared")
    for name in ("WIPE_TABLES", "CHECKPOINT_TABLES"):
        py_tables = _tuple_literal(py, name)
        ts_tables = _tuple_literal(ts, name)
        check(
            f"{name} identical",
            bool(py_tables) and py_tables == ts_tables,
            f"{len(py_tables)} table(s)" if py_tables == ts_tables else f"py={sorted(py_tables)} ts={sorted(ts_tables)}",
        )

    print("\nThe replaced-thread record goes with the thread's rows")
    for name, source in (("script", py), ("UI", ts)):
        check(
            f"the {name} deletes the old thread's record, by thread id",
            re.search(r"DELETE FROM cb_replaced_threads WHERE thread_id = ", source) is not None,
        )
        check(
            f"the {name} copes with the table not being applied",
            "to_regclass('public.cb_replaced_threads')" in source,
        )

    print("\nWhat a phone call told the bot goes with the chat")
    check("the script empties cb_call_context, marked, by conversation",
          '"cb_call_context"' in py and '"match_status": "cleared"' in py)
    check("the UI empties cb_call_context, marked, by conversation",
          "from('cb_call_context')" in ts and "match_status: 'cleared'" in ts)

    print("\nConversation columns blanked")
    py_update = re.search(r"await conversation_service\.update\((.*?)\n    \)", py, re.S)
    ts_update = re.search(r"\.update\(\{(.*?)\n      \}\)", ts, re.S)
    py_fields = set(re.findall(r"^\s+([a-z_]+)=", py_update.group(1), re.M)) if py_update else set()
    ts_fields = set(re.findall(r"^\s+([a-z_]+):", ts_update.group(1), re.M)) if ts_update else set()
    # The Python's conversation_service.update() stamps updated_at itself; the
    # TypeScript writes it inline because it talks to PostgREST directly.
    ts_fields.discard("updated_at")

    check("the Python update was found", bool(py_fields), f"{len(py_fields)} field(s)")
    check("the TypeScript update was found", bool(ts_fields), f"{len(ts_fields)} field(s)")
    missing = py_fields - ts_fields
    extra = ts_fields - py_fields
    check("no field the script blanks is left set by the UI", not missing, f"missing: {sorted(missing)}" if missing else "")
    check("the UI blanks nothing the script does not", not extra, f"extra: {sorted(extra)}" if extra else "")

    print("\nWhat the UI may delete beyond the script")
    # Deliberate and required by the client: the script never touches `leads`.
    # The UI clears every lead on the number automatically -- but each DELETE
    # is still keyed on a single resolved lead id, never on the phone. That is
    # what stops a loose phone match (the ilike '%last4%' fallback) from
    # sweeping a lead belonging to somebody else off the same four digits.
    check(
        "the script still refuses to touch `leads`",
        "leads`` is NEVER touched" in py or "leads` is NEVER touched" in py,
        "unchanged",
    )
    check(
        "each lead DELETE is keyed on one lead id",
        ".delete()\n    .eq('id', id)" in ts or re.search(r"\.delete\(\)\s*\.eq\('id', id\)", ts) is not None,
        "no phone-scoped lead delete",
    )
    check(
        "the UI has no unscoped delete",
        all(
            ".eq(" in segment[:200]
            for segment in ts.split(".delete()")[1:]
        ),
        f"{ts.count('.delete()')} delete(s), all filtered",
    )

    print("\nPhone matching (compiled and executed, not read)")
    if shutil.which("npx") is None:
        check("phone.ts parity", False, "npx not found — cannot compile")
    else:
        cases = [
            "+6591234567", "6591234567", "91234567", "65 9123 4567",
            "6591234567@s.whatsapp.net", "+917970027379", "917970027379",
            "+65 9188 4442", "9713339155", "", "abc", "+1 (415) 555-2671",
        ]
        expected = {
            case: {
                "digits": digits_only(case),
                "normalized": normalize_phone(case),
                "variants": sorted(phone_variants(case)),
            }
            for case in cases
        }

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            compile_result = subprocess.run(
                ["npx", "tsc", str(TS_PHONE), "--outDir", str(out),
                 "--module", "commonjs", "--target", "es2018"],
                capture_output=True, text=True, cwd=ROOT / "reset-ui", shell=(sys.platform == "win32"),
            )
            compiled = out / "phone.js"
            if not compiled.exists():
                check("phone.ts compiles", False, compile_result.stderr.strip()[:120])
            else:
                driver = out / "run.js"
                driver.write_text(
                    "const p = require('./phone.js');\n"
                    f"const cases = {json.dumps(cases)};\n"
                    "const out = {};\n"
                    "for (const c of cases) out[c] = {\n"
                    "  digits: p.digitsOnly(c),\n"
                    "  normalized: p.normalizePhone(c),\n"
                    "  variants: p.phoneVariants(c).sort(),\n"
                    "};\n"
                    "console.log(JSON.stringify(out));\n",
                    encoding="utf-8",
                )
                run = subprocess.run(
                    ["node", str(driver)], capture_output=True, text=True,
                    shell=(sys.platform == "win32"),
                )
                if run.returncode != 0:
                    check("phone.js runs", False, run.stderr.strip()[:120])
                else:
                    actual = json.loads(run.stdout)
                    mismatched = [c for c in cases if actual.get(c) != expected[c]]
                    check(
                        "lib/phone.ts matches app/utils.py exactly",
                        not mismatched,
                        f"{len(cases)} inputs" if not mismatched else f"differs on {mismatched}",
                    )
                    if mismatched:
                        for case in mismatched:
                            print(f"          {case!r}\n            python: {expected[case]}\n            node  : {actual.get(case)}")

    full_clear_checks(py, ts)
    guard_checks()

    print()
    if failures:
        print(f"{len(failures)} FAILURE(S): {', '.join(failures)}")
        return 1
    print(f"ALL PASS ({checks} assertions)")
    return 0


# Production's foreign keys into every table a reset clears, read-only from
# pg_catalog on 2026-12-15 (child.column -> parent, on delete). A child of a
# deleted parent must be handled by a plan step, or cascade / set null itself.
# A NEW foreign key on production is not in this list: re-run the map
# (CLAUDE.md, 2026-12-15) and add it, or the clear fails on it as the matching
# engine's did.
FK_MAP = [
    ("candidate_profile_links.lead_id", "leads", "a"), ("case_candidate_suggestions.lead_id", "leads", "a"),
    ("case_requirement_links.lead_id", "leads", "a"), ("case_requirements.lead_id", "leads", "a"),
    ("cb_tickets.created_lead_id", "leads", "a"), ("employer_match_profile.lead_id", "leads", "a"),
    ("employer_service_requests.converted_lead_id", "leads", "a"), ("interviews.lead_id", "leads", "a"),
    ("invoices.lead_id", "leads", "a"), ("lead_activities.lead_id", "leads", "a"),
    ("lead_notes.lead_id", "leads", "a"), ("match_runs.lead_id", "leads", "a"),
    ("payments.lead_id", "leads", "a"), ("wp_chat_call_logs.lead_id", "leads", "a"),
    ("wp_chat_lead_flags.lead_id", "leads", "a"), ("wp_chat_lead_parties.lead_id", "leads", "a"),
    ("lead_notes.lead_candidate_id", "leads_candidate", "a"),
    ("leads_candidate_phones.lead_candidate_id", "leads_candidate", "a"),
    ("cb_handovers.ticket_id", "cb_tickets", "a"),
    ("wp_chat_messages.reply_to_message_id", "wp_chat_messages", "n"),
    ("wp_chat_video_calls.reminder_message_id", "wp_chat_messages", "a"),
    ("case_requirement_links.case_requirement_id", "case_requirements", "a"),
    ("employer_match_requirements.employer_match_profile_id", "employer_match_profile", "a"),
    ("invoice_lines.invoice_id", "invoices", "a"), ("payments.invoice_id", "invoices", "a"),
    ("match_ai_search.run_id", "match_runs", "a"), ("match_results.match_run_id", "match_runs", "a"),
    ("match_run_ai_output.match_run_id", "match_runs", "a"),
]
BASELINE = "3324b99"  # the last commit before the full clear: the switch-off path must still be it


def _subsequence(old: list[str], new: list[str]) -> bool:
    it = iter(new)
    return all(any(line == n for n in it) for line in old)


def full_clear_checks(py: str, ts: str) -> None:
    import os

    print("\nFull clear (RESET_FULL_CLEAR_ENABLED)")
    plan_py = json.loads((ROOT / "scripts" / "full_clear_plan.json").read_text(encoding="utf-8"))
    plan_ts = json.loads((ROOT / "reset-ui" / "lib" / "full-clear-plan.json").read_text(encoding="utf-8"))
    check("the plan's two copies are identical", plan_py == plan_ts, f"{len(plan_py['steps'])} step(s)")

    deleted = {s["table"] for s in plan_py["steps"] if s["action"] == "delete"} | {"leads", "leads_candidate"}
    handled = {(s["table"], s.get("column")) for s in plan_py["steps"]}
    stepped = {s["table"] for s in plan_py["steps"]}
    uncovered = []
    for child, parent, on_delete in FK_MAP:
        table, column = child.split(".")
        if parent not in deleted or on_delete in ("c", "n"):
            continue
        # Handled = the child is deleted or this very column is unlinked.
        if (table, column) not in handled and table not in deleted:
            uncovered.append(child)
    shared_ok = all(
        s["action"] != "unlink" or s.get("shared") for s in plan_py["steps"]
    )
    check("every production FK into a cleared table is handled", not uncovered, ", ".join(uncovered))
    check("an unlink is always marked shared", shared_ok)
    invoices_never_deleted = not any(s["table"] in ("invoices", "payments", "invoice_lines") and s["action"] == "delete"
                                     for s in plan_py["steps"])
    check("invoices and payments are never deleted, only unlinked", invoices_never_deleted)
    leads_last = [s["table"] for s in plan_py["steps"]].index("leads") > max(
        i for i, s in enumerate(plan_py["steps"]) if s["table"] not in ("leads", "leads_candidate", "wp_chat_conversations"))
    check("leads are deleted after every child", leads_last)
    no_unscoped = all(":" in s["where"] for s in plan_py["steps"])
    check("every step is scoped by a token of this number", no_unscoped)

    # Real Postgres (PGlite, in-process), real foreign keys, two numbers.
    if shutil.which("npx") is None:
        check("full clear on PGlite", False, "npx not found")
        return
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp)
        compiled = subprocess.run(
            ["npx", "tsc", str(ROOT / "reset-ui" / "lib" / "fullClear.ts"), "--outDir", str(out),
             "--module", "commonjs", "--target", "es2018", "--resolveJsonModule", "--esModuleInterop", "--skipLibCheck"],
            capture_output=True, text=True, cwd=ROOT / "reset-ui", shell=(sys.platform == "win32"),
        )
        if not (out / "fullClear.js").exists():
            check("fullClear.ts compiles", False, compiled.stdout.strip()[:200])
            return
        transcript = out / "transcript.json"
        run = subprocess.run(
            ["node", str(ROOT / "reset-ui" / "scripts" / "full-clear-check.mjs"), str(out / "fullClear.js"), str(transcript)],
            capture_output=True, text=True, cwd=ROOT / "reset-ui", shell=(sys.platform == "win32"),
        )
        if run.returncode != 0:
            check("full clear runs on PGlite (npm install in reset-ui?)", False, run.stderr.strip()[-300:])
            return
        r = json.loads(run.stdout.strip().splitlines()[-1])
        check("preview counts are the counts the clear runs", r["previewEqualsRun"] is True)
        check("nothing of the number is left (msgs, tickets, checkpoint, leads, match data)",
              all(v == 0 for k, v in r["remainingA"].items() if k not in ("callContextCleared", "convHandedBack")),
              json.dumps({k: v for k, v in r["remainingA"].items() if v}))
        check("call context emptied, conversation handed back",
              r["remainingA"]["callContextCleared"] == 1 and r["remainingA"]["convHandedBack"] == 1)
        check("the matching-engine chain is deleted children first",
              all(r["items"].get(k) for k in ("employer_match_requirements:delete:", "employer_match_profile:delete:",
                                               "match_results:delete:", "match_runs:delete:", "leads:delete:")))
        check("shared rows are kept, only unlinked", all(v == 1 for v in r["sharedKept"].values()),
              json.dumps({k: v for k, v in r["sharedKept"].items() if v != 1}))
        check("a lead another conversation holds is left whole", all(v == 1 for v in r["blockedLeadKept"].values())
              and len(r["blocked"]) == 1)
        check("the other number's rows are untouched (both directions)", r["numberBUntouched"] and r["numberAUntouched"])
        check("a failure half way rolls back everything", r["rollback"] is True)
        check("a backup row set per table touched", r["backupTables"] == len(r["items"]))

        # The Python twin, replayed statement for statement against the same answers.
        sys.path.insert(0, str(ROOT / "scripts"))
        import full_clear

        data = json.loads(transcript.read_text(encoding="utf-8"))
        cur = _ReplayCursor(data["rec"])
        ctx = data["ctx"]
        try:
            result = full_clear.run(cur, {"conv": ctx["conv"], "thread": ctx["thread"], "tenant": ctx["tenant"],
                                          "tail8": ctx["tail8"], "new_thread": ctx["newThread"]})
            same = [(i["table"], i["action"], i["count"]) for i in result["items"]] == [
                (i["table"], i["action"], i["count"]) for i in data["items"]]
            check("scripts/full_clear.py runs the same statements, same order", cur.pos == len(data["rec"]) and same,
                  f"{cur.pos} statement(s)")
        except AssertionError as exc:
            check("scripts/full_clear.py runs the same statements, same order", False, str(exc)[:160])

    print("\nSwitch off = the reset before the full clear")
    check("the UI reads RESET_FULL_CLEAR_ENABLED, default on, 'false' = off",
          "(process.env.RESET_FULL_CLEAR_ENABLED ?? 'true').trim().toLowerCase() !== 'false'"
          in (ROOT / "reset-ui" / "lib" / "env.ts").read_text(encoding="utf-8"))
    check("the script reads it the same way",
          'os.environ.get("RESET_FULL_CLEAR_ENABLED", "true").strip().lower() != "false"' in py)
    check("the UI takes the full clear only when on", "if (env.fullClear && env.dbUrl && !request.keepHistory)" in ts)
    check("the script takes it only when on", "if FULL_CLEAR and not keep_history:" in py)
    for path, start, end in (("reset-ui/lib/reset.ts", "export async function reset(", None),
                             ("scripts/reset_conversation.py", "async def main()", 'if __name__ == "__main__":')):
        old = subprocess.run(["git", "show", f"{BASELINE}:{path}"], capture_output=True, text=True, cwd=ROOT,
                             encoding="utf-8")
        if old.returncode != 0:
            check(f"{path}: the old path is intact", False, "git show failed")
            continue
        cut = lambda src: src[src.index(start):(src.index(end) if end else None)].splitlines()  # noqa: E731
        new = (ROOT / path).read_text(encoding="utf-8")
        # The one deliberate edit inside the old path: the refusal message now
        # comes from refusalReason() (the fail-closed guard). Nothing else may differ.
        old_src = old.stdout.replace(
            "      error:\n        'This number is not on RESET_ALLOWED_NUMBERS, the safety list configured on the server.',",
            "      error: refusalReason(),")
        check(f"{path}: every line of the old reset is still there, in order",
              _subsequence(cut(old_src), cut(new)))


def guard_checks() -> None:
    """RESET_ALLOWED_NUMBERS fails closed: compiled and executed, not read."""
    print("\nGuard: RESET_ALLOWED_NUMBERS, fail closed")
    if shutil.which("npx") is None:
        check("env.ts guard", False, "npx not found")
        return
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp)
        subprocess.run(["npx", "tsc", str(ROOT / "reset-ui" / "lib" / "env.ts"), "--outDir", str(out),
                        "--module", "commonjs", "--target", "es2018"],
                       capture_output=True, text=True, cwd=ROOT / "reset-ui", shell=(sys.platform == "win32"))
        if not (out / "env.js").exists():
            check("env.ts compiles", False)
            return
        probe = out / "probe.js"
        probe.write_text(
            "const e = require('./env.js');\n"
            "console.log(JSON.stringify({a: e.mayReset('+6580000001'), b: e.mayReset('+6580000002'),"
            " why: e.refusalReason(), enabled: e.resetEnabled()}));\n", encoding="utf-8")
        listed = "+6580000001"
        cases = {"missing": None, "empty": "", "blank": "  ", "malformed": "+65XXXXXXXX", "listed": listed}
        seen = {}
        for name, value in cases.items():
            env = {k: v for k, v in os.environ.items() if k != "RESET_ALLOWED_NUMBERS"}
            if value is not None:
                env["RESET_ALLOWED_NUMBERS"] = value
            run = subprocess.run(["node", str(probe)], capture_output=True, text=True, env=env,
                                 shell=(sys.platform == "win32"))
            seen[name] = json.loads(run.stdout) if run.returncode == 0 else None
        disabled = "Reset is disabled: no allowed numbers configured."
        for name in ("missing", "empty", "blank", "malformed"):
            r = seen[name]
            check(f"{name} RESET_ALLOWED_NUMBERS refuses every number",
                  bool(r) and r["a"] is False and r["b"] is False and r["enabled"] is False and r["why"] == disabled,
                  json.dumps(r))
        r = seen["listed"]
        check("a listed number may be cleared, an unlisted one not",
              bool(r) and r["a"] is True and r["b"] is False and r["enabled"] is True, json.dumps(r))
    for name in ("lookup.ts", "reset.ts"):
        src = (ROOT / "reset-ui" / "lib" / name).read_text(encoding="utf-8")
        check(f"{name} refuses before anything else, with that message",
              "if (!mayReset(phone))" in src and "refusalReason()" in src)


class _ReplayCursor:
    """A DB-API cursor that checks each statement against the PGlite transcript."""

    def __init__(self, rec):
        self.rec, self.pos, self.rows = rec, 0, []

    def execute(self, sql, params=None):
        names: list[str] = []

        def number(m):
            if m.group(1) not in names:
                names.append(m.group(1))
            return f"${names.index(m.group(1)) + 1}"

        text = re.sub(r"%\((\w+)\)s", number, sql)
        values = [params[n] for n in names]
        assert self.pos < len(self.rec), f"extra statement: {text[:80]}"
        want = self.rec[self.pos]
        assert text == want["text"], f"statement {self.pos}: {text[:80]} != {want['text'][:80]}"
        assert values == want["params"], f"params {self.pos}: {values} != {want['params']}"
        self.rows = [tuple(r) for r in want["rows"]]
        self.pos += 1

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return self.rows


if __name__ == "__main__":
    raise SystemExit(no_network.exit_code(main()))
