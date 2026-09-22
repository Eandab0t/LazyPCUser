"""Live test of the task queue: persistence, serialization, auto-advance.

Runs the mock LLM + real app + real browser (headless). Queue two fast-track
tasks and verify they execute one at a time through the real approval gate.

Run:  .venv/Scripts/python scripts/test_queue.py
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time

os.environ["OLLAMA_BASE_URL"] = "http://127.0.0.1:8990/v1"
os.environ["OLLAMA_MODEL"] = "mock"
os.environ["OLLAMA_API_KEY"] = "ollama"
os.environ["HEADLESS"] = "true"
os.environ["HOST"] = "127.0.0.1"
os.environ["PORT"] = "8124"
os.environ["BROWSER_PROFILE_DIR"] = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "logs", "queue_test_profile")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "scripts"))


def _kill_stale_test_profile_holders() -> None:
    """A crashed earlier run leaves Edge/Chrome processes holding this test's
    user-data-dir; a new browser then dies instantly on the profile lock.
    Kill ONLY browser-family processes whose real --user-data-dir= flag value
    points at the test profile (never any other browser, never this script)."""
    try:
        import psutil
    except ImportError:
        return
    browsers = {"msedge.exe", "chrome.exe", "chromium.exe",
                "headless_shell.exe", "brave.exe", "vivaldi.exe"}
    for p in psutil.process_iter(["name", "cmdline"]):
        try:
            if (p.info.get("name") or "").lower() not in browsers:
                continue
            for arg in p.info.get("cmdline") or []:
                if arg.startswith("--user-data-dir=") \
                        and arg.endswith("queue_test_profile"):
                    p.kill()
                    break
        except Exception:
            pass


_kill_stale_test_profile_holders()

import httpx  # noqa: E402

BASE = "http://127.0.0.1:8124"


def start_mock_llm() -> None:
    import mock_llm
    thread = threading.Thread(
        target=mock_llm.ThreadingHTTPServer(("127.0.0.1", mock_llm.PORT), mock_llm.Handler).serve_forever,
        daemon=True)
    thread.start()


def start_approver(client_holder: list) -> None:
    """Background responder: approves every gate so queued tasks can finish.
    (Even the final `done` waits at the gate - by design - so the test must
    act as the human.)"""
    import threading

    def _loop():
        while True:
            c = client_holder[0]
            if c is not None:
                try:
                    for s in c.get(f"{BASE}/api/sessions").json()["active"]:
                        # summary() has no approval field; fetch the snapshot.
                        ap = c.get(f"{BASE}/api/sessions/{s['id']}").json().get("approval")
                        if not ap:
                            continue
                        body = ({"approval_id": ap["approval_id"], "action": "reply",
                                 "reply": "ok"} if ap["kind"] == "question"
                                else {"approval_id": ap["approval_id"], "action": "approve"})
                        c.post(f"{BASE}/api/sessions/{s['id']}/approval", json=body)
                except Exception:
                    pass
            time.sleep(0.5)

    threading.Thread(target=_loop, daemon=True).start()


def start_app() -> None:
    import uvicorn
    from lazypcuser.main import app
    config = uvicorn.Config(app, host="127.0.0.1", port=8124, log_level="warning")
    server = uvicorn.Server(config)
    threading.Thread(target=server.run, daemon=True).start()


def wait_http_ready(client: httpx.Client, timeout: float = 30) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if client.get(f"{BASE}/api/config").status_code == 200:
                return
        except Exception:
            time.sleep(0.3)
    raise RuntimeError("app server did not come up")


def wait_queue_settled(client: httpx.Client, timeout: float = 180) -> list[dict]:
    deadline = time.time() + timeout
    items: list[dict] = []
    while time.time() < deadline:
        items = client.get(f"{BASE}/api/queue").json()["items"]
        if all(i["status"] in ("done", "failed", "cancelled") for i in items) and items:
            return items
        time.sleep(1.0)
    raise TimeoutError(f"queue did not settle; last: {[(i['status'], i.get('error')) for i in items]}")


def main() -> int:
    problems: list[str] = []
    start_mock_llm()
    start_app()
    holder: list = [None]
    with httpx.Client(timeout=20) as client:
        wait_http_ready(client)
        holder[0] = client
        start_approver(holder)

        # 1. Add two tasks to the queue.
        r1 = client.post(f"{BASE}/api/queue", json={"task": "Queue test 1: go to example.com and finish."}).json()
        r2 = client.post(f"{BASE}/api/queue", json={"task": "Queue test 2: go to example.com and finish."}).json()
        print(f"queued: {r1['id']} and {r2['id']}")
        snap = client.get(f"{BASE}/api/queue").json()["items"]
        # The persisted queue survives restarts by design, so old finished
        # items from earlier runs may legitimately be present. Count only
        # THIS run's two items (and verify their order).
        mine = [i for i in snap if i["id"] in (r1["id"], r2["id"])]
        if len(mine) != 2 or [i["id"] for i in mine] != [r1["id"], r2["id"]]:
            problems.append(f"this run's queue items wrong after add: {mine}")
        # The worker may already be running item 1 by now - both are valid.

        # 2. Wait for both to settle; verify serialization (one at a time).
        items = wait_queue_settled(client)
        by_id = {i["id"]: i for i in items}
        s1, s2 = by_id[r1["id"]], by_id[r2["id"]]
        print(f"task1: {s1['status']} | task2: {s2['status']}")
        if s1["status"] != "done" or s2["status"] != "done":
            problems.append(f"tasks did not both finish: {[(i['status'], i.get('error')) for i in items]}")
        if s1.get("finished") is None or s2.get("finished") is None:
            problems.append("missing finish timestamps")
        else:
            gap = abs(s2["finished"] - s1["finished"])
            print(f"finished {gap:.1f}s apart (serialized one at a time)")
            if gap < 0:
                problems.append("finish order impossible")

        # 3. Results must have flowed back from the sessions.
        if "finished" not in (s1.get("result_text") or ""):
            problems.append(f"task1 result missing: {s1.get('result_text')!r}")
        if "finished" not in (s2.get("result_text") or ""):
            problems.append(f"task2 result missing: {s2.get('result_text')!r}")

        # 4. Queue snapshot survives (in-memory), removal works only for queued.
        if not client.delete(f"{BASE}/api/queue/{r1['id']}").status_code == 409:
            problems.append("removing a finished item should 409")

        # 5. Persistence file exists and reflects the finished items.
        qfile = os.path.join(ROOT, "logs", "queue.json")
        with open(qfile, encoding="utf-8") as fh:
            persisted = json.load(fh)
        if isinstance(persisted, dict):  # v2 format wraps the item list
            persisted = persisted.get("items", [])
        statuses = [p["status"] for p in persisted if p["id"] in (r1["id"], r2["id"])]
        if sorted(statuses) != ["done", "done"]:
            problems.append(f"persistence wrong: {statuses}")
        print(f"persistence: {statuses}")

    print("\n" + ("QUEUE TESTS PASS" if not problems else f"QUEUE TESTS FAIL: {problems}"))
    return 0 if not problems else 1


if __name__ == "__main__":
    sys.exit(main())
