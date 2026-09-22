"""Tests for the Cowork-inspired layer: standing instructions + scheduled tasks.

Run:  .venv/Scripts/python scripts/test_cowork_schedule.py
Set COWORK_SKIP_LIVE=1 to skip the live-server section.

Scenarios:
  1. Instructions module: read/write round-trip, missing file, prompt framing.
  2. Cadence math: hourly/daily/weekly next_run, validation rejections.
  3. Store + tick: fires due schedules into a sandboxed TaskQueue,
     advances next_run, catch-up fires once (not N), disabled never fires,
     an already-queued identical task is not duplicated.
  4. API round-trip against the real app (TestClient): CRUD + validation 422s.
  5. Prompt injection: standing instructions reach AGENT_TASK_TEMPLATE output;
     the safety rules block stays present alongside them.
  6. Live server: real HTTP against 127.0.0.1:8765 (skippable).
"""
from __future__ import annotations

import io
import os
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
if not sys.stdout.encoding or sys.stdout.encoding.lower() != "utf-8":
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

os.environ.setdefault("DISABLE_SCHEDULER", "1")
os.environ.setdefault("GATE_MODE", "supervised")

import lazypcuser  # noqa: E402
lazypcuser.DATA_DIR = Path(tempfile.mkdtemp(prefix="cowork-test-"))  # sandbox store files

from lazypcuser import instructions as instr_mod  # noqa: E402
from lazypcuser import scheduler as sched_mod  # noqa: E402

CHECKS: list[tuple[bool, str]] = []


def check(cond: bool, label: str) -> None:
    CHECKS.append((bool(cond), label))
    print(("PASS  " if cond else "FAIL  ") + label)


