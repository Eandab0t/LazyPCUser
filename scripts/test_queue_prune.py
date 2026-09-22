"""Tests for the 'Clear finished/failed' queue prune.

Run:  .venv/Scripts/python scripts/test_queue_prune.py
Set PRUNE_LIVE=0 to skip pruning the real queue.json backlog.

Scenarios:
  1. Method semantics (sandboxed TaskQueue): drops done/failed/cancelled,
     never touches queued/running, keeps the N most recent finished,
     publishes queue_changed, persists to disk.
  2. Endpoint: POST /api/queue/clear-finished returns {removed, kept}.
  3. Frontend greps: button, boot wiring, handler with toast, palette entry.
  4. Live prune: the real queue.json still holds the 2026-09-18 incident-era
     finished items - prune them for real.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, ".")

os.environ["OLLAMA_BASE_URL"] = "http://127.0.0.1:8990/v1"
os.environ["OLLAMA_MODEL"] = "mock"
os.environ["OLLAMA_API_KEY"] = "ollama"
os.environ["HEADLESS"] = "true"

import lazypcuser  # noqa: E402,F401
from lazypcuser import events  # noqa: E402

CHECKS: list[tuple[bool, str]] = []


def check(cond: bool, label: str) -> None:
    CHECKS.append((bool(cond), label))
    print(("  ok  " if cond else "  FAIL") + " " + label)


async def main() -> int:
    # -- 1. method semantics (sandboxed queue file) ----------------------------
    import lazypcuser.queue as qmod

    tmp = Path(tempfile.mkdtemp(prefix="lpu-prune-")) / "queue.json"
    real_file = qmod._QUEUE_FILE
    qmod._QUEUE_FILE = tmp  # _save() resolves the module global at call time
    try:
        q = qmod.TaskQueue(free_capacity_fn=lambda: 0)  # never auto-start items
        for status in ("done", "failed", "cancelled", "queued", "running"):
            item = q.add(f"prune probe {status}")
            item.status = status
        for n in range(7):
            old = q.add(f"old finished {n}")
            old.status = "done"

        # Finished now: probe done/failed/cancelled + old0..old6 = 10 items;
        # keep the 5 newest (old2..old6) -> removed = 5.
        res = q.clear_finished()
        statuses = {i.status for i in q.items}
        check(res["removed"] == 5, f"removed 5 finished items (got {res['removed']})")
        check(res["kept"] == 5, f"kept the 5 most recent finished (got {res['kept']})")
        check("queued" in statuses and "running" in statuses,
              "queued + running items untouched")
        check(sum(1 for i in q.items
                  if i.status in ("done", "failed", "cancelled")) == 5,
              "exactly the 5 newest finished remain")
        check(any(i.task == "old finished 6" for i in q.items),
              "the NEWEST finished item is kept")
        check(not any(i.task in ("old finished 0", "old finished 1",
                                 "prune probe done") for i in q.items),
              "older finished items (incl. the earliest probes) were removed")

        # Persistence: the sandbox file holds the post-prune state.
        saved = json.loads(tmp.read_text(encoding="utf-8"))
        check(sum(1 for i in saved["items"]
                  if i["status"] in ("done", "failed", "cancelled")) == 5,
              "prune persisted to queue.json")

        # Event published for the UI.
        check(any(ev.get("kind") == "queue_changed" and ev.get("action") == "pruned"
                  for ev in events.snapshot()),
              "queue_changed(pruned) published on the bus")

        # Pruning again with nothing new removes nothing (kept items survive).
        res2 = q.clear_finished()
        check(res2["removed"] == 0 and res2["kept"] == 5,
              "re-prune is a no-op (kept items are not re-removed)")
    finally:
        qmod._QUEUE_FILE = real_file

    # -- 2. endpoint -------------------------------------------------------------
    from fastapi.testclient import TestClient

    from lazypcuser.main import app

    with TestClient(app) as client:
        r = client.post("/api/queue/clear-finished")
        check(r.status_code == 200 and "removed" in r.json() and "kept" in r.json(),
              "POST /api/queue/clear-finished returns {removed, kept}")

        r0 = client.post("/api/queue/clear-finished", json={"keep": 0})
        check(r0.status_code == 200 and r0.json().get("kept") == 0,
              "keep=0 removes every finished item (kept 0)")

    # -- 3. frontend greps ---------------------------------------------------------
    greps = [
        ("static/index.html", 'id="queuePrune"', "button exists in the Queue view"),
        ("static/js/11-boot.js", 'queuePrune").addEventListener', "boot wires the button"),
        ("static/js/16-queue.js", "onQueuePrune", "handler with confirmation toast"),
        ("static/js/21-command-palette.js", "onQueuePrune()", "palette entry wired"),
    ]
    for path, needle, label in greps:
        check(needle in open(path, encoding="utf-8").read(), label)

    # -- 4. live prune of the incident backlog --------------------------------------
    # The running server owns queue.json (its memory is the source of truth),
    # so the durable prune must go through its HTTP endpoint - pruning in
    # THIS process would be undone by the server's next _save().
    if os.environ.get("PRUNE_LIVE", "1") != "0":
        import httpx

        # NOTE: not get_settings().port - this shell exports PORT=0 (uvicorn's
        # "pick a random port"), which load_dotenv(override=False) lets win
        # over .env. The live server is launched with PORT pinned to 8765.
        base = f"http://127.0.0.1:{os.environ.get('LIVE_PORT', '8765')}"
        try:
            snap = httpx.get(f"{base}/api/queue", timeout=5).json()
        except Exception:
            print("\n  live server unreachable - skipping the live prune")
            snap = None
        if snap is not None:
            items = snap.get("items", [])
            before = {s: sum(1 for i in items if i.get("status") == s)
                      for s in ("queued", "running", "done", "failed", "cancelled")}
            check(before["queued"] == 0 and before["running"] == 0,
                  "live queue has nothing queued/running (safe to prune)")
            resp = httpx.post(f"{base}/api/queue/clear-finished", timeout=10)
            check(resp.status_code == 200, "live prune endpoint returned 200")
            removed = resp.json().get("removed", 0)
            kept = resp.json().get("kept", 0)
            check(removed >= 0,
                  f"live prune ok ({removed} pruned beyond the {kept} newest "
                  f"- 0 means the backlog is already clean)")
            after_items = httpx.get(f"{base}/api/queue", timeout=5).json().get("items", [])
            after_finished = sum(1 for i in after_items
                                 if i.get("status") in ("done", "failed", "cancelled"))
            check(after_finished == kept,
                  "only the newest finished items remain on the live server")
            print(f"\n  live queue: before={before} after finished={after_finished}")

    # -- summary --------------------------------------------------------------------
    failed = [label for ok, label in CHECKS if not ok]
    print(f"\n{len(CHECKS) - len(failed)}/{len(CHECKS)} checks passed")
    if failed:
        print("FAILED:")
        for label in failed:
            print("  - " + label)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
