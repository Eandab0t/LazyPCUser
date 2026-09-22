"""Tests for the browser-loss auto-retry (one clean retry per task).

Run:  .venv/Scripts/python scripts/test_browser_lost_retry.py
Set RETRY_SKIP_REAL=1 to skip the real-browser scenario.

Scenarios:
  1. Happy path & plain error: attempt loop re-enters after _BrowserLostRetry,
     returns immediately on success, and NEVER retries plain errors.
  2. Retry gives up after the bounded attempts (final failure is archived).
  3. History upsert: the retried task's summary REPLACES the failed attempt's
     entry (one history entry per task id).
  4. Provenance merge: attempt 2's fresh pool record is folded into attempt
     1's browser_lost record; the pool's bookkeeping points at the merged one.
  5. Snapshot: attempt>1 surfaces in the session snapshot/history summary.
  6. Cancel between attempts ends the task cleanly (stopped, not stuck).
  7. REAL: task started through the real runner path, Chromium killed by PID
     mid-run -> browser_lost incident + retry on a NEW browser process,
     final status done/error, ONE history entry, ↻-worthy provenance.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import sys
import tempfile
import threading
import time
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Mock LLM + headless: must be set BEFORE lazypcuser modules read settings.
os.environ["OLLAMA_BASE_URL"] = "http://127.0.0.1:8990/v1"
os.environ["OLLAMA_MODEL"] = "mock"
os.environ["OLLAMA_API_KEY"] = "ollama"
os.environ["HEADLESS"] = "true"

# Isolate the cross-restart history file so tests never pollute real state.
_HIST_TMP = tempfile.mkdtemp(prefix="retry-hist-")

import lazypcuser  # noqa: E402
lazypcuser.DATA_DIR = __import__("pathlib").Path(_HIST_TMP)
lazypcuser.HISTORY_FILE = lazypcuser.DATA_DIR / "session_history.json"
lazypcuser.LOG_DIR = lazypcuser.DATA_DIR / "runs"
lazypcuser.LOG_DIR.mkdir(parents=True, exist_ok=True)

import browser_use  # noqa: E402  (patched below: Agent is imported lazily)

from lazypcuser.browserpool import BrowserPool, pool as global_pool  # noqa: E402
from lazypcuser import runner as runner_mod  # noqa: E402
from lazypcuser.runner import _BrowserLostRetry, _MAX_ATTEMPTS  # noqa: E402
from lazypcuser.session import Session  # noqa: E402
from lazypcuser import append_history, read_history  # noqa: E402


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


# ------------------------------------------------------------------ fakes

class _FakeInfo:
    """Minimal agent history stand-in for _final_text()."""

    @staticmethod
    def is_done() -> bool:
        return False

    @staticmethod
    def errors() -> list[str]:
        return []


class _FakeAgent:
    """Runs a scripted behavior per Agent(...) construction / run() call."""

    def __init__(self, script: list, log: list):
        self._script = script
        self._log = log

    async def run(self, on_step_end=None):
        self._log.append("run")
        step = self._script.pop(0)
        if isinstance(step, Exception):
            raise step
        return step  # e.g. _FakeInfo


def _mk_session() -> Session:
    return Session(session_id="t" + os.urandom(5).hex(), task="retry probe")


def _patch_runner_env():
    """Patch the pieces of _run_agent_once that need a real browser/LLM.

    Returns (restore, controls) where controls holds the fake agent script
    and a record of pool activity.
    """
    controls: dict[str, Any] = {"script": [], "log": [],
                                "browser_sessions": [], "claimed": 0}

    class _FakeBrowsers:
        """Context manager standing in for pool.session()."""

        async def __aenter__(self):
            controls["claimed"] += 1
            # Inject pool-style provenance for THIS attempt (what the real
            # pool.session() sets up) so loss-recording and the merge run for
            # real against a dict the "pool" owns.
            info = {"mode": "serial", "tab_id": None,
                    "started": time.strftime("%Y-%m-%dT%H:%M:%S"),
                    "incidents": []}
            controls.setdefault("infos", []).append(info)
            controls["current_info"] = info
            sess = object()
            controls["browser_sessions"].append(sess)
            return sess

        async def __aexit__(self, *exc):
            return False

    orig_agent = browser_use.Agent
    orig_get_settings = runner_mod.get_settings
    orig_build_llm = runner_mod.build_llm
    orig_build_tools = runner_mod.build_tools
    orig_pool_session = global_pool.session
    orig_pool_info_for = global_pool.pool_info_for
    orig_browser_alive = global_pool._browser_alive

    class _Agent:
        def __init__(self, **kwargs):
            controls["log"].append("agent constructed")
            self._impl = _FakeAgent(controls["script"], controls["log"])

        async def run(self, on_step_end=None):
            return await self._impl.run(on_step_end)

        async def close(self):
            controls["log"].append("agent closed")

    def _agent_shim(**kwargs):
        return _Agent()

    runner_mod.Agent = _agent_shim
    runner_mod.build_llm = lambda: object()
    runner_mod.build_tools = lambda session: object()
    # _run_agent_once does `from browser_use import Agent` at call time, so
    # the patch must land on the browser_use module (every attempt sees it).
    browser_use.Agent = _Agent
    global_pool.session = _FakeBrowsers
    global_pool.pool_info_for = lambda sess: controls.get("current_info")  # type: ignore[method-assign]
    # The absorbed-loss fallback asks the pool if the browser is still up;
    # bare fake sessions can't answer a real probe - the unit scenarios say
    # "alive" (the real scenario exercises the true probe).
    global_pool._browser_alive = _browser_alive_true  # type: ignore[method-assign]

    def _restore():
        browser_use.Agent = orig_agent
        runner_mod.get_settings = orig_get_settings
        runner_mod.build_llm = orig_build_llm
        runner_mod.build_tools = orig_build_tools
        global_pool.session = orig_pool_session
        global_pool.pool_info_for = orig_pool_info_for  # type: ignore[method-assign]
        global_pool._browser_alive = orig_browser_alive  # type: ignore[method-assign]

    return _restore, controls


class _BoomErr(Exception):
    """Error text that trips _pool_dead_session() (simulates a CDP drop)."""
    def __str__(self):
        return "browser has been closed"


def _plain_err() -> Exception:
    return RuntimeError("LLM said no")


async def _browser_alive_true(session: Any) -> bool:
    return True


# ------------------------------------------------------------------ unit

async def scenario_loop_basics(problems: list[str]) -> None:
    print("1. Attempt loop: success, plain error (no retry), retry path")
    restore, controls = _patch_runner_env()
    try:
        # Success first try.
        controls.update(log=[], claimed=0, browser_sessions=[], infos=[])
        controls["script"] = [_FakeInfo()]
        s = _mk_session()
        await runner_mod._agent_main(s, "probe")
        _check(problems, s.status == "done", f"success first try (status={s.status})")
        _check(problems, controls["log"].count("agent constructed") == 1,
               "one agent run, no retry")

        # Plain error: NOT retried (exactly one attempt), archived as error.
        controls.update(log=[], claimed=0, browser_sessions=[], infos=[])
        controls["script"] = [_plain_err()]
        s = _mk_session()
        await runner_mod._agent_main(s, "probe")
        _check(problems, s.status == "error", "plain error -> status error")
        _check(problems, controls["log"].count("agent constructed") == 1,
               "plain error: exactly ONE attempt (no retry)")
        entries = [e for e in read_history() if e["id"] == s.id]
        _check(problems, len(entries) == 1 and entries[0]["status"] == "error",
               "plain error archived once")

        # Browser loss on attempt 1 -> retry -> success on attempt 2.
        controls.update(log=[], claimed=0, browser_sessions=[], infos=[])
        controls["script"] = [_BoomErr(), _FakeInfo()]
        s = _mk_session()
        await runner_mod._agent_main(s, "probe")
        _check(problems, s.status == "done",
               f"browser loss retried then done (status={s.status}, err={s.error})")
        _check(problems, controls["claimed"] == 2, "browser re-claimed for the retry")
        _check(problems, s.attempt == 2, "session.attempt == 2 after retry")
        infos = controls["infos"]
        first = infos[-2]  # the retry task's attempt-1 record
        _check(problems, first.get("browser_lost") is True
               and first.get("retried") is True,
               "attempt-1 provenance kept (browser_lost + retried)")
        _check(problems, len(first.get("incidents", [])) >= 1
               and first["incidents"][0]["kind"] == "browser_lost",
               "browser_lost incident recorded on the task's provenance")
        entries = [e for e in read_history() if e["id"] == s.id]
        _check(problems, len(entries) == 1 and entries[0].get("attempt") == 2,
               "one history entry, attempt=2")
    finally:
        restore()


async def scenario_gives_up(problems: list[str]) -> None:
    print("2. Bounded: loses the browser on every attempt -> final error")
    restore, controls = _patch_runner_env()
    try:
        controls["script"] = [_BoomErr() for _ in range(_MAX_ATTEMPTS + 1)]
        s = _mk_session()
        await runner_mod._agent_main(s, "probe")
        _check(problems, s.status == "error", f"final status error ({s.error})")
        _check(problems, "browser has been closed" in (s.error or ""),
               "error text names the browser loss")
        _check(problems, controls["claimed"] == _MAX_ATTEMPTS,
               f"exactly {_MAX_ATTEMPTS} browser claims (no infinite loop)")
        _check(problems, s.attempt == _MAX_ATTEMPTS,
               "session.attempt records the last attempt")
        entries = [e for e in read_history() if e["id"] == s.id]
        _check(problems, len(entries) == 1, "exactly ONE history entry after retry")
        _check(problems, entries[0].get("attempt") == _MAX_ATTEMPTS,
               "history entry carries attempt")
        info = entries[0].get("pool") or {}
        _check(problems, info.get("browser_lost") is True,
               "provenance still flags browser_lost")
    finally:
        restore()


async def scenario_history_upsert(problems: list[str]) -> None:
    print("3. History upsert by id")
    append_history({"id": "same", "task": "old", "status": "error"})
    append_history({"id": "other", "task": "keep", "status": "done"})
    append_history({"id": "same", "task": "new", "status": "done",
                    "attempt": 2})
    entries = read_history()
    same = [e for e in entries if e["id"] == "same"]
    other = [e for e in entries if e["id"] == "other"]
    _check(problems, len(same) == 1 and same[0]["status"] == "done",
           "re-archived id replaced its old entry")
    _check(problems, len(other) == 1, "unrelated entry untouched")
    _check(problems, entries[0]["id"] == "same", "upserted entry is newest")


async def scenario_provenance_merge(problems: list[str]) -> None:
    print("4. Provenance merge on retry (serial mode via the real pool)")
    from lazypcuser.browserpool import BrowserPool

    class _FakeTab:
        def __init__(self, tid):
            self.target_id = tid
            self.url = "http://x.test/"

    class _FakeSess:
        def __init__(self):
            self.session_manager = None
            self.agent_focus_target_id = "tab-a"
            self.cdp_url = "http://127.0.0.1:9333"

        async def get_tabs(self):
            return [_FakeTab("tab-a")]

        async def _cdp_create_new_page(self, url):
            return "tab-b"

        async def get_or_create_cdp_session(self, target_id=None, focus=True):
            class _C:
                async def detach(self):
                    return None
            return _C()

        async def navigate_to(self, url, new_tab=False):
            return None

        async def clear_cookies(self):
            return None

        async def kill(self):
            return None

    pool = BrowserPool(lambda: {})
    pool.persistent_profile = True   # skip between-task tab cleanup (fakes lack it)
    pool._last_cleanup = time.monotonic()  # + guard window
    saved = dict(pool.__dict__)  # snapshot for restore

    async def _fake_spawn(self):
        self._session = _FakeSess()
    pool._spawn = _fake_spawn.__get__(pool, BrowserPool)  # type: ignore[method-assign]

    # Attempt 1: claim (loses browser), record the loss on its provenance.
    async with pool.session() as sess1:
        info1 = pool.pool_info_for(sess1)
        pool.record_browser_loss(sess1, source="test",
                                 error="browser has been closed", session_id="s1")
        _check(problems, info1.get("browser_lost") is True,
               "attempt-1 provenance carries browser_lost")
        # The runner discards the dead session before retrying.
        await pool.discard_session()

    # Attempt 2: re-claim opens a FRESH record on a fresh session...
    async with pool.session() as sess2:
        info2 = pool.pool_info_for(sess2)
        _check(problems, info2 is not info1 and not info2.get("browser_lost"),
               "re-claim starts a fresh provenance record")
        # ...and the runner merges: fold info2 into info1, point the pool at
        # the merged record.
        merged = dict(info1)
        merged["incidents"] = list(info1.get("incidents", []))
        for inc in info2.get("incidents", []):
            if inc not in merged["incidents"]:
                merged["incidents"].append(inc)
        merged["attempt"] = 2
        merged["retried"] = True
        pool.swap_pool_info(sess2, merged)
        _check(problems, pool.pool_info_for(sess2) is merged,
               "pool bookkeeping now points at the merged record")

    pool.__dict__.update(saved)  # restore (no real browser was started)

async def scenario_snapshot_attempt(problems: list[str]) -> None:
    print("5. Snapshot/history attempt field")
    s = _mk_session()
    s.attempt = 1
    _check(problems, s.snapshot().get("attempt") == 1,
           "snapshot shows attempt=1 for first-try sessions")
    s.attempt = 2
    snap = s.snapshot()
    hist = s.history_summary()
    _check(problems, snap.get("attempt") == 2 and hist.get("attempt") == 2,
           "attempt surfaces in snapshot + history when >1")


async def scenario_cancel_between_attempts(problems: list[str]) -> None:
    print("6. Cancel during the between-attempt sleep -> stopped, not stuck")
    restore, controls = _patch_runner_env()
    orig_sleep = runner_mod.asyncio.sleep

    async def _sleep(d, *a, **k):
        if d == 1.5:  # the retry settle sleep
            raise asyncio.CancelledError()
        return await orig_sleep(d, *a, **k)

    runner_mod.asyncio.sleep = _sleep
    try:
        controls["script"] = [_BoomErr(), _FakeInfo()]
        s = _mk_session()
        task = asyncio.get_running_loop().create_task(
            runner_mod._agent_main(s, "probe"))
        with __import__("contextlib").suppress(asyncio.CancelledError):
            await task
        _check(problems, s.status == "stopped",
               f"cancel between attempts -> stopped (got {s.status})")
        entries = [e for e in read_history() if e["id"] == s.id]
        _check(problems, len(entries) == 1 and entries[0]["status"] == "stopped",
               "stopped session archived")
    finally:
        runner_mod.asyncio.sleep = orig_sleep
        restore()


# ------------------------------------------------------------------ real

def _start_mock_llm() -> None:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import mock_llm
    threading.Thread(
        target=mock_llm.ThreadingHTTPServer(
            ("127.0.0.1", mock_llm.PORT), mock_llm.Handler).serve_forever,
        daemon=True).start()


async def _auto_approver(session) -> None:
    from lazypcuser.gate import Decision  # noqa: F401

    # Live as long as the TASK (not the status): the attempt loop flips the
    # status through error/queued between attempts, but the gate of the
    # retry attempt still needs an answer.
    while session.task_ref is not None and not session.task_ref.done():
        approval = session.approval
        if approval is not None and approval.future is not None \
                and not approval.future.done():
            if approval.kind == "question":
                session.resolve_approval(
                    approval.id, {"action": "reply", "reply": "auto reply"})
            else:
                session.resolve_approval(approval.id, {"action": "approve"})
        await asyncio.sleep(0.1)


async def scenario_real_browser_loss_retry(problems: list[str]) -> None:
    print("7. REAL: Chromium killed mid-run -> retry on a new process")
    from lazypcuser.config import get_settings
    from lazypcuser.runner import _browser_kwargs
    from lazypcuser.browserpool import configure_pool

    kwargs = _browser_kwargs(get_settings())
    kwargs["headless"] = True
    configure_pool(lambda: kwargs, persistent_profile=False, parallel_tabs=1)
    _start_mock_llm()

    try:
        print(f"    [stage] ensuring session at {time.strftime('%H:%M:%S')}", flush=True)
        await global_pool._ensure_session()
        s = runner_mod.start_session(
            "Retry probe: go to example.com and extract the main heading.")
        # Deterministic mid-run kill: wait for the agent to pause at its
        # ask_user gate (genuinely mid-run), kill the browser, and only THEN
        # start the approver. The gate needs no browser to answer, so the
        # agent's next browser action is what hits the dead connection -
        # exactly the shape of a user closing the window mid-task.
        gated = await _wait_until(lambda: s.approval is not None,
                                  timeout=120, step=0.5)
        _check(problems, gated, f"task paused at its gate (status={s.status})")
        if not gated:
            return

        pid = global_pool._session._local_browser_watchdog.browser_pid
        import psutil
        proc = psutil.Process(int(pid))
        proc.kill()
        proc.wait(timeout=10)
        approver = asyncio.get_running_loop().create_task(_auto_approver(s))
        print("    browser killed mid-run; waiting for the retry", flush=True)
        print(f"    [stage] kill done at {time.strftime('%H:%M:%S')}", flush=True)

        # The retry re-claims and (watchdogless serial mode) spawns fresh.
        print(f"    [stage] waiting for final status at {time.strftime('%H:%M:%S')}", flush=True)
        # The status field flips through queued/error DURING the retry, so a
        # status snapshot lies. Await the session's underlying task: the real
        # end of the whole attempt loop (incl. the fresh-window relaunch).
        try:
            await asyncio.wait_for(asyncio.shield(s.task_ref), timeout=420)
            ok = True
        except (asyncio.TimeoutError, asyncio.CancelledError):
            ok = False
        print(f"    [stage] final status reached: {s.status} at {time.strftime('%H:%M:%S')}", flush=True)
        _check(problems, ok, f"task reached a final status ({s.status}: {s.error})")
        # Debug trail: what actually happened inside the run.
        for ev in s.events:
            body = {k: v for k, v in ev.items() if k not in ("seq", "ts")}
            print(f"    ev: {json.dumps(body, default=str)[:160]}")
        _check(problems, s.attempt == 2,
               f"session ran a second attempt (attempt={s.attempt})")

        # One history entry, with the loss AND the retry in provenance.
        entries = [e for e in read_history() if e["id"] == s.id]
        _check(problems, len(entries) == 1, "ONE history entry (upsert by id)")
        if entries:
            info = entries[0].get("pool") or {}
            kinds = [i.get("kind") for i in info.get("incidents", [])]
            _check(problems, "browser_lost" in kinds,
                   f"provenance records the browser_lost incident ({kinds})")
            _check(problems, info.get("retried") is True,
                   "provenance marks the retry")
        _check(problems, global_pool.is_running,
               "shared window is up again after the retry")
        approver.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await approver
    finally:
        # Bounded teardown: a wedged browser must not wedge the test process.
        with contextlib.suppress(Exception):
            await asyncio.wait_for(global_pool.shutdown(), timeout=45)
        # Restore the global pool to the server-default configuration.
        from lazypcuser.runner import setup_pool
        with contextlib.suppress(Exception):
            await asyncio.wait_for(setup_pool(), timeout=60)


async def main() -> int:
    problems: list[str] = []
    tests = [scenario_loop_basics, scenario_gives_up, scenario_history_upsert,
             scenario_provenance_merge, scenario_snapshot_attempt,
             scenario_cancel_between_attempts]
    if os.environ.get("RETRY_SKIP_UNIT") == "1":
        tests = []
    if os.environ.get("RETRY_SKIP_REAL") != "1":
        tests.append(scenario_real_browser_loss_retry)
    for t in tests:
        try:
            await t(problems)
        except Exception as exc:
            problems.append(f"{t.__name__} raised {type(exc).__name__}: {exc}")
            print(f"  FAIL: {t.__name__} raised {type(exc).__name__}: {exc}")
    import shutil
    shutil.rmtree(_HIST_TMP, ignore_errors=True)
    if problems:
        print(f"\nFAIL: {len(problems)} problem(s)")
        for p in problems:
            print(f" - {p}")
        return 1
    print("\nPASS: browser-loss retry scenarios all good")
    return 0


if __name__ == "__main__":
    # All bounded teardown (pool shutdown, setup_pool) happens inside main();
    # asyncio.run()'s own asyncgen/loop shutdown then hangs for minutes on
    # Windows after browser-use sessions. Run the loop manually and skip that
    # teardown entirely - the verdict is printed, so exit the process hard.
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    rc = loop.run_until_complete(main())
    sys.stdout.flush()
    os._exit(rc)
