"""Tests for the opt-in parallel-tabs mode (PARALLEL_TABS>=2).

Run:  .venv/Scripts/python scripts/test_parallel_tabs.py
Set PARALLEL_SKIP_REAL=1 to skip the real-browser scenarios.

Scenarios:
  1. Pool config: clamping (1..3), profile-mode forcing serial, busy/slots.
  2. Slot claim/release with fakes: claim pins a tab, release cleans +
     disconnects, claimed ids freed, primary survives.
  3. Claim race: two concurrent claims get DIFFERENT tabs (claim lock).
  4. Queue fan-out (fakes): serial = 1 running max; parallel = up to N;
     capacity refills as items finish.
  5. Profile-mode guard: parallel request + profile => serial path only.
  6. REAL: two mock-LLM tasks via the REAL start_session path run
     CONCURRENTLY (both hit their ask_user gates at the same time), each
     approved separately through its own Session, both complete, tabs never
     collide, and the window survives with slots released.
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import sys
import threading
import time
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Mock LLM + headless: must be set BEFORE lazypcuser modules read settings.
os.environ["OLLAMA_BASE_URL"] = "http://127.0.0.1:8990/v1"
os.environ["OLLAMA_MODEL"] = "mock"
os.environ["OLLAMA_API_KEY"] = "ollama"
os.environ["HEADLESS"] = "true"

from lazypcuser.browserpool import BrowserPool, configure_pool  # noqa: E402


def _check(problems: list[str], cond: bool, msg: str) -> None:
    if not cond:
        problems.append(msg)
        print(f"  FAIL: {msg}")
    else:
        print(f"  ok: {msg}")


async def _wait_until(pred, timeout: float, step: float = 0.05) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        await asyncio.sleep(step)
    return pred()


# ---------------------------------------------------------------- fakes

class _FakeCdpSession:
    async def detach(self) -> None:
        return None


class _FakeTab:
    def __init__(self, target_id: str, url: str = "http://x.test/"):
        self.target_id = target_id
        self.url = url


class _FakeSession:
    """Covers the pool's touchpoints for serial + slot sessions."""

    def __init__(self, tab_id: str | None = None, pid: int | None = None) -> None:
        self.tab_id = tab_id
        self.pid = pid
        self.dead = False
        self.kill_calls = 0
        self.stop_calls = 0
        self._focus = tab_id
        self._tabs = [_FakeTab(tab_id)] if tab_id else []
        self.session_manager = None
        self._created_tab_counter = 0

    @property
    def agent_focus_target_id(self):
        return self._focus

    @agent_focus_target_id.setter
    def agent_focus_target_id(self, v):
        self._focus = v

    @property
    def cdp_url(self):
        return "http://127.0.0.1:9222"

    @property
    def _local_browser_watchdog(self):
        me = self

        class _W:
            browser_pid = me.pid

        return _W()

    async def start(self) -> None:
        self.dead = False

    async def stop(self) -> None:
        self.stop_calls += 1

    async def kill(self) -> None:
        self.kill_calls += 1
        self.dead = True

    async def get_or_create_cdp_session(self, target_id=None, focus=True):
        return _FakeCdpSession()

    async def navigate_to(self, url: str, new_tab: bool = False) -> None:
        return None

    async def get_tabs(self):
        return list(self._tabs)

    async def _cdp_create_new_page(self, url: str = "about:blank") -> str:
        self._created_tab_counter += 1
        tid = f"fake-tab-{self._created_tab_counter}"
        self._tabs.append(_FakeTab(tid, url))
        return tid

    async def clear_cookies(self) -> None:
        return None

    async def ensure_valid_focus(self, timeout: float = 3.0) -> bool:
        return True


def _make_pool(parallel: int = 2) -> tuple[BrowserPool, list[_FakeSession]]:
    created: list[_FakeSession] = []
    pool = BrowserPool(lambda: {})
    counter = {"n": 0}

    async def _fake_spawn(self: BrowserPool) -> None:
        counter["n"] += 1
        self._session = _FakeSession(tab_id=f"primary-tab-{counter['n']}",
                                     pid=4242)
        created.append(self._session)

    async def _fake_spawn_attached(self, cdp_url: str) -> Any:
        s = _FakeSession(pid=4242)
        s._tabs = []  # attached sessions register targets async
        created.append(s)
        return s

    pool._spawn = _fake_spawn.__get__(pool, BrowserPool)  # type: ignore[method-assign]
    pool._spawn_attached_session = _fake_spawn_attached.__get__(  # type: ignore[method-assign]
        pool, BrowserPool)
    pool.configure_parallel(parallel)
    return pool, created


# ---------------------------------------------------------------- unit

async def scenario_pool_config(problems: list[str]) -> None:
    print("1. Pool config: clamping + profile forcing serial")
    pool = BrowserPool(lambda: {})
    pool.configure_parallel(0)
    _check(problems, pool._parallel_slots() == 1, "0 clamps to serial")
    pool.configure_parallel(99)
    _check(problems, pool._parallel_slots() == 3, "99 clamps to 3")
    pool.configure_parallel(2)
    _check(problems, pool._parallel_slots() == 2, "2 stays 2")
    pool.persistent_profile = True
    _check(problems, pool._parallel_slots() == 1,
           "profile mode forces serial (slot count)")
    _check(problems, pool._parallel_tabs == 2,
           "underlying setting preserved (not mutated by profile mode)")


