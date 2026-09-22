"""Tests for the pre-done result validator (Pilo-style validate step).

The agent's `done` summary is a self-report; a second LLM call grades the claim
against the task BEFORE the done card reaches the human:
  PASS          -> normal done card (human still approves).
  FAIL          -> no card; the agent gets the objection and keeps working;
                   the human sees a validation_failed event.
  validator err -> fail-open (task completes; a broken validator must not
                   block a genuinely finished run).

Run: .venv/Scripts/python scripts/test_result_validation.py
"""
from __future__ import annotations

import asyncio
import os
import sys

sys.path.insert(0, ".")

os.environ.setdefault("RESULT_VALIDATION", "1")
os.environ.setdefault("OLLAMA_MODEL", "test-model")

from lazypcuser.config import invalidate_settings  # noqa: E402
from lazypcuser.session import Session  # noqa: E402
import lazypcuser.runner as runner_mod  # noqa: E402
from lazypcuser.runner import _Validator, _validator  # noqa: E402

PASS = FAIL = 0


def check(cond, label):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ok  {label}")
    else:
        FAIL += 1
        print(f" FAIL {label}")


class FakeResp:
    def __init__(self, text):
        self.completion = text


class FakeLLM:
    """Scripted replies; raises if scripted_exc is set."""

    def __init__(self, replies=None, exc=None):
        self.replies = list(replies or [])
        self.exc = exc
        self.calls = []

    async def ainvoke(self, messages):
        self.calls.append(messages[-1].content if messages else "")
        if self.exc is not None:
            raise self.exc
        return FakeResp(self.replies.pop(0) if self.replies else "PASS")


def fresh_session(task="Find a good wireless mouse under $30 online"):
    s = Session(session_id=f"val-{os.urandom(3).hex()}", task=task)
    s.log_path.parent.mkdir(parents=True, exist_ok=True)
    return s


async def call_done(s, text="I searched and found a Logitech M185 for $17.99."):
    """Invoke the gated `done` tool through the stock registry."""
    from browser_use import Tools

    tools = runner_mod.build_tools(s)
    registry = tools.registry
    return await registry.execute_action("done", {"text": text}, browser_session=None)


def _extracted(res):
    return "".join(getattr(res, "extracted_content", None) or []) \
        if isinstance(getattr(res, "extracted_content", None), list) \
        else (getattr(res, "extracted_content", None) or "")


async def wait_approval(s, timeout=5.0):
    for _ in range(int(timeout / 0.02)):
        if s.approval is not None:
            return s.approval
        await asyncio.sleep(0.02)
    return None


async def main():
    orig_snap = runner_mod._snapshot_url

    async def fake_snap(agent):
        return "https://example.com/page"

    runner_mod._snapshot_url = fake_snap

    # -- 1. PASS -> normal done card, human still approves -------------------
    s = fresh_session()
    s._validator = _Validator(FakeLLM(["PASS"]))
    t = asyncio.ensure_future(call_done(s))
    card = await wait_approval(s)
    check(card is not None and card.kind == "action",
          "PASS claim reaches the human as a done card")
    s.resolve_approval(card.id, {"action": "approve"})
    res = await asyncio.wait_for(t, timeout=10)
    check(getattr(res, "is_done", False), "approved done completes the run")

    # -- 2. FAIL -> no card, agent bounces with the objection ----------------
    s2 = fresh_session()
    s2._validator = _Validator(FakeLLM(["FAIL"]))
    res2 = await asyncio.wait_for(call_done(s2, "I could not find any mice."), 10)
    check(not getattr(res2, "is_done", True), "FAIL claim does not complete the run")
    check("validation" in _extracted(res2).lower(),
          "agent sees the validation objection")
    kinds = [e["kind"] for e in s2.events]
    check("validation_failed" in kinds, "human sees a validation_failed event")
    check(await wait_approval(s2, 0.4) is None, "no approval card on FAIL")

    # -- 3. FAIL then PASS: agent fixed it -> card appears --------------------
    s3 = fresh_session()
    s3._validator = _Validator(FakeLLM(["FAIL", "PASS"]))
    res3a = await asyncio.wait_for(call_done(s3, "Task mostly done I think."), 10)
    check(not getattr(res3a, "is_done", True), "first claim rejected")
    t3 = asyncio.ensure_future(call_done(s3, "Found and bought the Logitech M185 at $17.99."))
    card3 = await wait_approval(s3)
    check(card3 is not None, "corrected claim reaches the human")
    s3.resolve_approval(card3.id, {"action": "deny", "comment": "wrong item"})
    res3b = await asyncio.wait_for(t3, timeout=10)
    check(not getattr(res3b, "is_done", True), "human deny still blocks (gate intact)")

    # -- 4. validator outage -> fail-open -------------------------------------
    s4 = fresh_session()
    s4._validator = _Validator(FakeLLM(exc=RuntimeError("ollama down")))
    t4 = asyncio.ensure_future(call_done(s4))
    card4 = await wait_approval(s4)
    check(card4 is not None, "validator outage fails open -> done card still shows")
    s4.resolve_approval(card4.id, {"action": "approve"})
    res4 = await asyncio.wait_for(t4, timeout=10)
    check(getattr(res4, "is_done", False), "run completes despite validator error")

    # -- 5. grading semantics -------------------------------------------------
    # FAIL anywhere in the reply is a fail (chatty models pad: "FAIL - the
    # claim admits..." and "not FAIL" both fail). PASS anywhere passes.
    # An UNPARSEABLE reply (no PASS and no FAIL - e.g. a scripted JSON blob)
    # is indistinguishable from an outage, so it fails OPEN with a
    # diagnosable reason - a broken grader must never block a finished run.
    s5 = fresh_session()
    v5 = _Validator(FakeLLM(["FAIL - the claim admits partial work"]))
    ok = await v5.check(s5.task, "some claim")
    check(ok is False and "FAIL" in (v5.last_fail_reason or ""),
          "FAIL-padded reply -> fail, raw reply kept as the flag")

    v5b = _Validator(FakeLLM(["PASS - the claim is reasonable."]))
    ok = await v5b.check(s5.task, "some claim")
    check(ok is True, "PASS-padded (chatty) reply -> pass")

    v5c = _Validator(FakeLLM(["{\"verdict\": \"ok\"}"]))
    ok = await v5c.check(s5.task, "some claim")
    check(ok is True and "unparseable" in (v5c.last_fail_reason or ""),
          "unparseable reply fails OPEN with a diagnosable flag")

    # -- 6. disabled mode ------------------------------------------------------
    os.environ["RESULT_VALIDATION"] = "0"
    invalidate_settings()
    s6 = fresh_session()
    check(_validator(s6) is None, "RESULT_VALIDATION=0 disables the validator")
    t6 = asyncio.ensure_future(call_done(s6))
    card6 = await wait_approval(s6)
    check(card6 is not None, "disabled mode: done card shows immediately")
    s6.resolve_approval(card6.id, {"action": "approve"})
    await asyncio.wait_for(t6, timeout=10)

    os.environ["RESULT_VALIDATION"] = "1"
    invalidate_settings()

    # -- 7. prompt sanity -------------------------------------------------------
    v7 = _Validator(FakeLLM([]))
    await v7.check("task text here", "claim text here")
    prompt = v7.llm.calls[0]
    check("task text here" in prompt and "claim text here" in prompt
          and "PASS" in prompt and "FAIL" in prompt,
          "validator prompt embeds task + claim + grading rubric")

    runner_mod._snapshot_url = orig_snap
    print(f"\n{PASS} passed, {FAIL} failed")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
