"""Unit tests for the 0.10 reliability fixes.

Covers the bugs that made runs die or litter the desktop:
  - browser opens ONE normal window (never fullscreen/maximized)
  - tasks run in the SHARED pool window; one tab per task, no new windows
  - navigate is forced to reuse the current tab (one-tab policy)
  - the approval gate waits indefinitely (no 5-minute auto-cancel)
  - weird event payloads can no longer kill the run via the JSON logger
  - cancelled approval waits still clear the pending card
  - a stop while paused resolves the card (no stale approval after cancel)
  - a dead browser is discarded, not restarted under the caller's feet
  - the queue worker survives a status that has no mapping (KeyError bug)

Run:  .venv/Scripts/python scripts/test_reliability.py
"""
from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import sys
import tempfile
import time

os.environ.setdefault("HEADLESS", "true")
os.environ["GATE_MODE"] = "supervised"  # asserts card behavior; the live .env may say auto

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from browser_use import ActionResult  # noqa: E402

from lazypcuser.browserpool import BrowserPool, pool  # noqa: E402
from lazypcuser.gate import SYSTEM_RULES_PROMPT, classify  # noqa: E402
from lazypcuser.runner import _GatedRegistry, _browser_kwargs  # noqa: E402
from lazypcuser.session import Session, _sanitize  # noqa: E402


class _StubSession:
    logger = logging.getLogger("reliability-test")
    cdp_client = None