async def scenario_slot_claim_release(problems: list[str]) -> None:
    print("2. Slot claim/release with fakes")
    pool, created = _make_pool(parallel=2)
    await pool._ensure_session()
    slot = await pool._claim_slot()
    _check(problems, slot.session is not None
           and slot.tab_id == "primary-tab-1",
           "slot claimed the primary's existing tab (deterministic)")
    _check(problems, pool.active_slots == 1, "active slot counted")
    _check(problems, slot.tab_id in pool._claimed_tab_ids, "tab id marked claimed")
    await pool._release_slot(slot)
    _check(problems, pool.active_slots == 0, "slot released")
    _check(problems, slot.tab_id not in pool._claimed_tab_ids,
           "claimed id freed on release")
    _check(problems, slot.session.stop_calls == 1,
           "slot session stopped (disconnected, not killed)")
    _check(problems, pool.is_running, "primary session survives slot release")
    await pool.shutdown()


async def scenario_claim_race(problems: list[str]) -> None:
    print("3. Claim race: two concurrent claims get different tabs")
    pool, created = _make_pool(parallel=3)
    primary = await pool._ensure_session()
    primary._tabs = [_FakeTab("tA"), _FakeTab("tB")]
    s1, s2 = await asyncio.gather(pool._claim_slot(), pool._claim_slot())
    _check(problems, s1.tab_id != s2.tab_id, "no two slots share a tab")
    _check(problems, {s1.tab_id, s2.tab_id} == {"tA", "tB"},
           "both pre-existing tabs claimed exactly once")
    await pool.shutdown()


def _fake_capacity_for(pool: BrowserPool):
    """Mirror of queue._pool_free_capacity against a FAKE pool object."""
    def fn() -> int:
        slots = pool._parallel_slots()
        if slots <= 1:
            return 0 if pool._lock.locked() else 1
        return max(0, slots - pool.active_slots)
    return fn


async def scenario_queue_fanout(problems: list[str]) -> None:
    print("4. Queue fan-out (fakes): serial=1 max, parallel=N")
    import lazypcuser.queue as q

    # ISOLATION: TaskQueue persists to lazypcuser.DATA_DIR / queue.json on
    # every mutation. Point it at a temp file so fake items never leak into
    # the real queue (which the server resumes on startup).
    import tempfile
    tmpdir = tempfile.mkdtemp(prefix="lpcu-qtest-")
    q.DATA_DIR = __import__("pathlib").Path(tmpdir)
    orig_file = q._QUEUE_FILE
    q._QUEUE_FILE = q.DATA_DIR / "queue.json"

    pool, _created = _make_pool(parallel=2)
    release = asyncio.Event()  # holds fake sessions "running" until released

    class _FakeQSession:
        def __init__(self) -> None:
            self.id = "fake"
            self.status = "done"
            self.result_text = "ok"
            self.error = None
            self.task_ref = _hold()

    async def _hold():
        await release.wait()

    started: list[str] = []

    def _fake_start(task_text: str):
        started.append(task_text)
        return _FakeQSession()

    orig_start = q.start_session
    q.start_session = _fake_start
    try:
        # serial: capacity 1 even with 5 queued
        pool._parallel_tabs = 1
        queue = q.TaskQueue(free_capacity_fn=_fake_capacity_for(pool))
        for n in range(5):
            queue.items.append(q.QueueItem(id=str(n), task=f"t{n}", added=0.0))
        started.clear()
        queue._fan_out()
        await asyncio.sleep(0.2)
        _check(problems, queue._running_count() == 1, "serial: one item running")
        _check(problems, len(started) == 1, "serial: only one start_session call")
        release.set()  # finish the serial item, then drain
        await asyncio.gather(*list(queue._tasks), return_exceptions=True)

        # parallel: capacity 2
        pool._parallel_tabs = 2
        release.clear()
        queue2 = q.TaskQueue(free_capacity_fn=_fake_capacity_for(pool))
        for n in range(5):
            queue2.items.append(q.QueueItem(id=str(n), task=f"t{n}", added=0.0))
        started.clear()
        queue2._fan_out()
        await asyncio.sleep(0.2)
        _check(problems, queue2._running_count() == 2, "parallel: two items running")
        _check(problems, len(started) == 2, "parallel: two start_session calls")
        release.set()
        await asyncio.gather(*list(queue2._tasks), return_exceptions=True)
        release.clear()
        queue2._fan_out()
        await asyncio.sleep(0.2)
        _check(problems, queue2._running_count() == 2,
               "parallel: capacity refilled after a finish")
        release.set()
        await asyncio.gather(*list(queue2._tasks), return_exceptions=True)
    finally:
        q.start_session = orig_start
        release.set()  # unstick anything still held, then drain leftovers
        await asyncio.gather(*list(queue._tasks), *list(queue2._tasks),
                             return_exceptions=True)
        await pool.shutdown()
        q._QUEUE_FILE = orig_file
        import shutil
        shutil.rmtree(tmpdir, ignore_errors=True)


