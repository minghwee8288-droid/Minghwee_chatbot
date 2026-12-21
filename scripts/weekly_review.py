"""A weekly sample of real conversations for a human to read, masked. Read-only, sent nowhere.

    python scripts/weekly_review.py              # last 7 days -> reports/weekly/<date>.md
    python scripts/weekly_review.py --days 7 --sample 15 --seed 1 --out file.md

The same sample the dashboard's Weekly review tab shows (GET /internal/monitor/
review-sample): about 15 chats the bot took part in - completed, dropped, complaints,
handovers - each as a short transcript with a checklist. Every phone number, email
and NRIC is masked, every name we hold for the chat replaced with [name]
(app/monitor/reader.py). reports/ is gitignored.
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.monitor import reader as rdb  # noqa: E402
from app.monitor import stats  # noqa: E402

REPORT_DIR = Path(__file__).resolve().parents[1] / "reports"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=int, default=7)
    parser.add_argument("--sample", type=int, default=15)
    parser.add_argument("--seed", type=int, default=None)
    parser.add_argument("--out", default="")
    args = parser.parse_args()
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=args.days)
    seed = args.seed if args.seed is not None else int(end.strftime("%Y%W"))
    data = stats.review_sample(rdb.Reader(), start=start, end=end, sample=args.sample, seed=seed)
    text = stats.render_review(data)
    out = Path(args.out) if args.out else REPORT_DIR / "weekly" / f"{end.astimezone(rdb.SGT):%Y-%m-%d}.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text, encoding="utf-8")
    print(f"wrote {out} ({len(data['chats'])} chats of {data['total_chats']})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
