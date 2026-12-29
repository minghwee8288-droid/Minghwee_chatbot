"""Run the eval set against the real model and grade it.

    python scripts/eval/run_eval.py                 # every case, results/<date>.md
    python scripts/eval/run_eval.py --only complaint,kb-office
    python scripts/eval/run_eval.py --list
    python scripts/eval/run_eval.py --min-pass 95 --concurrency 4 --transcripts

Reaches OpenRouter and nothing else (scripts/eval/net_guard.py); the database,
Whapi and the knowledge-base search are faked in memory (world.py). Writes only
the results file, with every number and address masked. Exit 1 when the pass
rate is under --min-pass (EVAL_MIN_PASS, default 95) or anything but OpenRouter
was reached.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
import time
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))
sys.path.insert(0, str(HERE.parent))
import net_guard  # noqa: E402,F401 - first: only OpenRouter may be reached

from app.config import settings  # noqa: E402
from app.utils import mask_text  # noqa: E402

from eval import cases as case_defs  # noqa: E402
from eval.world import CONFIRM_HEAD_MARK, EvalWorld, FixtureKB  # noqa: E402

SGT = timezone(timedelta(hours=8))
RESULTS_DIR = HERE / "results"


async def _intake(world: EvalWorld, step: case_defs.Intake) -> None:
    """The scripted client: answer what was asked until the list or the closing."""
    answers = {**case_defs.ANSWERS, **step.answers}
    said = "please ask me everything in one go" if step.all_at_once else None
    for _ in range(step.max_turns):
        result, out = world.last_result, world.last_out
        if result.get("info_complete") or any(CONFIRM_HEAD_MARK in m for m in out):
            return
        if said is None:
            asked = world.turns[-1]["asked"] if world.turns else []
            key = world.last_question_key()
            if len(asked) > 2:
                # the numbered list: one answer per question, in the order asked
                said = "\n".join(f"{n}. {answers.get(k, 'not sure')}" for n, k in enumerate(asked, 1))
            elif key:
                said = answers.get(key, "not sure")
            elif asked:
                said = answers.get(asked[0], "not sure")
            else:
                said = "ok"
        await world.turn(said)
        said = None


_NEXT_ID = [7001]


async def run_case(case: case_defs.Case, kb: FixtureKB, show: bool) -> dict:
    _NEXT_ID[0] += 1
    world = EvalWorld(contact=case.contact, payload=case.payload, kb=kb, conversation_id=_NEXT_ID[0])
    started = time.monotonic()
    crashed = None
    try:
        for step in case.steps:
            if isinstance(step, case_defs.Intake):
                await _intake(world, step)
            elif isinstance(step, case_defs.Payload):
                world.extra.update(step.values)
            elif isinstance(step, case_defs.Confirm):
                for _ in range(step.max_turns):
                    result, _out = await world.turn("yes")
                    if result.get("info_complete") or world.tickets:
                        break
            else:
                await world.turn(step)
    except Exception as exc:  # noqa: BLE001 - a crash is a failed case, by name
        crashed = f"{type(exc).__name__}: {mask_text(str(exc))[:200]}"
        traceback.print_exc()
    results = []
    for label, fn in case.checks:
        if crashed:
            results.append((label, False, "case crashed"))
            continue
        try:
            value = fn(world)
            ok, detail = (value if isinstance(value, tuple) else (value, ""))
        except Exception as exc:  # noqa: BLE001
            ok, detail = False, f"check crashed: {type(exc).__name__}: {exc}"
        results.append((label, bool(ok), mask_text(str(detail))[:200]))
    if show:
        print(f"\n=== {case.id}")
        for t in world.turns:
            print(f"  CLIENT: {mask_text(t['text'])}")
            for m in t["out"]:
                print(f"  CLAIRE: {mask_text(m)}")
    return {"case": case, "checks": results, "crashed": crashed, "world": world,
            "seconds": time.monotonic() - started}


def _write_results(path: Path, rows: list[dict], pass_rate: float, min_pass: float, elapsed: float) -> None:
    now = datetime.now(SGT)
    lines = [f"# Eval run {now.strftime('%Y-%m-%d %H:%M')} SGT", "",
             f"Model: `{settings.openrouter_model}` (reasoning={settings.llm_reasoning})  ",
             f"Cases: {len(rows)}  Passed: {sum(r['ok'] for r in rows)}  "
             f"Pass rate: **{pass_rate:.1f}%** (threshold {min_pass:.0f}%)  Time: {elapsed/60:.1f} min", "",
             "Every number, address and name in this file is masked or fictional.", "",
             "| Case | Result | Turns | Checks |", "|---|---|---|---|"]
    for r in rows:
        failed = [c for c in r["checks"] if not c[1]]
        lines.append(f"| {r['case'].id} | {'PASS' if r['ok'] else 'FAIL'} | {len(r['world'].turns)} | "
                     f"{len(r['checks']) - len(failed)}/{len(r['checks'])} |")
    failing = [r for r in rows if not r["ok"]]
    if failing:
        lines += ["", "## Failing cases", ""]
        for r in failing:
            lines.append(f"### {r['case'].id}: {r['case'].title}")
            lines.append(f"Source: {r['case'].source}")
            if r["crashed"]:
                lines.append(f"Crashed: {r['crashed']}")
            for label, ok, detail in r["checks"]:
                if not ok:
                    lines.append(f"- FAIL {label}" + (f" ({detail})" if detail else ""))
            lines.append("")
            lines.append("Transcript (masked):")
            lines.append("")
            for t in r["world"].turns:
                lines.append(f"- CLIENT: {mask_text(t['text'])}")
                for m in t["out"]:
                    lines.append(f"- CLAIRE: {mask_text(m).replace(chr(10), ' / ')}")
            lines.append("")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--only", default="", help="comma-separated case ids or tags")
    parser.add_argument("--list", action="store_true")
    parser.add_argument("--transcripts", action="store_true")
    # One case at a time by default: every world patches the same module attributes
    # (graph._graph, the db object) for the length of its turn, so two cases running
    # at once would resume on each other's graph. Measured: 3 concurrent cases, one
    # of them read another's checkpoint. Raise it only with per-task patching.
    parser.add_argument("--concurrency", type=int, default=int(os.environ.get("EVAL_CONCURRENCY", "1")))
    parser.add_argument("--min-pass", type=float, default=float(os.environ.get("EVAL_MIN_PASS", "95")))
    parser.add_argument("--out", default="")
    args = parser.parse_args()

    selected = case_defs.by_id(args.only.split(",")) if args.only else list(case_defs.CASES)
    if args.list:
        for c in selected:
            print(f"{c.id:36} {c.title}")
        print(f"{len(selected)} cases")
        return 0
    if not settings.openrouter_api_key:
        print("FAIL  OPENROUTER_API_KEY is not set: the eval needs the real model")
        return 1
    print(f"Eval: {len(selected)} cases on {settings.openrouter_model}, concurrency {args.concurrency}")
    kb = FixtureKB()
    sem = asyncio.Semaphore(max(1, args.concurrency))
    started = time.monotonic()

    async def guarded(c):
        async with sem:
            r = await run_case(c, kb, args.transcripts)
            r["ok"] = all(ok for _, ok, _ in r["checks"]) and not r["crashed"]
            print(f"{'PASS' if r['ok'] else 'FAIL'}  {c.id} ({len(r['world'].turns)} turns, {r['seconds']:.0f}s)")
            for label, ok, detail in r["checks"]:
                if not ok:
                    print(f"        - {label}" + (f" [{detail}]" if detail else ""))
            return r

    rows = await asyncio.gather(*(guarded(c) for c in selected))
    elapsed = time.monotonic() - started
    passed = sum(r["ok"] for r in rows)
    rate = 100.0 * passed / max(1, len(rows))
    out = Path(args.out) if args.out else RESULTS_DIR / f"{datetime.now(SGT).strftime('%Y-%m-%d')}.md"
    _write_results(out, rows, rate, args.min_pass, elapsed)
    print(f"\n{passed} of {len(rows)} cases pass ({rate:.1f}%); threshold {args.min_pass:.0f}%; "
          f"{elapsed/60:.1f} min; results: {out}")
    clean = net_guard.report()
    if not clean:
        return 1
    return 0 if rate >= args.min_pass else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
