"""Tests for the weekly flakiness report (poolreport).

Run:  .venv/Scripts/python scripts/test_flakiness_report.py

Scenarios (all on synthetic fixtures in a temp logs/ dir):
  1. Grouping by kind, sorted by count, window filtering (old events out).
  2. Attribution by session id: incident -> that session's task + domains.
  3. Attribution by time overlap: incident without a session id lands on the
     session whose run window covers the timestamp.
  4. Domain extraction: approval URLs + domains named inside search queries.
  5. Empty window: clean report with the friendly no-recoveries line.
  6. Markdown render: tables present, retried tasks flagged with an arrow.
  7. CLI smoke: the real script runs with --json and emits valid JSON.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import lazypcuser  # noqa: E402
from lazypcuser import poolreport  # noqa: E402

NOW = time.time()


def _check(problems: list[str], cond: bool, msg: str) -> None:
    if not cond:
        problems.append(msg)
        print(f"  FAIL: {msg}")
    else:
        print(f"  ok: {msg}")


def _ts(t: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(t))


def _mk_logs(tmp: str) -> dict:
    """Synthetic logs/: two sessions, one incident with a session id, one
    without, plus an old out-of-window event."""
    root = Path(tmp)
    runs = root / "runs"
    runs.mkdir(parents=True, exist_ok=True)

    # Session A: ran recently (window covers NOW-200..NOW-100), touched
    # ebay.de via an approval URL and kayak.com via a search query.
    a_events = [
        {"seq": 0, "ts": _ts(NOW - 200), "kind": "status", "status": "running"},
        {"seq": 1, "ts": _ts(NOW - 190), "kind": "approval_request",
         "url": "https://www.ebay.de/sch/i?_nkw=thinkpad", "action": "click"},
        {"seq": 2, "ts": _ts(NOW - 180), "kind": "action_result",
         "action": "search", "params": {"query": "cheapest flights kayak.com"},
         "extracted": "ok"},
        {"seq": 3, "ts": _ts(NOW - 120), "kind": "done", "result": "finished"},
    ]
    (runs / "aaaa1111aaaa.jsonl").write_text(
        "\n".join(json.dumps(e) for e in a_events), encoding="utf-8")
    os.utime(runs / "aaaa1111aaaa.jsonl", (NOW - 100, NOW - 100))

    # Session B: ran earlier (NOW-900..NOW-800), google.com only.
    b_events = [
        {"seq": 0, "ts": _ts(NOW - 900), "kind": "status", "status": "running"},
        {"seq": 1, "ts": _ts(NOW - 880), "kind": "approval_request",
         "url": "https://www.google.com/search?q=x", "action": "click"},
        {"seq": 2, "ts": _ts(NOW - 800), "kind": "done", "result": "finished"},
    ]
    (runs / "bbbb2222bbbb.jsonl").write_text(
        "\n".join(json.dumps(e) for e in b_events), encoding="utf-8")
    os.utime(runs / "bbbb2222bbbb.jsonl", (NOW - 790, NOW - 790))

    # Pool events: in-window incident WITH session id, in-window incident
    # WITHOUT one (must land on session A by time overlap), out-of-window one.
    events = [
        {"n": 1, "ts": _ts(NOW - 860), "kind": "session_discarded",
         "session": "bbbb2222bbbb", "detail": {"error": "browser has been closed"}},
        {"n": 2, "ts": _ts(NOW - 150), "kind": "external_close_relaunch",
         "session": "aaaa1111aaaa",
         "detail": {"error": "CDP connection dropped"}},
        {"n": 3, "ts": _ts(NOW - 130), "kind": "relaunch_failed",
         "detail": {"error": "launch attempt 3 failed",
                    "attempt": 3}},  # no session id -> time overlap
        {"n": 4, "ts": _ts(NOW - 30 * 86400), "kind": "cleanup_failed",
         "detail": {"error": "ancient event, outside every window"}},
    ]
    (root / "pool_events.jsonl").write_text(
        "\n".join(json.dumps(e) for e in events), encoding="utf-8")

    (root / "session_history.json").write_text(json.dumps([
        {"id": "aaaa1111aaaa", "task": "Search eBay for a used ThinkPad",
         "status": "done", "attempt": 2},
        {"id": "bbbb2222bbbb", "task": "Google something", "status": "done"},
    ]), encoding="utf-8")
    return {"root": root, "events": events}


def scenario_grouping_and_window(problems: list[str], tmp: str) -> None:
    print("1. Grouping by kind + window filtering")
    rep = poolreport.build_report(days=7, data_dir=Path(tmp), now=NOW)
    kinds = {r["kind"]: r["count"] for r in rep["recovery_kinds"]}
    _check(problems, kinds.get("external_close_relaunch") == 1
           and kinds.get("relaunch_failed") == 1
           and kinds.get("session_discarded") == 1,
           f"recovery kinds grouped correctly ({kinds})")
    _check(problems, "cleanup_failed" not in kinds,
           "out-of-window event excluded")
    counts = [r["count"] for r in rep["recovery_kinds"]]
    _check(problems, counts == sorted(counts, reverse=True),
           "kind rows sorted by count desc")
    _check(problems, rep["total_recoveries"] == 3, "total counts in-window only")
    _check(problems, rep["task_count"] == 0,
           "task_started churn not counted as recovery")
    _check(problems, rep["churn"].get("task_started", 0) == 0,
           "churn section present")


def scenario_attribution_by_id(problems: list[str], tmp: str) -> None:
    print("2. Attribution by session id")
    rep = poolreport.build_report(days=7, data_dir=Path(tmp), now=NOW)
    row = next(r for r in rep["recovery_kinds"]
               if r["kind"] == "external_close_relaunch")
    _check(problems, row["affected_sessions"] == ["aaaa1111aaaa"],
           "incident attributed to its session")
    _check(problems, row["affected_tasks"] == ["Search eBay for a used ThinkPad"],
           "task text pulled from history")
    _check(problems, "ebay.de" in row["domains"] and "kayak.com" in row["domains"],
           f"session domains attributed ({row['domains']})")
    _check(problems, any(r["kind"] == "session_discarded" and
                         r["affected_sessions"] == ["bbbb2222bbbb"]
                         for r in rep["recovery_kinds"]),
           "second session attributed separately")


def scenario_attribution_by_time(problems: list[str], tmp: str) -> None:
    print("3. Attribution by time overlap (no session id)")
    rep = poolreport.build_report(days=7, data_dir=Path(tmp), now=NOW)
    row = next(r for r in rep["recovery_kinds"]
               if r["kind"] == "relaunch_failed")
    _check(problems, row["affected_sessions"] == ["aaaa1111aaaa"],
           "no-id incident lands on the live session (A's run window)")
    _check(problems, "ebay.de" in row["domains"],
           "domains flow through time-overlap attribution")


def scenario_empty_window(problems: list[str], tmp: str) -> None:
    print("5. Empty window")
    rep = poolreport.build_report(days=7, data_dir=Path(tmp), now=NOW - 40 * 86400)
    _check(problems, rep["total_recoveries"] == 0
           and rep["recovery_kinds"] == [],
           "no recoveries in the empty window")
    md = poolreport.render_markdown(rep)
    _check(problems, "boring" in md, "friendly empty-week message rendered")


def scenario_markdown(problems: list[str], tmp: str) -> None:
    print("6. Markdown rendering")
    rep = poolreport.build_report(days=7, data_dir=Path(tmp), now=NOW)
    md = poolreport.render_markdown(rep)
    for needle in ("# Browser-pool flakiness report", "## Recoveries by kind",
                   "## Recoveries by affected domain", "`external_close_relaunch`",
                   "ebay.de", "Most affected tasks"):
        _check(problems, needle in md, f"markdown contains {needle!r}")
    _check(problems, "↻" in md, "retried task flagged with ↻ (attempt=2 in history)")
    _check(problems, "kayak.com" in md, "query-named domain reaches the markdown")


def scenario_cli_smoke(problems: list[str]) -> None:
    print("7. CLI smoke (--json against real logs, read-only)")
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "weekly_flakiness_report.py")
    proc = subprocess.run(
        [sys.executable, script, "--json", "--days", "7"],
        capture_output=True, text=True, timeout=120)
    _check(problems, proc.returncode == 0,
           f"CLI exits 0 (rc={proc.returncode}: {proc.stderr[-200:]})")
    try:
        data = json.loads(proc.stdout)
        _check(problems, "recovery_kinds" in data and "domain_totals" in data
               and "generated_at" in data, "CLI emits the report JSON shape")
    except ValueError:
        _check(problems, False, "CLI stdout is valid JSON")


def main() -> int:
    problems: list[str] = []
    with tempfile.TemporaryDirectory(prefix="flakrep-") as tmp:
        _mk_logs(tmp)
        for fn in (scenario_grouping_and_window, scenario_attribution_by_id,
                   scenario_attribution_by_time):
            fn(problems, tmp)
        # Empty-window + markdown scenarios need their own view of the same
        # fixtures; empty uses a shifted `now`, markdown the normal one.
        scenario_empty_window(problems, tmp)
        scenario_markdown(problems, tmp)
    scenario_cli_smoke(problems)
    if problems:
        print(f"\nFAIL: {len(problems)} problem(s)")
        for p in problems:
            print(f" - {p}")
        return 1
    print("\nPASS: flakiness-report scenarios all good")
    return 0


if __name__ == "__main__":
    sys.exit(main())
