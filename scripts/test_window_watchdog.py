"""Tests for the shared browser window's external-close watchdog.

Run:  .venv/Scripts/python scripts/test_window_watchdog.py
Set WATCHDOG_SKIP_REAL=1 to skip the real-browser scenario.

Scenarios:
  1. Healthy idle window -> watchdog leaves it alone.
  2. Window killed externally while idle -> watchdog relaunches it quietly.
  3. Window killed while a task holds the browser -> watchdog does NOT race
     the task; relaunch happens only after the task lock frees.
  4. Relaunch failure is contained: pool stays clean, watchdog keeps retrying,
     and a later successful attempt heals the pool.
  5. shutdown() stops the watchdog with no post-shutdown zombie relaunch.
  6. Real browser: killed by PID, watchdog brings it back, replacement
     answers CDP.
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import sys
import time
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from lazypcuser.browserpool import BrowserPool  # noqa: E402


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


class _FakeSession:
    """Minimal BrowserSession stand-in covering the pool's touchpoints."""

    def __init__(self, pid: int | None = None) -> None:
        self.pid = pid
        self.dead = False
        self.kill_calls = 0

    @property
    def _local_browser_watchdog(self) -> Any:
        me = self

        class _W:
            browser_pid = me.pid

        return _W()

    async def start(self) -> None:
        self.dead = False

    async def kill(self) -> None:
        self.kill_calls += 1
        self.dead = True

    async def get_or_create_cdp_session(self, focus: bool = True) -> Any:
        return _FakeCdpSession()

    async def navigate_to(self, url: str, new_tab: bool = False) -> None:
        return None

    @property
    def agent_focus_target_id(self) -> str | None:
        return None

    async def get_tabs(self) -> list[Any]:
        return []

    async def clear_cookies(self) -> None:
        return None


def _make_pool(pid: int | None) -> tuple[BrowserPool, list[_FakeSession]]:
    """Pool whose _spawn builds fake sessions (no real browser, no import)."""
    created: list[_FakeSession] = []
    pool = BrowserPool(lambda: {})

    async def _patched_spawn(self: BrowserPool) -> None:
        s = _FakeSession(pid=pid)
        created.append(s)
        self._session = s
        self._last_cleanup = 0.0

    pool._spawn = _patched_spawn.__get__(pool, BrowserPool)  # type: ignore[method-assign]
    return pool, created


def _patch_alive(pool: BrowserPool) -> None:
    """Liveness = not session.dead (no CDP round trip in unit mode)."""

    async def _alive(self: BrowserPool, session: Any) -> bool:
        return not getattr(session, "dead", False)

    pool._browser_alive = _alive.__get__(pool, BrowserPool)  # type: ignore[method-assign]


# ---------------------------------------------------------------- tests

async def scenario_health_ok(problems: list[str]) -> None:
    print("1. Healthy idle window: watchdog leaves it alone")
    pool, created = _make_pool(pid=None)
    _patch_alive(pool)
    pool._watchdog_interval = 0.05
    await pool._ensure_session()
    pool.start_watchdog()
    await asyncio.sleep(0.3)
    _check(problems, len(created) == 1 and pool.is_running,
           "healthy session untouched (no extra spawns)")
    await pool.stop_watchdog()
    _check(problems, pool._watchdog_task is None or pool._watchdog_task.done(),
           "stop_watchdog ends the loop task")


async def scenario_external_close_idle(problems: list[str]) -> None:
    print("2. Window killed externally while idle -> quiet relaunch")
    pool, created = _make_pool(pid=None)
    _patch_alive(pool)
    pool._watchdog_interval = 0.05
    await pool._ensure_session()
    first = created[0]
    pool.start_watchdog()
    try:
        await asyncio.sleep(0.1)
        first.dead = True  # the external close
        ok = await _wait_until(lambda: len(created) >= 2, timeout=5)
        _check(problems, ok, "replacement session was spawned")
        _check(problems, pool._session is created[-1] and not created[-1].dead,
               "pool handle points at the new live session")
        _check(problems, first.kill_calls >= 1, "dead session's kill() was called")
    finally:
        await pool.stop_watchdog()


async def scenario_close_during_task(problems: list[str]) -> None:
    print("3. Window killed while a task holds the browser: no watchdog race")
    pool, created = _make_pool(pid=None)
    _patch_alive(pool)
    pool._watchdog_interval = 0.05
    await pool._ensure_session()
    pool.start_watchdog()
    try:
        await asyncio.sleep(0.1)
        async with pool._lock:  # simulate a task holding the browser
            created[0].dead = True
            await asyncio.sleep(0.3)  # several watchdog ticks
            _check(problems, len(created) == 1,
                   "no relaunch while a task holds the browser")
        ok = await _wait_until(lambda: len(created) >= 2, timeout=5)
        _check(problems, ok, "relaunch happens after the task lock frees")
    finally:
        await pool.stop_watchdog()


