"""Tests for the stuck-run watchdog (_StuckWatch in runner.py).

Run:  .venv/Scripts/python scripts/test_stuck_watch.py

Scenarios:
  1. Ladder on a streak: limit-1 passes, streak==limit auto-denies with a
     diagnosis the agent can read, streak==limit+1 raises a QUESTION card
     to the human, streak>=stop_after ends the run cleanly.
  2. Non-streak actions never trigger: different params break the streak,
     interleaved actions reset it, exempt actions (scroll/wait) never count.
  3. Disabled mode (STUCK_REPEAT_LIMIT=0) passes everything through.
  4. Wiring: _GatedRegistry.execute_action returns the watchdog verdict
     before the gate for repeats, and a normal (non-repeat) action still
     flows through to the gate untouched.
  5. Result-text annotation: _watchdog_stopped produces the wrap-up note.
"""
from __future__ import annotations

import asyncio
import sys

sys.path.insert(0, ".")

import lazypcuser  # noqa: E402,F401  (import order: sets BROWSER_USE_ACTION_TIMEOUT_S)
from lazypcuser.config import get_settings, invalidate_settings  # noqa: E402
from lazypcuser.session import Session  # noqa: E402

CHECKS: list[tuple[bool, str]] = []


def check(cond: bool, label: str) -> None:
    CHECKS.append((bool(cond), label))
    print(("  ok  " if cond else "  FAIL") + " " + label)


def fresh_watch(session: Session):
    from lazypcuser.runner import _StuckWatch

    return _StuckWatch(session)


def call(watch, action: str, params: dict):
    return watch.check(action, params)