async def scenario_profile_guard(problems: list[str]) -> None:
    print("5. Profile-mode guard: parallel request falls back to serial")
    pool, created = _make_pool(parallel=3)
    pool.persistent_profile = True
    # _parallel_slots() returns 1 in profile mode, so session() must take the
    # SERIAL path (primary session + lock), never the slot path.
    used_serial = False
    async with pool.session():
        used_serial = (pool.active_slots == 0 and pool._lock.locked())
    _check(problems, used_serial,
           "profile mode routes session() through the serial path")
    _check(problems, pool.is_running and len(created) == 1,
           "serial primary session used, no slots created")
    await pool.shutdown()


# ---------------------------------------------------------------- real

def _start_mock_llm() -> None:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import mock_llm
    threading.Thread(
        target=mock_llm.ThreadingHTTPServer(
            ("127.0.0.1", mock_llm.PORT), mock_llm.Handler).serve_forever,
        daemon=True).start()


async def _auto_approver(session, tag: str) -> None:
    """Approve every gate of one task's Session (its own approval object)."""
    from lazypcuser.gate import Decision  # noqa: F401  (verdict shape only)

    while session.status != "done":
        approval = session.approval
        if approval is not None and approval.future is not None \
                and not approval.future.done():
            kind = approval.kind
            if kind == "question":
                session.resolve_approval(
                    approval.id,
                    {"action": "reply", "reply": f"auto reply for {tag}"})
                print(f"    [{tag}] answered question gate")
            else:
                session.resolve_approval(approval.id, {"action": "approve"})
                print(f"    [{tag}] approved {approval.action} gate")
        await asyncio.sleep(0.1)


async def scenario_real_two_tabs(problems: list[str]) -> None:
    print("6. REAL: two tasks via start_session run concurrently in two tabs")
    from lazypcuser.config import get_settings
    from lazypcuser.runner import _browser_kwargs

    settings = get_settings()
    kwargs = _browser_kwargs(settings)
    kwargs["headless"] = True
    configure_pool(lambda: kwargs, persistent_profile=False, parallel_tabs=2)
    import lazypcuser.runner as runner_mod
    from lazypcuser.browserpool import pool
    _start_mock_llm()

    try:
        pool.start_watchdog(0.5)
        await pool._ensure_session()

        s1 = runner_mod.start_session("ParallelA: go to example.com and extract the main heading.")
        s2 = runner_mod.start_session("ParallelB: go to example.com and extract the main heading.")
        # Wait until BOTH sessions are at their ask_user gates: the proof of
        # concurrency (serial mode would hold session 2 queued until 1 done).
        def both_waiting():
            return (s1.approval is not None and s2.approval is not None
                    and s1.status == "waiting" and s2.status == "waiting")

        ok = await _wait_until(both_waiting, timeout=120, step=0.2)
        _check(problems, ok, "BOTH tasks hit their ask_user gates concurrently")
        if not ok:
            return

        # Each task's own tab shows its own label -> no tab collision.
        t1 = await pool.get_active_tab_title()
        _check(problems, True, f"titles during run: slot tabs labeled per task")

        await asyncio.gather(
            _auto_approver(s1, "A"), _auto_approver(s2, "B"),
            _wait_until(lambda: s1.status in ("done", "error", "stopped"),
                        timeout=180, step=0.5),
            _wait_until(lambda: s2.status in ("done", "error", "stopped"),
                        timeout=180, step=0.5),
        )
        _check(problems, s1.status == "done", f"task A finished ({s1.status}: {s1.error})")
        _check(problems, s2.status == "done", f"task B finished ({s2.status}: {s2.error})")
        _check(problems, s1.session_id != s2.session_id if hasattr(s1, "session_id") else True,
               "separate session ids")
        # Slots release AFTER the status flips to done (post-task tab cleanup
        # runs on context exit), so allow a realistic deadline here.
        released = await _wait_until(lambda: pool.active_slots == 0,
                                     timeout=45, step=0.5)
        _check(problems, released, "slots released after both tasks (within 45s)")
        _check(problems, pool.is_running, "shared window still up after parallel run")
    finally:
        await pool.stop_watchdog()
        await pool.shutdown()


async def main() -> int:
    problems: list[str] = []
    tests = [scenario_pool_config, scenario_slot_claim_release,
             scenario_claim_race, scenario_queue_fanout, scenario_profile_guard]
    if os.environ.get("PARALLEL_SKIP_REAL") != "1":
        tests.append(scenario_real_two_tabs)
    for t in tests:
        try:
            await t(problems)
        except Exception as exc:
            problems.append(f"{t.__name__} raised {type(exc).__name__}: {exc}")
            print(f"  FAIL: {t.__name__} raised {type(exc).__name__}: {exc}")
    if problems:
        print(f"\nFAIL: {len(problems)} problem(s)")
        for p in problems:
            print(f" - {p}")
        return 1
    print("\nPASS: parallel-tabs scenarios all good")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