async def scenario_relaunch_failure(problems: list[str]) -> None:
    print("4. Relaunch failure is contained and retried")
    pool, created = _make_pool(pid=None)
    _patch_alive(pool)
    pool._watchdog_interval = 0.05
    await pool._ensure_session()
    pool.start_watchdog()
    try:
        await asyncio.sleep(0.1)
        created[0].dead = True

        calls = {"n": 0}

        async def _failing_spawn(self: BrowserPool) -> None:
            calls["n"] += 1
            raise RuntimeError("chromium is having a bad day")

        pool._spawn = _failing_spawn.__get__(pool, BrowserPool)  # type: ignore[method-assign]
        ok = await _wait_until(lambda: calls["n"] >= 2, timeout=5)
        _check(problems, ok, "failed relaunch retried on later ticks")
        _check(problems, pool._session is None,
               "pool handle stays None while the relaunch keeps failing")

        async def _healing_spawn(self: BrowserPool) -> None:
            s = _FakeSession(pid=None)
            created.append(s)
            self._session = s
            self._last_cleanup = 0.0

        pool._spawn = _healing_spawn.__get__(pool, BrowserPool)  # type: ignore[method-assign]
        ok = await _wait_until(lambda: pool.is_running, timeout=5)
        _check(problems, ok, "watchdog heals the pool once the relaunch works")
    finally:
        await pool.stop_watchdog()


async def scenario_shutdown_stops_watchdog(problems: list[str]) -> None:
    print("5. shutdown() stops the watchdog (no zombie relaunch)")
    pool, created = _make_pool(pid=None)
    _patch_alive(pool)
    pool._watchdog_interval = 0.05
    await pool._ensure_session()
    pool.start_watchdog()
    await asyncio.sleep(0.1)
    created[0].dead = True  # dying window right at shutdown time
    await pool.shutdown()
    _check(problems, pool._session is None, "shutdown cleared the session handle")
    _check(problems, pool._watchdog_enabled is False, "watchdog disabled")
    _check(problems, pool._watchdog_task is None or pool._watchdog_task.done(),
           "watchdog task cancelled/done")
    await asyncio.sleep(0.25)
    _check(problems, pool._session is None and len(created) == 1,
           "no post-shutdown zombie relaunch")


async def scenario_real_browser(problems: list[str]) -> None:
    print("6. Real browser: killed externally, watchdog relaunches it")
    from lazypcuser.config import get_settings
    from lazypcuser.runner import _browser_kwargs

    kwargs = _browser_kwargs(get_settings())
    kwargs["headless"] = True
    pool = BrowserPool(lambda: kwargs)
    pool._watchdog_interval = 0.5
    await pool._ensure_session()
    real = pool._session
    try:
        pool.start_watchdog()
        await asyncio.sleep(0.2)
        pid = real._local_browser_watchdog.browser_pid
        _check(problems, pid is not None, f"real session exposes browser_pid ({pid})")

        import psutil
        proc = psutil.Process(int(pid))
        proc.kill()
        proc.wait(timeout=10)

        ok = await _wait_until(
            lambda: pool._session is not None and pool._session is not real,
            timeout=45, step=0.5)
        _check(problems, ok, "watchdog spawned a replacement session")
        new = pool._session
        new_pid = new._local_browser_watchdog.browser_pid
        _check(problems, new_pid is not None and new_pid != pid,
               "replacement runs a NEW Chromium process")

        await pool.set_task_label("watchdog relaunch check")
        title = await pool.get_active_tab_title()
        _check(problems, "[watchdog relaunch check]" in title,
               f"replacement window answers CDP (title={title!r})")
    finally:
        await pool.stop_watchdog()
        await pool.shutdown()


async def main() -> int:
    problems: list[str] = []
    tests = [scenario_health_ok, scenario_external_close_idle,
             scenario_close_during_task, scenario_relaunch_failure,
             scenario_shutdown_stops_watchdog]
    if os.environ.get("WATCHDOG_SKIP_REAL") != "1":
        tests.append(scenario_real_browser)
    for t in tests:
        try:
            await t(problems)
        except Exception as exc:  # a crashed scenario is a failed scenario
            problems.append(f"{t.__name__} raised {type(exc).__name__}: {exc}")
            print(f"  FAIL: {t.__name__} raised {type(exc).__name__}: {exc}")
    if problems:
        print(f"\nFAIL: {len(problems)} problem(s)")
        for p in problems:
            print(f" - {p}")
        return 1
    print("\nPASS: watchdog scenarios all good")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
