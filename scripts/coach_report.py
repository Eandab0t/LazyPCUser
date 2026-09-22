"""Coach effectiveness report: do coached briefs get denied less?

Reads logs/session_history.json + each session's event log, classifies each
task as "coached" (satisfies >=2 of the three golden-rule components, mirroring
the UI coach regexes in static/app.js), and compares outcomes:

  - finish rate            status == done
  - denials per run        approval_result decisions == deny
  - cancels per run        user cancels
  - questions per run      ask_user cards (handoffs, not failures)
  - steps / duration       on finished runs

Run:  .venv/Scripts/python scripts/coach_report.py [--json] [--include-tests]
"""
from __future__ import annotations

import json
import re
import statistics
import sys
from pathlib import Path

# Automated E2E test runs (deliberate cancels/denies) — excluded by default.
TEST_TASK_RE = re.compile(r"^(scenario \d|queue test \d)", re.I)

ROOT = Path(__file__).resolve().parent.parent
HISTORY = ROOT / "logs" / "session_history.json"

# Mirrors static/app.js COACH checks (keep in sync).
GOAL_RE = re.compile(
    r"\b(site|portal|ebay|amazon|wikipedia|google|gmail|outlook|email|inbox|calendar|"
    r"drive|docs|canvas|blackboard|github|youtube|reddit|notion|slack|teams|discord|"
    r"steam|shop|store|website|web\s?page|url|\.com|\.org|\.edu|\.net)\b", re.I)
OUTPUT_RE = re.compile(
    r"\b(list|report|tell me|show me|summar(y|ize)|table|shortlist|rank|compare|"
    r"export|download|save (it|the|my)|write|extract|find me|give me|count|"
    r"how many|price|dates?|names?|emails?|filenames?)\b", re.I)
LIMITS_RE = re.compile(
    r"\b(do not|don't|never|without my|only (research|report|read|look)|"
    r"no (buying|purchases|payments|signups|deletions?|downloads)|research only|"
    r"read.only|just (report|check|look|read)|"
    r"don.?t (buy|pay|submit|delete|contact|sign|post|send|install|click))\b", re.I)


def components(task: str) -> dict[str, bool]:
    return {
        "goal": bool(GOAL_RE.search(task)) or bool(re.search(r"https?://", task, re.I)),
        "output": bool(OUTPUT_RE.search(task)),
        "limits": bool(LIMITS_RE.search(task)),
    }


def parse_run(log_path: str) -> dict:
    """Pull gate outcome counters out of one session's jsonl event log."""
    stats = {"denials": 0, "cancels": 0, "approvals": 0, "questions": 0,
             "gate_events": 0}
    p = Path(log_path)
    if not p.exists():
        return stats
    for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            e = json.loads(line)
        except ValueError:
            continue
        kind = e.get("kind")
        if kind == "approval_request":
            stats["gate_events"] += 1
        elif kind == "approval_result":
            d = e.get("decision")
            if d == "deny":
                stats["denials"] += 1
            elif d == "cancel":
                stats["cancels"] += 1
            elif d in ("approve", "reply"):
                stats["approvals"] += 1
        elif kind == "question":
            stats["questions"] += 1
    return stats


def main() -> int:
    as_json = "--json" in sys.argv
    try:
        entries = json.loads(HISTORY.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        print("no history file yet — run some tasks first")
        return 1

    include_tests = "--include-tests" in sys.argv
    rows = []
    skipped = 0
    for e in entries:
        task = e.get("task", "") or ""
        if not include_tests and TEST_TASK_RE.match(task.strip()):
            skipped += 1
            continue
        comp = components(task)
        coached = sum(comp.values()) >= 2
        s = parse_run(e.get("log", ""))
        dur = (e.get("finished", 0) - e.get("created", 0)) if e.get("finished") else None
        rows.append({
            "id": e.get("id", "?")[:8],
            "task": task[:60],
            "status": e.get("status"),
            "steps": e.get("steps"),
            "duration": round(dur, 1) if dur else None,
            "coached": coached,
            "components": "".join(c[0].upper() if v else c[0].lower()
                                  for c, v in comp.items()),
            **s,
        })
    if skipped and not include_tests:
        print(f"(skipped {skipped} automated test runs; --include-tests to count them)")

    def _group(name: str, picks: list[dict]) -> dict:
        n = len(picks)
        done = [r for r in picks if r["status"] == "done"]
        den = sum(r["denials"] for r in picks)
        can = sum(r["cancels"] for r in picks)
        q = sum(r["questions"] for r in picks)
        steps = [r["steps"] for r in done if isinstance(r["steps"], int)]
        durs = [r["duration"] for r in done if r["duration"]]
        return {
            "group": name,
            "runs": n,
            "finish_rate": round(len(done) / n, 2) if n else None,
            "denials_per_run": round(den / n, 2) if n else None,
            "cancels_per_run": round(can / n, 2) if n else None,
            "questions_per_run": round(q / n, 2) if n else None,
            "median_steps_done": statistics.median(steps) if steps else None,
            "median_seconds_done": round(statistics.median(durs), 1) if durs else None,
        }

    coached = [r for r in rows if r["coached"]]
    plain = [r for r in rows if not r["coached"]]
    report = [_group("coached (>=2 of goal/output/limits)", coached),
              _group("uncoached", plain)]

    if as_json:
        print(json.dumps({"summary": report, "runs": rows}, indent=2))
        return 0

    print(f"{'group':40s} {'runs':>5s} {'done%':>6s} {'deny/run':>9s} "
          f"{'cancel/run':>11s} {'q/run':>6s} {'med steps':>10s} {'med sec':>8s}")
    for g in report:
        print(f"{g['group']:40s} {g['runs']:5d} "
              f"{'' if g['finish_rate'] is None else f'{g['finish_rate']*100:.0f}%':>6s} "
              f"{'' if g['denials_per_run'] is None else g['denials_per_run']:>9} "
              f"{'' if g['cancels_per_run'] is None else g['cancels_per_run']:>11} "
              f"{'' if g['questions_per_run'] is None else g['questions_per_run']:>6} "
              f"{'' if g['median_steps_done'] is None else g['median_steps_done']:>10} "
              f"{'' if g['median_seconds_done'] is None else g['median_seconds_done']:>8}")

    small = [g["group"] for g in report if g["runs"] < 5]
    if small:
        print(f"\nnote: tiny sample for {', '.join(small)} — "
              f"keep using the app and rerun; trends need ~10+ runs per group.")

    print("\nper-run detail (G=goal O=output L=limits, uppercase = satisfied):")
    for r in reversed(rows):  # oldest first
        flag = "DONE " if r["status"] == "done" else r["status"][:5].upper()
        print(f"  {r['id']} {flag:6s} {r['components']:4s} "
              f"deny={r['denials']} cancel={r['cancels']} q={r['questions']} "
              f"| {r['task']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