def main() -> int:
    # ---------------------------------------------------- 1. instructions module
    f = lazypcuser.DATA_DIR / "instructions.md"
    check(instr_mod.read() == "", "missing instructions file -> empty string")
    instr_mod.write("  Prefer smartschool.\n\tSave to Desktop.  ")
    check(instr_mod.read() == "  Prefer smartschool.\n\tSave to Desktop.  ",
          "write stores verbatim (trimming is the prompt block's job)")
    block = instr_mod.prompt_block()
    check("Prefer smartschool." in block and "Save to Desktop." in block,
          "prompt_block embeds the text")
    low = block.lower()
    check("approval" in low and ("never" in low or "do not" in low or "don't" in low),
          "prompt_block frames instructions as under the safety rules")
    instr_mod.write("")
    check(instr_mod.prompt_block() == "", "empty instructions -> empty prompt block")
    if f.exists():
        f.unlink()

    # ------------------------------------------------------------ 2. cadence math
    t0 = datetime(2026, 9, 19, 10, 30)  # a Saturday
    check(sched_mod.next_run("hourly", base=t0) == t0 + timedelta(hours=1),
          "hourly next_run = base+1h")
    check(sched_mod.next_run("daily", time_str="09:00", base=t0)
          == datetime(2026, 9, 20, 9, 0),
          "daily after today's 09:00 -> tomorrow 09:00")
    check(sched_mod.next_run("daily", time_str="23:59", base=t0)
          == datetime(2026, 9, 19, 23, 59),
          "daily before today's time -> today")
    check(sched_mod.next_run("weekly", time_str="09:00", weekday="mon", base=t0)
          == datetime(2026, 9, 21, 9, 0),
          "weekly Saturday -> next Monday 09:00")
    for bad in (("t", "yearly", "", ""), ("", "daily", "09:00", ""),
                ("t", "daily", "9am", ""), ("t", "weekly", "09:00", "funday"),
                ("t", "daily", "25:00", "")):
        try:
            sched_mod.validate(*bad)
            check(False, f"validate rejects {bad}")
        except ValueError:
            check(True, f"validate rejects {bad[1]} case")
    check(sched_mod.validate("ok task", "daily", "07:30", "") is None,
          "validate accepts a sane daily schedule")

    # --------------------------------------------------------- 3. store + tick
    import lazypcuser.queue as qmod

    _fd, tmp_name = tempfile.mkstemp(suffix=".json", prefix="q-")
    os.close(_fd)  # Windows: an open handle would block the unlink below
    tmp = Path(tmp_name)
    tmp.unlink()
    real_file = qmod._QUEUE_FILE
    qmod._QUEUE_FILE = tmp
    try:
        q = qmod.TaskQueue(free_capacity_fn=lambda: 0)  # never auto-starts
        check(len(q.items) == 0, "sandboxed queue starts empty")

        store = sched_mod.ScheduleStore()
        s1 = store.create("Weekly eBay sold-price scan", "hourly")
        # Backdate next_run by 2h -> due now.
        s1["next_run"] = (datetime.now() - timedelta(hours=2)).isoformat(timespec="seconds")
        fired = store.tick(enqueue=q.add)
        check(fired == [s1["id"]] and len(q.items) == 1,
              "tick enqueues a due schedule into the real queue")
        check(q.items[0].task == "Weekly eBay sold-price scan",
              "enqueued task text matches the schedule")
        # next_run advanced strictly into the future
        nr = datetime.fromisoformat(s1["next_run"])
        check(nr > datetime.now(), "tick advances next_run into the future")
        check(s1["runs"] == 1, "run counter incremented")

        fired = store.tick(enqueue=q.add)
        check(fired == [], "not-due schedule does not refire")

        # duplicate guard: same task text already queued -> no second enqueue
        s2 = store.create("Weekly eBay sold-price scan", "hourly")
        s2["next_run"] = (datetime.now() - timedelta(minutes=5)).isoformat(timespec="seconds")
        store.tick(enqueue=q.add)
        same = [i for i in q.items if i.task == "Weekly eBay sold-price scan"]
        check(len(same) == 1, "identical task already queued -> not duplicated")

        # catch-up: 30h-old hourly fires exactly once per tick
        n_before = len(q.items)
        s3 = store.create("catch-up task", "hourly")
        s3["next_run"] = (datetime.now() - timedelta(hours=30)).isoformat(timespec="seconds")
        store.tick(enqueue=q.add)
        added = len(q.items) - n_before
        check(added == 1, "30h-old hourly schedule catches up exactly once")

        # disabled never fires
        s4 = store.create("should not fire", "hourly", enabled=False)
        check(s4["next_run"] is None, "disabled schedule has no next_run")
        n_before = len(q.items)
        store.tick(enqueue=q.add)
        check(len(q.items) == n_before, "disabled schedule does not fire")

        # pause/resume round-trip
        got = store.set_enabled(s4["id"], True)
        check(got is not None and got["next_run"] is not None, "resume recomputes next_run")
        check(store.set_enabled("nope", True) is None, "set_enabled on unknown id -> None")
        check(store.delete("nope") is False, "delete on unknown id -> False")
        check(store.delete(s4["id"]) is True, "delete removes the schedule")
    finally:
        qmod._QUEUE_FILE = real_file
        if tmp.exists():
            tmp.unlink()

    # ---------------------------------------------------- 4. API via TestClient
    from fastapi.testclient import TestClient

    from lazypcuser import main as main_mod

    with TestClient(main_mod.app) as client:
        r = client.get("/api/schedules")
        check(r.status_code == 200 and "schedules" in r.json(),
              "GET /api/schedules lists")
        r = client.post("/api/schedules",
                        json={"task": "Check grades portal", "cadence": "daily",
                              "time": "07:30"})
        check(r.status_code == 200 and r.json()["cadence"] == "daily",
              "POST /api/schedules creates")
        sid = r.json()["id"]
        r = client.post(f"/api/schedules/{sid}/enabled", json={"enabled": False})
        check(r.status_code == 200 and r.json()["enabled"] is False,
              "POST /api/schedules/{id}/enabled pauses")
        r = client.post(f"/api/schedules/{sid}/run-now")
        check(r.status_code == 200 and "item_id" in r.json(),
              "POST /api/schedules/{id}/run-now enqueues immediately")
        r = client.delete(f"/api/schedules/{sid}")
        check(r.status_code == 200, "DELETE /api/schedules/{id}")
        r = client.post("/api/schedules", json={"task": "x", "cadence": "yearly"})
        check(r.status_code == 422, "bad cadence -> 422")
        r = client.post("/api/schedules", json={"task": "   ", "cadence": "daily"})
        check(r.status_code == 422, "blank task -> 422")

        r = client.get("/api/instructions")
        check(r.status_code == 200 and "text" in r.json(), "GET /api/instructions")
        r = client.put("/api/instructions",
                       json={"text": "Save everything to Desktop\\lazy."})
        check(r.status_code == 200, "PUT /api/instructions saves")
        r = client.get("/api/instructions")
        check("Save everything to Desktop\\lazy." in r.json()["text"],
              "instructions round-trip through the API")

    # ---------------------------------------------------- 5. prompt injection
    from lazypcuser import runner as runner_mod

    tpl = runner_mod.AGENT_TASK_TEMPLATE
    check("{task}" in tpl and "{standing}" in tpl,
          "task template has {standing} slot")
    filled = tpl.format(task="Find a used Wii", standing="Prefer eBay completed listings.",
                        policy="", rules=runner_mod.SYSTEM_RULES_PROMPT)
    check("Prefer eBay completed listings." in filled,
          "standing text reaches the prompt")
    rules_low = filled.lower()
    check("never bypass" in rules_low or "approval" in rules_low,
          "safety rules still present alongside standing instructions")

    # ---------------------------------------------------------- 6. live server
    if os.environ.get("COWORK_SKIP_LIVE") != "1":
        import json as _json
        import urllib.request

        base = "http://127.0.0.1:8765"
        try:
            with urllib.request.urlopen(base + "/api/schedules", timeout=5) as resp:
                live = _json.loads(resp.read().decode("utf-8"))
            check(isinstance(live.get("schedules"), list), "live: GET /api/schedules")
            req = urllib.request.Request(
                base + "/api/schedules", method="POST",
                data=_json.dumps({"task": "Live check schedule",
                                  "cadence": "hourly"}).encode(),
                headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=5) as resp:
                created = _json.loads(resp.read().decode("utf-8"))
            check(bool(created.get("id")), "live: create schedule")
            req = urllib.request.Request(base + f"/api/schedules/{created['id']}",
                                         method="DELETE")
            with urllib.request.urlopen(req, timeout=5) as resp:
                resp.read()
            check(True, "live: delete schedule")
            with urllib.request.urlopen(base + "/api/instructions", timeout=5) as resp:
                li = _json.loads(resp.read().decode("utf-8"))
            check("text" in li, "live: GET /api/instructions")
        except Exception as exc:  # server not running -> skip, not fail
            print(f"SKIP  live server section ({exc.__class__.__name__}: {exc})")

    ok = sum(1 for c, _ in CHECKS if c)
    print(f"\n{ok}/{len(CHECKS)} checks passed")
    return 0 if ok == len(CHECKS) else 1


if __name__ == "__main__":
    sys.exit(main())
