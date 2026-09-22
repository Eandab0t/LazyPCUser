"""Live check: task labels really land in the shared window's tab title.

Boots the mock LLM + the real app + a real (headless) browser through the
pool, runs one approve-flow task, and asserts:

  1. during the run, the active tab's title carries the "[task…]" prefix,
  2. after the run, the parked tab's title is the idle marker again.

Run:  .venv/Scripts/python scripts/test_tab_title_live.py
"""
from __future__ import annotations

import os
import sys
import threading
import time

os.environ["OLLAMA_BASE_URL"] = "http://127.0.0.1:8990/v1"
os.environ["OLLAMA_MODEL"] = "mock"
os.environ["OLLAMA_API_KEY"] = "ollama"
os.environ["HEADLESS"] = "true"
os.environ["HOST"] = "127.0.0.1"
os.environ["PORT"] = "8126"
os.environ["BROWSER_PROFILE_DIR"] = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "logs", "title_test_profile")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import httpx  # noqa: E402

BASE = "http://127.0.0.1:8126"

TASK = "Title check: go to example.com and extract the main heading."


def start_mock_llm() -> None:
    import mock_llm

    thread = threading.Thread(
        target=mock_llm.ThreadingHTTPServer(
            ("127.0.0.1", mock_llm.PORT), mock_llm.Handler).serve_forever,
        daemon=True,
    )
    thread.start()


def start_app() -> None:
    import uvicorn

    from lazypcuser.main import app

    config = uvicorn.Config(app, host="127.0.0.1", port=8126, log_level="warning")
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


async def read_title() -> str:
    """Read the shared window's active tab title through the pool."""
    from lazypcuser.browserpool import pool

    if not pool.is_running:
        return ""
    try:
        return await pool.get_active_tab_title()
    except Exception:
        return ""


def main() -> int:
    start_mock_llm()
    start_app()

    with httpx.Client(timeout=20) as client:
        wait_http_ready(client)
        snap = client.post(f"{BASE}/api/sessions", json={"task": TASK}).json()
        sid = snap["id"]
        print(f"session {sid} started")

        # While the run is live (mock script navigates then asks), poll the
        # tab title until the label shows up.
        saw_label = ""
        deadline = time.time() + 150
        while time.time() < deadline:
            title = _run(read_title())
            if title.startswith("[") and TASK[:20] in title:
                saw_label = title
                break
            time.sleep(0.5)

        # Drive the gates to completion (same shape as e2e_test.py).
        def wait_for(predicate, what):
            d = time.time() + 150
            last = {}
            while time.time() < d:
                last = client.get(f"{BASE}/api/sessions/{sid}").json()
                if predicate(last):
                    return last
                time.sleep(0.4)
            raise TimeoutError(f"timed out waiting for {what}; last={last.get('status')}")

        q = wait_for(lambda s: s["approval"] is not None
                     and s["approval"]["kind"] == "question", "ask_user gate")
        client.post(f"{BASE}/api/sessions/{sid}/approval",
                    json={"approval_id": q["approval"]["approval_id"],
                          "action": "reply", "reply": "Example Domain"})
        ap = wait_for(lambda s: s["approval"] is not None
                      and s["approval"]["kind"] == "action", "done gate")
        client.post(f"{BASE}/api/sessions/{sid}/approval",
                    json={"approval_id": ap["approval"]["approval_id"],
                          "action": "approve"})
        final = wait_for(lambda s: s["status"] in ("done", "error", "stopped"),
                         "final status")

        # After completion the pool parks the tab: idle marker expected.
        time.sleep(1.5)
        idle_title = _run(read_title())

        print(f"live title : {saw_label!r}")
        print(f"final title: {idle_title!r}  (session: {final['status']})")

        problems = []
        if not saw_label:
            problems.append("task label never appeared in the tab title")
        if final["status"] != "done":
            problems.append(f"session did not finish cleanly: {final['status']}")
        if idle_title != "LazyPCUser — idle":
            problems.append(f"tab title not reset to the idle marker: {idle_title!r}")
        print("TAB TITLE " + ("PASS" if not problems else f"FAIL: {problems}"))
        return 0 if not problems else 1


def _run(coro):
    import asyncio
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if loop is None:
        return asyncio.run(coro)
    return asyncio.get_event_loop().run_until_complete(coro)


if __name__ == "__main__":
    sys.exit(main())