async def main() -> int:
    import os

    os.environ["STUCK_REPEAT_LIMIT"] = "3"
    os.environ["STUCK_STOP_AFTER"] = "6"
    # Pin the gate mode: the live app may have GATE_MODE=auto in .env (the
    # header toggle persists), which would free MEDIUM clicks and break the
    # card-behavior assertions below.
    os.environ["GATE_MODE"] = "supervised"
    invalidate_settings()
    settings = get_settings()
    check(settings.stuck_repeat_limit == 3, "config knob STUCK_REPEAT_LIMIT parsed (3)")
    check(settings.stuck_stop_after == 6, "config knob STUCK_STOP_AFTER parsed (6)")

    session = Session(session_id="watch-test", task="watchdog test")
    session.log_path.parent.mkdir(parents=True, exist_ok=True)

    # -- 1. the ladder ----------------------------------------------------------
    w = fresh_watch(session)
    click = {"index": 3115}

    r = await call(w, "click", click)
    check(r is None, "streak 1: passes through")
    r = await call(w, "click", click)
    check(r is None, "streak 2: passes through")
    r = await call(w, "click", click)
    check(r is None, "streak 3 (limit-1): still passes")
    r = await call(w, "click", click)
    check(r is not None and "watchdog" in r.extracted_content,
          "streak 4 (== limit): auto-denied with diagnosis")
    check("[watchdog]" in r.extracted_content and "Do NOT repeat" in r.extracted_content,
          "denial text tells the agent to change approach")
    check(session.watch_notes and "click" in session.watch_notes[-1],
          "watch_notes recorded the intervention")

    # streak 5 raises the question card - the call must run as a task so the
    # test can resolve the card while it waits (awaiting inline would deadlock).
    t5 = asyncio.ensure_future(call(w, "click", click))
    for _ in range(250):
        if session.approval is not None:
            break
        await asyncio.sleep(0.02)
    check(session.approval is not None and session.approval.kind == "question",
          "streak limit+1 raised a QUESTION card to the human")
    q = session.approval.params.get("question", "")
    check("repeated" in q and "click" in q, "question names the looping action")

    # reply path: guidance becomes the deny comment
    session.resolve_approval(session.approval.id, {"action": "reply",
                                                   "reply": "the file already saved - call done now"})
    r = await asyncio.wait_for(t5, timeout=15)
    check(r is not None and r.extracted_content.startswith("[watchdog]"),
          "post-question denial still returns an ActionResult")
    check("the human was asked and said" in r.extracted_content
          and "call done now" in r.extracted_content,
          "human guidance is embedded in the denial the agent reads")

    # streak 6: inside ladder (limit+2) -> generic deny again
    r = await call(w, "click", click)
    check(r is not None and "already failed repeatedly" in r.extracted_content,
          "streak limit+2: generic deny")

    # streak 7 (>= stop_after): clean stop
    r = await call(w, "click", click)
    check(r is not None, "streak >= stop_after: denial returned")
    check(session.stop_requested, "stop_requested set for the should-stop callback")
    check(session._watchdog_stopped, "_watchdog_stopped set (run ends as done+note)")

    # -- 2. non-streak safety ---------------------------------------------------
    session2 = Session(session_id="watch-test-2", task="watchdog safety")
    session2.log_path.parent.mkdir(parents=True, exist_ok=True)
    w2 = fresh_watch(session2)
    for i in range(5):
        r = await call(w2, "click", {"index": 100 + i})
    check(r is None, "different params each time: never triggers (not a streak)")

    r = await call(w2, "click", {"index": 500})
    r = await call(w2, "extract", {"goal": "price"})
    r = await call(w2, "click", {"index": 500})
    check(r is None, "interleaved different action breaks the streak")

    for _ in range(8):
        r = await call(w2, "scroll", {"down": True, "pages": 1})
    check(r is None, "exempt action (scroll) never triggers despite repeats")
    for _ in range(8):
        r = await call(w2, "wait", {"seconds": 3})
    check(r is None, "exempt action (wait) never triggers despite repeats")

    # -- 3. disabled mode -------------------------------------------------------
    os.environ["STUCK_REPEAT_LIMIT"] = "0"
    invalidate_settings()
    w3 = fresh_watch(Session(session_id="watch-test-3", task="disabled"))
    w3.session.log_path.parent.mkdir(parents=True, exist_ok=True)
    for _ in range(10):
        r = await call(w3, "click", {"index": 9})
    check(r is None, "STUCK_REPEAT_LIMIT=0 disables the watchdog entirely")
    os.environ["STUCK_REPEAT_LIMIT"] = "3"
    invalidate_settings()

    # -- 4. wiring through _GatedRegistry ---------------------------------------
    # NOTE: a bare custom action on an empty URL classifies MEDIUM + trusted
    # (about:blank rule) and runs WITHOUT the gate by design - which makes it
    # the perfect probe for the watchdog alone. The gate path is probed with
    # a mutating action on an untrusted URL.
    import lazypcuser.runner as runner_mod
    from browser_use import Tools

    from lazypcuser.runner import _GatedRegistry

    s = Session(session_id="watch-test-4", task="wiring")
    s.log_path.parent.mkdir(parents=True, exist_ok=True)
    tools = Tools()

    @tools.action(description="echo test action")
    async def echo_test(value: str) -> "browser_use.ActionResult":  # type: ignore[name-defined]
        from browser_use import ActionResult
        return ActionResult(extracted_content=f"echo:{value}")

    registry = tools.registry
    registry.execute_action = _GatedRegistry(registry.execute_action, s).execute_action

    async def gated(name: str, params: dict):
        return await registry.execute_action(name, params, browser_session=None)

    # (a) watchdog on a free-running action: 3 executes, 4th denied pre-exec
    for i in range(3):
        res = await gated("echo_test", {"value": "same"})
        check(f"echo:same" in _extracted(res), f"free action executes (streak {i + 1})")
    check(len(s.watch_notes) == 0, "three identical runs: watchdog silent (streak=3)")
    t = asyncio.ensure_future(gated("echo_test", {"value": "same"}))
    await asyncio.sleep(0.4)
    check(t.done(), "streak 4 denied instantly through the wrapper (no execution)")
    res = t.result()
    check("[watchdog]" in _extracted(res), "wrapper returned the watchdog denial")

    # (b) the gate still sees non-repeat actions: click on an untrusted page
    orig_snap = runner_mod._snapshot_url

    async def fake_snap(agent):
        return "https://some-untrusted.example/page"

    runner_mod._snapshot_url = fake_snap
    try:
        t = asyncio.ensure_future(gated("click", {"index": 5}))
        for _ in range(200):
            if s.approval is not None:
                break
            await asyncio.sleep(0.02)
        check(s.approval is not None and s.approval.kind == "action",
              "non-repeat mutating action still reaches the gate (watchdog passthrough)")
        s.resolve_approval(s.approval.id, {"action": "deny", "comment": "not this one"})
        res = await asyncio.wait_for(t, timeout=15)
        check("not this one" in _extracted(res),
              "gate denial flows normally after watchdog passthrough")
    finally:
        runner_mod._snapshot_url = orig_snap

    # -- 5. result-text annotation ----------------------------------------------
    from lazypcuser.runner import _annotate_watchdog_stop

    s.result_text = "Task finished partially."
    _annotate_watchdog_stop(s)
    check("watchdog" not in (s.result_text or ""), "no note when not watchdog-stopped")
    s._watchdog_stopped = True
    _annotate_watchdog_stop(s)
    check("stuck-run watchdog" in (s.result_text or ""),
          "watchdog stop appends the wrap-up note to result_text")

    bad = [label for ok, label in CHECKS if not ok]
    print()
    if bad:
        print(f"STUCK WATCH FAIL: {len(bad)} failing checks")
        return 1
    print(f"STUCK WATCH PASS ({len(CHECKS)} checks)")
    return 0


def _extracted(result) -> str:
    item = result[-1] if isinstance(result, list) and result else result
    return str(getattr(item, "extracted_content", "") or "")


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
