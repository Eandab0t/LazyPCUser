"""Tests for GET /api/stats (per-site x per-status success aggregates).

Run:  .venv/Scripts/python scripts/test_stats.py

Fully sandboxed: lazypcuser.LOG_DIR / HISTORY_FILE are pointed at a temp dir
(same pattern as test_phase2_history.py), so nothing touches real history.

Scenarios:
  1. build_stats: totals math (done rate, recent window), per-site rows,
     first-domain attribution, "other" bucket for domain-less runs.
  2. Non-finished statuses (running/waiting) are excluded entirely.
  3. window_days/top clamping and empty-history shape.
  4. Endpoint contract via TestClient: 200, keys, clamp honored.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import lazypcuser  # noqa: E402
from lazypcuser import historyapi  # noqa: E402

_checks = {"pass": 0, "fail": 0}


def check(name: str, cond: bool, detail: str = "") -> None:
    if cond:
        _checks["pass"] += 1
        print(f"  ok   {name}")
    else:
        _checks["fail"] += 1
        print(f"  FAIL {name} {detail}")


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="lazypcuser-stats-"))
    lazypcuser.LOG_DIR = tmp / "runs"
    lazypcuser.LOG_DIR.mkdir(parents=True, exist_ok=True)
    lazypcuser.HISTORY_FILE = tmp / "session_history.json"

    now = datetime.now(timezone.utc)
    now_ts = now.timestamp()
    old_ts = (now - timedelta(days=90)).timestamp()

    def write_log(sid: str, urls: list[str]) -> None:
        with (lazypcuser.LOG_DIR / f"{sid}.jsonl").open("w", encoding="utf-8") as fh:
            for u in urls:
                fh.write(json.dumps({"kind": "step", "url": u}) + "\n")

    # --- seed history -----------------------------------------------------
    history = [
        # 2 recent ebay runs: one done, one error
        {"id": "ebay1", "status": "done", "task": "ebay sold prices", "created": now_ts},
        {"id": "ebay2", "status": "error", "task": "ebay sold prices", "created": now_ts},
        # 1 recent wikipedia done
        {"id": "wiki1", "status": "done", "task": "wiki lookup", "created": now_ts},
        # 1 OLD ebay done (90 days) - lands in all-time but NOT the recent window
        {"id": "ebay3", "status": "done", "task": "ebay old", "created": old_ts},
        # running/waiting must be excluded entirely
        {"id": "run1", "status": "running", "task": "still going", "created": now_ts},
        {"id": "wait1", "status": "waiting", "task": "at the gate", "created": now_ts},
        # domain-less run -> "other"
        {"id": "local1", "status": "done", "task": "local thing", "created": now_ts},
    ]
    lazypcuser.HISTORY_FILE.write_text(
        json.dumps(history, ensure_ascii=False), encoding="utf-8")

    write_log("ebay1", ["https://www.ebay.com/sch/i.html?_nkw=wii", "https://cart.ebay.com/x"])
    write_log("ebay2", ["https://ebay.com/sch/other"])
    write_log("ebay3", ["https://www.ebay.com/old"])
    write_log("wiki1", ["https://en.wikipedia.org/wiki/Wii"])
    write_log("local1", [])

    # --- 1. totals + rows ---------------------------------------------------
    print("build_stats:")
    stats = historyapi.build_stats(history)
    t = stats["totals"]
    check("all counts finished runs only", t["all"] == 5, f"got {t['all']} want 5")
    check("recent excludes 90d-old run", t["recent"] == 4, f"got {t['recent']} want 4")
    check("done_all = 4", t["done_all"] == 4)
    check("done_recent = 3", t["done_recent"] == 3)
    check("rate all = 4/5", abs(t["success_rate_all"] - 0.8) < 1e-9)
    check("rate recent = 3/4", abs(t["success_rate_recent"] - 0.75) < 1e-9)

    rows = {r["site"]: r for r in stats["sites"]}
    check("ebay row exists", "ebay.com" in rows, list(rows))
    ebay = rows.get("ebay.com", {})
    check("ebay first-domain attribution (3 runs)",
          ebay.get("total") == 3, ebay)
    check("ebay done=2", ebay.get("done") == 2)
    check("ebay by_status has error:1", ebay.get("by_status", {}).get("error") == 1)
    check("wikipedia row", rows.get("en.wikipedia.org", {}).get("total") == 1)
    check("domain-less run lands in other", rows.get("other", {}).get("total") == 1)
    check("rows sorted by volume", stats["sites"][0]["site"] == "ebay.com")

    # --- 2. window sensitivity ----------------------------------------------
    print("window params:")
    stats_long = historyapi.build_stats(history, window_days=365)
    check("365d window includes old run",
          stats_long["totals"]["recent"] == 5, stats_long["totals"])
    stats_tiny = historyapi.build_stats(history, window_days=1)
    check("1d window clamped up (same as recent)",
          stats_tiny["totals"]["recent"] == 4)
    check("top clamps rows", len(historyapi.build_stats(history, top=1)["sites"]) == 1)

    # --- 3. empty history shape ---------------------------------------------
    print("empty history:")
    empty = historyapi.build_stats([])
    check("empty totals zero", empty["totals"]["all"] == 0)
    check("empty rates are 0.0", empty["totals"]["success_rate_all"] == 0.0)
    check("empty sites list", empty["sites"] == [])

    # --- 4. endpoint ----------------------------------------------------------
    print("endpoint (TestClient):")
    os.environ.setdefault("DISABLE_SCHEDULER", "1")
    os.environ["GATE_MODE"] = "supervised"
    from fastapi.testclient import TestClient
    from lazypcuser.main import app
    with TestClient(app) as client:
        r = client.get("/api/stats")
        check("200", r.status_code == 200, r.status_code)
        body = r.json()
        check("keys", all(k in body for k in ("totals", "sites", "window_days")))
        check("totals reflect seeded history", body["totals"]["all"] == 5, body["totals"])
        r2 = client.get("/api/stats", params={"window_days": 999, "top": 999})
        check("endpoint clamps params", r2.json()["window_days"] == 365
              and len(r2.json()["sites"]) <= 50)
        check("365d endpoint window sees 5 runs",
              r2.json()["totals"]["all"] == 5)

    print(f"\n{_checks['pass']}/{_checks['pass'] + _checks['fail']} checks passed")
    return 1 if _checks["fail"] else 0


if __name__ == "__main__":
    sys.exit(main())
