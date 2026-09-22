"""Generate the weekly browser-pool flakiness report.

Run:  .venv/Scripts/python scripts/weekly_flakiness_report.py
      .venv/Scripts/python scripts/weekly_flakiness_report.py --days 14
      .venv/Scripts/python scripts/weekly_flakiness_report.py --json

Reads logs/pool_events.jsonl (+ run logs for domain attribution), groups
recovery events by kind and by the domains the affected tasks touched, and
writes logs/flakiness_report.md (printed to stdout too).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from lazypcuser import poolreport  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description="Weekly browser-pool flakiness report")
    ap.add_argument("--days", type=int, default=7,
                    help="look-back window in days (default 7)")
    ap.add_argument("--json", action="store_true",
                    help="print the raw report dict as JSON instead of markdown")
    ap.add_argument("--out", default=None,
                    help="write the markdown to this path (default logs/flakiness_report.md)")
    args = ap.parse_args()

    report = poolreport.build_report(days=max(1, args.days))
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return 0

    md = poolreport.render_markdown(report)
    out = Path(args.out) if args.out else (lazypcuser.DATA_DIR / "flakiness_report.md")
    try:
        out.write_text(md, encoding="utf-8")
        print(f"wrote {out}")
    except OSError as exc:
        print(f"could not write {out}: {exc}")
    print(md)
    return 0


if __name__ == "__main__":
    import lazypcuser  # noqa: F401  (DATA_DIR lives on the package)
    sys.exit(main())