async def main() -> int:
    problems: list[str] = []

    # 1. Window shape: one normal window, no fullscreen, no orphans.
    kw = _browser_kwargs(type("S", (), {"headless": False, "browser_profile_dir": "",
                                        "browser_executable": ""})())
    if kw.get("keep_alive") is not True:
        problems.append(f"pool sessions must keep the window alive across tasks "
                        f"(keep_alive), got {kw.get('keep_alive')}")
    ws = kw.get("window_size") or {}
    if not (800 <= ws.get("width", 0) <= 1920 and 600 <= ws.get("height", 0) <= 1200):
        problems.append(f"window_size should be a normal window, got {ws}")
    if not kw.get("window_position"):
        problems.append("window_position missing - browser defaults to maximized without it")

    # 2. Prompt rule: the model is told to stay in one window/tab.
    if "new_tab" not in SYSTEM_RULES_PROMPT:
        problems.append("SYSTEM_RULES_PROMPT missing the one-window (new_tab) rule")

    # 3. navigate is rewritten to reuse the current tab at the gate choke point.
    seen_params: dict = {}

    async def fake_original(action_name, params, **kwargs):
        seen_params.update(params)
        return ActionResult(extracted_content="ok")

    session = Session(session_id="reliability-test", task="t")
    session.log_path = __import__("pathlib").Path(tempfile.gettempdir()) / "reliability-test.jsonl"
    gated = _GatedRegistry(fake_original, session).execute_action
    await gated("navigate", {"url": "http://example.com", "new_tab": True},
                browser_session=_StubSession())
    if seen_params.get("new_tab") is not False:
        problems.append(f"navigate new_tab must be forced False, got {seen_params.get('new_tab')}")

    # 4. The gate must not auto-cancel while waiting for the human.
    src = inspect.getsource(sys.modules["lazypcuser.session"])
    if "wait_for(req.future" in src:
        problems.append("approval still uses a timed wait_for - runs die while paused")

    # 5. Hostile event payloads must never crash emit (JSON-logger bug).
    class Weird:
        def __str__(self):
            return "weird-object"

    _sanitize_probe = {"a": {"b": [Weird(), 1.5]}, "c": Weird()}
    _sanitize(_sanitize_probe)
    try:
        json.dumps(_sanitize_probe)
    except (TypeError, ValueError) as exc:
        problems.append(f"_sanitize left payload unserializable: {exc}")

    await session.emit("action", action="x", params={"obj": Weird()})
    try:
        json.loads(session.log_path.read_text(encoding="utf-8").splitlines()[-1])
    except (TypeError, ValueError) as exc:
        problems.append(f"emit log line unparseable: {exc}")

    # 6. Approval cleared even when the waiter is cancelled (finally clause).
    waiter = asyncio.create_task(session.request_approval(
        kind="action", action="click", params={}, decision=classify("click", {})))
    for _ in range(100):
        if session.approval is not None:
            break
        await asyncio.sleep(0.05)
    if session.approval is None:
        problems.append("approval never reached the gate")
    else:
        waiter.cancel()
        try:
            await waiter
        except asyncio.CancelledError:
            pass
        await asyncio.sleep(0.05)
        if session.approval is not None:
            problems.append("cancelled wait left a stale approval card")

    # 6b. A stop while paused RESOLVES the pending card: request_approval must
    # return a cancel verdict instead of the wait dying with the card stuck.
    session.stop_requested = True
    stop_task = asyncio.create_task(session.request_approval(
        kind="action", action="click", params={}, decision=classify("click", {})))
    for _ in range(100):
        if session.approval is not None:
            break
        await asyncio.sleep(0.05)
    if session.approval is None:
        problems.append("second approval never reached the gate")
    else:
        # What main.py's stop endpoint does:
        session.resolve_approval(session.approval.id,
                                 {"action": "cancel", "comment": "Stopped by user"})
        verdict = await stop_task
        if verdict.get("action") != "cancel":
            problems.append(f"stop-resolved verdict wrong: {verdict.get('action')}")
        if session.approval is not None:
            problems.append("stop left a stale approval card")
    session.stop_requested = False

    # 7. Normal approval round-trip still works and clears the card.
    async def answer():
        for _ in range(100):
            if session.approval is not None:
                break
            await asyncio.sleep(0.05)
        assert session.resolve_approval(session.approval.id, {"action": "approve"})
    results = await asyncio.wait_for(asyncio.gather(
        session.request_approval(kind="action", action="input", params={},
                                 decision=classify("input", {})),
        answer()), timeout=10)
    got = results[0]
    if got.get("action") != "approve" or session.approval is not None:
        problems.append("approve round-trip failed or left a stale card")

    # 8. Pool: dead sessions are DISCARDED (window stays closed) until the
    # next task needs it - no eager window popping, no stale handle reuse.
    test_pool = BrowserPool(lambda: {})

    class _DeadSession:
        kill_calls = 0

        async def kill(self):
            type(self).kill_calls += 1

        async def start(self):
            return None

    test_pool._session = _DeadSession()
    await test_pool.discard_session()
    if test_pool._session is not None:
        problems.append("discard_session left a stale session handle")
    if _DeadSession.kill_calls != 1:
        problems.append(f"discard_session should kill the old browser once, "
                        f"called kill { _DeadSession.kill_calls }x")

    # 9. Pool: mutual exclusion - the second claimer waits for the first.
    # Runs against a FAKE browser (no window) so the suite stays fast and
    # deterministic; the real-window path is covered by scripts/e2e_test.py.
    class _FakeBrowser:
        def __init__(self):
            self.cleaned = 0

        async def start(self):
            return None

        async def kill(self):
            return None

        async def clear_cookies(self):
            return None

        async def navigate_to(self, url, new_tab=False):
            return None

        async def get_tabs(self):
            return []

        @property
        def agent_focus_target_id(self):
            return None

        async def _cdp_close_page(self, tid):
            return None

    async def two_tasks():
        p = BrowserPool(lambda: {})

        # Patch _ensure_session so no real window opens: the pool gets a
        # _FakeBrowser instead of a BrowserSession.
        async def _patched_ensure(self):
            async with self._start_lock:
                if self._session is None:
                    self._session = _FakeBrowser()
                    self._last_cleanup = 0.0
                return self._session

        p._ensure_session = _patched_ensure.__get__(p, BrowserPool)  # type: ignore[method-assign]

        inside = 0
        max_inside = 0

        async def use(idx: int):
            nonlocal inside, max_inside
            async with p.session() as bs:
                inside += 1
                max_inside = max(max_inside, inside)
                await asyncio.sleep(0.02)
                bs._marker = idx  # type: ignore[attr-defined]
                if getattr(bs, "_marker", None) != idx:
                    problems.append(f"pool loaned the same state to two tasks ({idx})")
                inside -= 1

        await asyncio.wait_for(asyncio.gather(use(1), use(2)), timeout=30)
        return p, max_inside

    used_pool, max_inside = await two_tasks()
    if max_inside > 1:
        problems.append(f"pool allowed {max_inside} tasks in the browser at once")
    if not used_pool.is_running:
        problems.append("pool session should still exist after tasks (window stays up)")
    if not isinstance(used_pool._session, _FakeBrowser):
        problems.append("pool loaned something other than the shared session")

    # 10. Queue worker: an unmapped session status (e.g. 'waiting') must not
    # kill the worker - the very bug that froze task loading.
    from lazypcuser.queue import QueueItem, TaskQueue

    async def _noop_task():
        await asyncio.sleep(0)

    q = TaskQueue()
    item = QueueItem(id="q1", task="demo", added=time.time())
    item.status = "running"
    await asyncio.wait_for(q._wait_session(
        type("S", (), {"task_ref": _noop_task(),
                       "status": "waiting",
                       "result_text": None,
                       "error": None})(), item), timeout=10)
    if item.status != "failed":
        problems.append(f"unmapped session status should map to failed, got {item.status}")

    print("reliability checks:")
    for line in (
        f"  window: {ws.get('width')}x{ws.get('height')} at {kw['window_position']}, "
        f"keep_alive={kw.get('keep_alive')} (pool-owned)",
        "  one-window rule in prompt + navigate rewrite: ok" if not problems else "  (see failures)",
        "  gate wait: unbounded, cancellation-safe, card cleared, stop resolves card",
        "  pool: exclusive loans, discard-on-death, no eager restarts",
        "  queue: unmapped statuses fail the item, not the worker",
        "  emit: hostile payloads sanitized, log line parseable",
    ):
        print(line)

    print("\n" + ("RELIABILITY PASS" if not problems else f"RELIABILITY FAIL: {problems}"))
    return 0 if not problems else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
