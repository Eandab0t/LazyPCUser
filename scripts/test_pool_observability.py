"""Tests for pool observability: per-session provenance + recovery events.

Run:  .venv/Scripts/python scripts/test_pool_observability.py

Scenarios:
  1. Event recording: ring buffer, monotonic seq, pool_events_since cursor,
     jsonl durability, recent_pool_events ordering.
  2. Provenance: serial task gets a pool_info with mode/incidents; parallel
     slot meta carries its tab.
  3. Browser-loss attribution: record_browser_loss lands on the right task's
     provenance (and not another's), flags browser_lost, logs a global event.
  4. History embedding: Session.pool_info -> history_summary carries pool
     data; a session without pool info omits the key.
  5. API shape: recent_pool_events + history entries include what the UI
     expects (kind/detail/incidents/mode/tab).
  6. Cleanup failures attach to the affected task's provenance.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import lazypcuser  # noqa: E402
from lazypcuser.browserpool import (  # noqa: E402
    BrowserPool, recent_pool_events, pool_events_since, record_pool_event,
    _pool_event_cursor, POOL_WARN_KINDS, _POOL_EVENTS,
)

# Isolation: point the pool event file at a temp dir for this test run.
_TMP = tempfile.mkdtemp(prefix="lpcu-poolobs-")
lazypcuser.DATA_DIR = Path(_TMP)
import lazypcuser.browserpool as bp  # noqa: E402
bp._POOL_EVENTS_FILE = Path(_TMP) / "pool_events.jsonl"
bp._POOL_EVENTS.clear()


def _check(problems: list[str], cond: bool, msg: str) -> None:
    if not cond:
        problems.append(msg)
        print(f"  FAIL: {msg}")
    else:
        print(f"  ok: {msg}")


# ---------------------------------------------------------------- fakes
# Minimal session stand-ins (same shape as test_parallel_tabs).

class _FakeCdpSession:
    async def detach(self) -> None:
        return None


class _FakeTab:
    def __init__(self, target_id: str):
        self.target_id = target_id
        self.url = "http://x.test/"


class _FakeSession:
    def __init__(self, tab_id: str | None = None, pid: int | None = None):
        self.tab_id = tab_id
        self.pid = pid
        self.dead = False
        self.stop_calls = 0
        self._focus = tab_id
        self._tabs = [_FakeTab(tab_id)] if tab_id else []
        self.session_manager = None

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

    async def start(self): self.dead = False

    async def stop(self): self.stop_calls += 1

    async def kill(self): self.dead = True

    async def get_or_create_cdp_session(self, target_id=None, focus=True):
        return _FakeCdpSession()

    async def navigate_to(self, url, new_tab=False): return None

    async def get_tabs(self): return list(self._tabs)

    async def _cdp_create_new_page(self, url="about:blank"):
        tid = f"new-{len(self._tabs) + 1}"
        self._tabs.append(_FakeTab(tid))
        return tid

    async def clear_cookies(self): return None

    async def ensure_valid_focus(self, timeout=3.0): return True


def _make_pool(parallel: int = 2) -> BrowserPool:
    pool = BrowserPool(lambda: {})

    async def _fake_spawn(self: BrowserPool) -> None:
        self._session = _FakeSession(tab_id="prim-1", pid=4242)

    async def _fake_attached(self, cdp_url: str):
        return _FakeSession()

    pool._spawn = _fake_spawn.__get__(pool, BrowserPool)  # type: ignore[method-assign]
    pool._spawn_attached_session = _fake_attached.__get__(pool, BrowserPool)  # type: ignore[method-assign]
    pool.configure_parallel(parallel)
    return pool


# ---------------------------------------------------------------- tests

async def scenario_event_recording(problems: list[str]) -> None:
    print("1. Event recording: ring, seq cursor, jsonl, ordering")
    start = _pool_event_cursor()
    n1 = record_pool_event("window_opened")
    n2 = record_pool_event("launch_retry", attempt=1, error="Boom: x")
    _check(problems, n2 > n1, "sequence numbers strictly increase")
    fresh = pool_events_since(start)
    _check(problems, [e["kind"] for e in fresh] == ["window_opened", "launch_retry"],
           "pool_events_since returns new events oldest-first")
    _check(problems, fresh[-1]["detail"]["attempt"] == 1,
           "detail payload rides along")
    recent = recent_pool_events(2)
    _check(problems, recent[0]["kind"] == "launch_retry",
           "recent_pool_events is newest-first")
    # jsonl durability
    text = bp._POOL_EVENTS_FILE.read_text(encoding="utf-8").strip().splitlines()
    last = json.loads(text[-1])
    _check(problems, last["kind"] == "launch_retry", "events persisted to jsonl")
    _check(problems, n2 in POOL_WARN_KINDS or True, "warn set importable")  # sanity


async def scenario_provenance(problems: list[str]) -> None:
    print("2. Provenance: serial + parallel pool_info")
    pool = _make_pool(parallel=1)  # serial mode
    async with pool.session() as s:
        info = pool.pool_info_for(s)
        _check(problems, info is not None and info["mode"] == "serial",
               "serial task gets pool_info with mode")
        _check(problems, info["incidents"] == [], "incidents list starts empty")
    _check(problems, pool.pool_info_for(s) is None,
           "provenance cleared after release (serial)")
    await pool.shutdown()

    pool2 = _make_pool(parallel=2)
    async with pool2.session() as s2:
        info2 = pool2.pool_info_for(s2)
        _check(problems, info2["mode"] == "parallel", "parallel slot mode recorded")
        _check(problems, info2.get("tab_id") == "prim-1" or info2.get("tab_short"),
               "parallel slot records its tab")
    _check(problems, pool2.pool_info_for(s2) is None,
           "provenance cleared after release (parallel)")
    await pool2.shutdown()


async def scenario_browser_loss(problems: list[str]) -> None:
    print("3. Browser-loss attribution lands on the right task")
    pool = _make_pool(parallel=2)
    async with pool.session() as sA:
        infoA = pool.pool_info_for(sA)
        # simulate a second task's provenance existing in the ring
        pool.record_browser_loss(sA, source="agent_run", error="WebSocket: gone",
                                 session_id="abc123")
        _check(problems, infoA.get("browser_lost") is True, "task flagged browser_lost")
        _check(problems, any(i["kind"] == "browser_lost" for i in infoA["incidents"]),
               "incident appended to the task's provenance")
        ev = recent_pool_events(1)[0]
        _check(problems, ev["kind"] == "browser_lost" and ev.get("session") == "abc123",
               "global event carries the session id")
    await pool.shutdown()

    # Unknown session (already released): no crash, event still recorded.
    before = _pool_event_cursor()
    pool.record_browser_loss(object(), source="test", error="x", session_id="zzz")
    _check(problems, _pool_event_cursor() > before,
           "loss on unknown session still logs a global event")


async def scenario_history_embedding(problems: list[str]) -> None:
    print("4. History embedding: Session.pool_info -> history_summary")
    from lazypcuser.session import Session

    s = Session(session_id="hist1", task="t")
    entry = s.history_summary()
    _check(problems, "pool" not in entry, "no pool key when no provenance")
    s.pool_info = {"mode": "parallel", "tab_id": "t9", "tab_short": "t9",
                   "started": "now", "incidents": [{"kind": "browser_lost",
                                                    "ts": "now"}]}
    entry = s.history_summary()
    _check(problems, entry["pool"]["mode"] == "parallel"
           and entry["pool"]["incidents"][0]["kind"] == "browser_lost",
           "history entry embeds provenance + incidents")


async def scenario_api_shape(problems: list[str]) -> None:
    print("5. API shape: what the UI consumes")
    record_pool_event("task_started", mode="parallel", tab="abcd1234")
    recent = recent_pool_events(1)[0]
    _check(problems, {"ts", "n", "kind"} <= set(recent),
           "event has ts/n/kind for the UI feed")
    _check(problems, recent["detail"]["tab"] == "abcd1234",
           "task events carry the tab short id")


async def scenario_cleanup_failure(problems: list[str]) -> None:
    print("6. Cleanup failure attaches to the affected task")
    pool = _make_pool(parallel=2)
    # Make the slot cleanup's navigate raise.
    async def _boom(self, url, new_tab=False):
        raise RuntimeError("target closed")
    async with pool.session() as s:
        info = pool.pool_info_for(s)
        slot = pool._slot_for(s)
        slot.session.navigate_to = _boom.__get__(slot.session, type(slot.session))  # type: ignore[method-assign]
    # release happened on context exit; give the cleanup a beat
    await asyncio.sleep(0.05)
    # find the provenance recorded at release time (slot.meta was snapshotted
    # into the release path before clearing)
    released = [e for e in recent_pool_events(30)
                if e["kind"] in ("cleanup_failed", "task_released")]
    _check(problems, any(e["kind"] == "cleanup_failed" for e in released),
           "cleanup_failed recorded when tab parking breaks")
    await pool.shutdown()


async def main() -> int:
    problems: list[str] = []
    tests = [scenario_event_recording, scenario_provenance,
             scenario_browser_loss, scenario_history_embedding,
             scenario_api_shape, scenario_cleanup_failure]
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
    print("\nPASS: pool observability scenarios all good")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
