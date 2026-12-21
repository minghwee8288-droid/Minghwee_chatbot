"""Yesterday's numbers (Singapore time), read-only, printed and saved. Sent nowhere.

    python scripts/daily_report.py                 # yesterday -> stdout + reports/daily/<date>.md
    python scripts/daily_report.py --date 2026-12-20 --print

The same numbers the dashboard shows (GET /internal/monitor/summary); the
definitions are in app/monitor/stats.py. Counts only: no phone number, no name,
no message text. reports/ is gitignored.
"""

from __future__ import annotations

import argparse
import sys
from datetime import date, datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.monitor import reader as rdb  # noqa: E402
from app.monitor import stats  # noqa: E402

REPORT_DIR = Path(__file__).resolve().parents[1] / "reports"


def save(text: str, day: date) -> Path:
    path = REPORT_DIR / "daily" / f"{day.isoformat()}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("```\n" + text + "\n```\n", encoding="utf-8")
    return path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", default="", help="YYYY-MM-DD (SGT); default yesterday")
    parser.add_argument("--print", action="store_true", help="stdout only, no file")
    args = parser.parse_args()
    day = date.fromisoformat(args.date) if args.date else rdb.yesterday_sgt(datetime.now(timezone.utc))
    text = stats.render_day(stats.gather_day(rdb.Reader(), day))
    print(text)
    if not args.print:
        print(f"\nsaved {save(text, day)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
