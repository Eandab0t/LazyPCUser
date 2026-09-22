"""Regression tests for the 2026-09-18 'everything wedged' incident.

Run:  .venv/Scripts/python scripts/test_startup_recovery.py

Incident: four copies of one task piled up - task 1 parked at an ask_user
"Do you approve navigating to ebay.com?" card (the model was asking
permission for a plain navigation), tasks 2-3 queued behind the serial pool
lock showing eternal 'starting' with no run log, and a Stop click during the
pool-lock wait cancelled the task WITHOUT any CancelledError handler on that
path - the session stayed 'starting' forever.

Covers:
  1. Stop during the pre-agent phase of _agent_main (pool-lock wait) ends the
     session 'stopped', emits 'cancelled', and archives - never 'starting'
     forever.
  2. The supervision prompt forbids permission-seeking ask_user (the gate
     shows cards automatically; asking "Do you approve...?" is always wrong).
  3. The watchdog deny text teaches the same (ask_user loops get diagnosed).
"""
from __future__ import annotations

import asyncio
import json
import os
import sys

sys.path.insert(0, ".")

os.environ["OLLAMA_BASE_URL"] = "http://127.0.0.1:8990/v1"
os.environ["OLLAMA_MODEL"] = "mock"
os.environ["OLLAMA_API_KEY"] = "ollama"
os.environ["HEADLESS"] = "true"

import lazypcuser  # noqa: E402,F401
from lazypcuser.config import get_settings, invalidate_settings  # noqa: E402
from lazypcuser.session import Session  # noqa: E402

CHECKS: list[tuple[bool, str]] = []


def check(cond: bool, label: str) -> None:
    CHECKS.append((bool(cond), label))
    print(("  ok  " if cond else "  FAIL") + " " + label)


async def main() -> int:
    invalidate_settings()
    check(get_settings().base_url.startswith("http://127.0.0.1:8990"),
          "mock LLM configured for the test")

    # -- 1. Stop while waiting for the browser (the wedge) -------------------
    import lazypcuser.runner as runner_mod

    real_run_once = runner_mod._run_agent_once

    async def hanging_run_once(session, task_text, settings, persistent, attempt):
        # Stands in for the pool-lock wait / Chromium startup: the phase where
        # the session is 'starting' and no cancel handler used to exist.
        await asyncio.sleep(3600)

    runner_mod._run_agent_once = hanging_run_once
    sid = "wedge-test-1"
    try:
        session = Session(session_id=sid, task="wedged startup test")
        session.log_path.parent.mkdir(parents=True, exist_ok=True)
        check(session.status == "starting", "session starts life as 'starting'")

        task = asyncio.create_task(runner_mod._agent_main(session, "wedged startup test"))
        await asyncio.sleep(0.3)
        check(session.status == "starting" and not task.done(),
              "pre-agent phase: still 'starting' (as designed)")

        # The user presses Stop on a session that never reached 'running'.
        session.stop_requested = True
        task.cancel()
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 5)

        check(session.status == "stopped",
              "cancel during the pool wait ends 'stopped' (was: eternal 'starting')")
        kinds = [e.get("kind") for e in session.events]
        check("cancelled" in kinds, "'cancelled' emitted so the UI shows the stop")
        hist = [e for e in lazypcuser.read_history() if e.get("id") == sid]
        check(bool(hist) and hist[0].get("status") == "stopped",
              "session archived to history (queue worker can finalize its item)")
        check(session.error is None or not session.error,
              "a user stop is not recorded as an error")
    finally:
        runner_mod._run_agent_once = real_run_once
        # Clean the test's entries out of the shared history index + run log.
        try:
            entries = [e for e in lazypcuser.read_history() if e.get("id") != sid]
            lazypcuser.HISTORY_FILE.write_text(
                json.dumps(entries, indent=2), encoding="utf-8")
            import contextlib
            with contextlib.suppress(OSError):
                os.remove(lazypcuser.DATA_DIR / "runs" / f"{sid}.jsonl")
        except OSError:
            pass

    # -- 2. the prompt contract ----------------------------------------------
    from lazypcuser.gate import SYSTEM_RULES_PROMPT

    check("never call ask_user to request approval" in SYSTEM_RULES_PROMPT,
          "rule 1: the gate shows cards automatically - never ask permission")
    check("NEVER use ask_user to ask whether you may navigate, click, "
          "fill a form, or continue" in SYSTEM_RULES_PROMPT,
          "rule 8: ask_user is for questions/values only, never permission")
    check("a \"Do you approve...?\" ask_user question is always wrong"
          in SYSTEM_RULES_PROMPT,
          "rule 8 names the exact failure the local model produced")

    # -- 3. the watchdog deny text --------------------------------------------
    src = open("lazypcuser/runner.py", encoding="utf-8").read()
    check("never use ask_user to request " in src,
          "watchdog denial diagnoses ask_user permission loops too")

    # -- summary --------------------------------------------------------------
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
