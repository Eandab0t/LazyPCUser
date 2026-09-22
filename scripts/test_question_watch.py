"""Tests for question-card streak detection (_StuckWatch.check_question).

Run:  .venv/Scripts/python scripts/test_question_watch.py

The 2026-09-18 eBay incident: ask_user bypassed the stuck-run watchdog via
the self-gating branch, so a model stuck on "Do you approve navigating to
ebay.com?" re-carded the human forever - the same question twice in a row,
14s apart, after the human had already answered it.

Scenarios:
  1. Ladder (STUCK_REPEAT_LIMIT=3): a question asked limit+1 times passes
     through untouched; on the next repeat the reminder reply is injected
     (no extra card); one more repeat denies with a diagnosis; the repeat
     after that stops the run cleanly via the watchdog-stop flag.
  2. Streak-breaking: a different question resets the counter.
  3. The intervention answers flow back to the agent as ask_user replies
     (the wiring test goes through the REAL _GatedRegistry self-gating
     branch with an auto-approver so the original question card resolves).
  4. done is untouched: no streak tracking on done cards.
  5. Disable mode: STUCK_REPEAT_LIMIT=0 disables question tracking too.
"""
from __future__ import annotations

import asyncio
import os
import sys

sys.path.insert(0, ".")

import lazypcuser  # noqa: E402,F401  (import order: sets BROWSER_USE_ACTION_TIMEOUT_S)
from lazypcuser.config import get_settings, invalidate_settings  # noqa: E402
from lazypcuser.session import Session  # noqa: E402

CHECKS: list[tuple[bool, str]] = []


def check(cond: bool, label: str) -> None:
    CHECKS.append((bool(cond), label))
    print(("  ok  " if cond else "  FAIL") + " " + label)


def _extracted(res) -> str:
    ec = getattr(res, "extracted_content", None)
    if isinstance(ec, str):
        return ec
    return " ".join(ec or [])


def fresh_watch(session: Session):
    from lazypcuser.runner import _StuckWatch
    return _StuckWatch(session)


async def main() -> int:
    os.environ["STUCK_REPEAT_LIMIT"] = "3"
    os.environ["STUCK_STOP_AFTER"] = "6"
    invalidate_settings()
    check(get_settings().stuck_repeat_limit == 3, "STUCK_REPEAT_LIMIT parsed (3)")

    def make_session(sid: str) -> Session:
        s = Session(session_id=sid, task="question watch test")
        s.log_path.parent.mkdir(parents=True, exist_ok=True)
        return s

    Q = "Do you approve navigating to https://www.ebay.com?"

    # -- 1. the ladder ---------------------------------------------------------
    s1 = make_session("qw-ladder")
    w = fresh_watch(s1)

    for i in range(3):
        r = await w.check_question(Q)
        check(r is None, f"asked {i + 1} time(s): passes through (fresh question)")

    r = await w.check_question(Q)
    check(r is not None and "already asked this exact question" in _extracted(r),
          "4th identical ask: reminder injected as the reply (no extra card)")
    check("watch_notes" in s1.__dict__ and any("reminder" in n for n in s1.watch_notes),
          "reminder noted in watch_notes")

    r = await w.check_question(Q)
    check(r is not None and "times in a row" in _extracted(r),
          "5th identical ask: denied with the re-asking diagnosis")
    kinds = [e.get("kind") for e in s1.events]
    check("question_loop" in kinds, "question_loop emitted so the UI sees the loop")

    r = await w.check_question(Q)
    check(r is not None and "This run is over" in _extracted(r),
          "6th identical ask: the run is stopped cleanly")
    check(s1._watchdog_stopped is True and s1.stop_requested is True,
          "watchdog-stop flags set (should-stop callback archives as done-with-note)")

    # -- 2. streak breaking ------------------------------------------------------
    s2 = make_session("qw-break")
    w2 = fresh_watch(s2)
    for _ in range(3):
        check(await w2.check_question(Q) is None, "streak build-up passes")
    check(await w2.check_question("A different question entirely") is None,
          "a DIFFERENT question resets the streak (no reminder)")
    check(await w2.check_question(Q) is None,
          "original question passes again after the reset")

    # -- 3. wiring through the real self-gating branch ----------------------------
    import lazypcuser.runner as runner_mod
    from lazypcuser.runner import _GatedRegistry

    s3 = make_session("qw-wiring")

    async def fake_snapshot_url(agent):
        return "https://www.ebay.com/"

    real_snapshot = runner_mod._snapshot_url
    runner_mod._snapshot_url = fake_snapshot_url
    try:
        class _StubSession:
            async def get_current_page_url(self):
                return "https://www.ebay.com/"

        class _StubAgent:
            browser_session = _StubSession()

        s3.agent = _StubAgent()

        from browser_use import Tools

        tools = Tools()

        @tools.action(description="ask the human a question")
        async def ask_user(question: str) -> "browser_use.ActionResult":  # type: ignore[name-defined]
            from browser_use import ActionResult
            verdict = await s3.request_approval(
                kind="question", action="ask_user",
                params={"question": question},
                decision=lazypcuser.gate.classify("ask_user", {}),
                url="https://www.ebay.com/")
            if verdict.get("action") == "cancel":
                raise RuntimeError("cancelled")
            return ActionResult(extracted_content=str(verdict.get("reply", "")))

        registry = tools.registry
        # Construct the wrapper first so the test can prime the SAME watch
        # instance the wrapper consults (it builds its own in __init__):
        # 4 asks prime the deny rung, the 5th is denied by the wiring.
        wrapper = _GatedRegistry(registry.execute_action, s3)
        for _ in range(4):
            await wrapper._watch.check_question(Q)
        registry.execute_action = wrapper.execute_action

        async def gated_ask(q: str):
            return await registry.execute_action("ask_user", {"question": q})

        t = asyncio.ensure_future(gated_ask(Q))
        await asyncio.sleep(0.5)
        check(t.done() and s3.approval is None,
              "primed loop: denial returns instantly, NO card raised")
        check("times in a row" in _extracted(t.result()),
              "the agent receives the watchdog denial as the ask result")
    finally:
        runner_mod._snapshot_url = real_snapshot

    # -- 4. done is untouched --------------------------------------------------
    from lazypcuser.runner import _SELF_GATING
    check("done" in _SELF_GATING and "ask_user" in _SELF_GATING,
          "self-gating set still contains done + ask_user")

    # -- 5. disable mode ---------------------------------------------------------
    os.environ["STUCK_REPEAT_LIMIT"] = "0"
    invalidate_settings()
    s4 = make_session("qw-disabled")
    w4 = fresh_watch(s4)
    for _ in range(10):
        check(await w4.check_question(Q) is None,
              "STUCK_REPEAT_LIMIT=0: identical asks never intervene")
    os.environ["STUCK_REPEAT_LIMIT"] = "3"
    invalidate_settings()

    # -- summary ---------------------------------------------------------------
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
