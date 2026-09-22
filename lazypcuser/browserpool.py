"""One browser window for the whole app, one tab per task (N tabs in parallel mode).

The old model launched a fresh Chromium process for every session. That meant:

- a new maximized/fullscreen window popping up per task, stealing focus,
- a multi-second launch per task (startup crashes ~1 in a dozen launches),
- orphan windows whenever a run was cancelled or the app died,
- Chromium profile-cache races when a new task started while the old browser
  was still shutting down ("Preferences" / "Local State" corrupt state).

The pool fixes all of that by owning ONE Chromium window for the life of the
server process. Each task gets its own tab inside the shared window:

- the window never opens maximized (fixed size + position at launch),
- extra tabs are parked on about:blank and reused by the next task,
- between tasks the tab is cleaned: cookies+storage wiped (ephemeral mode) or
  stale state flushed, then navigated to a neutral page,
- on idle shutdown the whole window closes with the app.

Two modes:

- **Serial (default, PARALLEL_TABS=1):** the pool owns one primary
  BrowserSession; tasks take an exclusive lock on it. The focused tab is
  whatever the task navigates to; cleanup parks it afterward.

- **Parallel (PARALLEL_TABS=2..3, opt-in):** up to N tasks run at once, each
  pinned to its OWN tab of the shared window. The window is still launched by
  one primary session; every concurrent task attaches a lightweight extra
  BrowserSession to the same browser over cdp_url. Focus pinning is what makes
  this safe: each slot session's agent_focus_target_id is intercepted so the
  agent ALWAYS acts in its own tab, never in another task's. The approval gate
  is per-session, so every task still asks for its own confirmations.

Parallel mode is refused (serial fallback) when a persistent profile is set:
a profile must stay exclusive so two tasks can't clobber each other's cookies.
"""
from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import logging
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, AsyncIterator

import lazypcuser

log = logging.getLogger(__name__)

# A tab parked here before the next task claims it. Navigating here first
# guarantees the next task starts on a neutral page, not the previous task's
# logged-in portal.
PARK_URL = "about:blank"

_IDLE_TITLE = "LazyPCUser — idle"

_MAX_PARALLEL = 3  # hard cap: more tabs than this thrashes a normal desktop

# ----------------------------------------------------------- pool event log
# Every pool lifecycle event (window opened, slot claimed/released, launch
# retry, external-close relaunch, per-session browser loss) lands here: a
# bounded in-memory ring for the API and an append-only jsonl for
# post-mortems. The History view correlates sessions to these by session id.
_POOL_EVENTS: deque = deque(maxlen=200)
_POOL_EVENTS_FILE = lazypcuser.DATA_DIR / "pool_events.jsonl"
_POOL_SEQ = itertools.count(1)  # monotonic cursor; survives ring eviction

# Kinds worth flagging as warnings in UI feeds (recoveries, not routine).
POOL_WARN_KINDS = frozenset({
    "launch_retry", "launch_failed", "relaunch_failed",
    "external_close_relaunch", "session_discarded",
    "browser_lost", "cleanup_failed",
})


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime())


# ------------------------------------------------- browser-use private API
# Two spots reach into browser-use internals. They are wrapped so a library
# upgrade that renames a private attribute degrades to a graceful fallback
# (or an honest error) instead of silently breaking slot claims or liveness
# detection.
def _browser_pid_of(session: Any) -> int | None:
    """The local Chromium PID for a launched browser session, or None.

    None means 'unknown' - attached/remote session, or browser-use renamed
    its private watchdog. Callers treat None as: probe via CDP only."""
    try:
        pid = session._local_browser_watchdog.browser_pid
    except (AttributeError, TypeError):
        return None
    except Exception:
        return None
    try:
        return int(pid) if pid is not None else None
    except (TypeError, ValueError):
        return None


async def _open_tab_in_window(primary: Any, url: str) -> str:
    """Open a new tab in the shared window; return its CDP target id.

    Prefers browser-use's private _cdp_create_new_page, falls back to a raw
    CDP Target.createTarget on the session's own client."""
    try:
        return await primary._cdp_create_new_page(url)
    except AttributeError:
        pass  # private API renamed - use the raw CDP fallback below
    for attr in ("cdp_client", "_cdp_client_root"):
        client = getattr(primary, attr, None)
        if client is None:
            continue
        send_raw = getattr(client, "send_raw", None)
        try:
            if callable(send_raw):
                result = await send_raw("Target.createTarget", {"url": url})
            else:
                result = await client.send("Target.createTarget", {"url": url})
        except AttributeError:
            continue
        target_id = result.get("targetId") if isinstance(result, dict) else None
        if target_id:
            return str(target_id)
    raise RuntimeError(
        "cannot open a new tab in the shared window: no usable CDP client "
        "on the browser session (browser-use internals changed?)")


def record_pool_event(kind: str, session_id: str | None = None,
                      **detail: Any) -> int:
    """Record a pool lifecycle event (ring buffer + logs/pool_events.jsonl).

    Logging must never break a run: any serialization failure falls back to
    repr, and file errors are swallowed. Returns the event's sequence number.
    """
    event = {"n": next(_POOL_SEQ), "ts": _now_iso(), "kind": kind}
    if session_id:
        event["session"] = session_id
    if detail:
        event["detail"] = detail
    _POOL_EVENTS.append(event)
    # Fan out to the global UI stream so the header pill / pool pane react
    # without polling (best-effort; pool logging must never break a run).
    try:
        from . import events as _events
        _events.publish("pool_changed", event_kind=kind, session=session_id,
                        warn=kind in POOL_WARN_KINDS, **{
                            k: str(v)[:200] for k, v in detail.items()})
    except Exception:
        pass
    try:
        with _POOL_EVENTS_FILE.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(event, ensure_ascii=False, default=repr) + "\n")
    except Exception:
        pass
    return event["n"]


def pool_events_since(seq: int) -> list[dict]:
    """Ring events with sequence number > SEQ, oldest first (live-feed tailing).
    Events recorded before this process started its counter simply aren't
    returned once evicted - the jsonl keeps the durable record."""
    return [e for e in _POOL_EVENTS if e.get("n", 0) > seq]


def _pool_event_cursor() -> int:
    """Current high-water mark of the pool event sequence (a tailing task
    snapshots this at start and pool_events_since()s it afterward)."""
    return next(_POOL_SEQ) - 1


def recent_pool_events(limit: int = 100) -> list[dict]:
    """Newest-first snapshot of the pool event ring (for the API)."""
    items = list(_POOL_EVENTS)
    items.reverse()
    return items[:max(0, limit)]


def _record_session_event(session_meta: dict | None, kind: str,
                          session_id: str | None, **detail: Any) -> None:
    """Record an event AND attach it to the session's incident list when it
    represents a recovery-worthy hiccup."""
    record_pool_event(kind, session_id, **detail)
    if session_meta is not None:
        session_meta.setdefault("incidents", []).append(
            {"kind": kind, "ts": _now_iso(),
             **({"detail": detail} if detail else {})})


@dataclass(eq=False)  # identity-hashed: safe as a dict key
class Slot:
    """One parallel execution slot: a lightweight BrowserSession attached to
    the shared browser over cdp_url, pinned to its own tab."""
    session: Any = None
    tab_id: str | None = None
    created: float = field(default_factory=time.monotonic)
    meta: dict = field(default_factory=dict)  # pool_info: mode/tab/incidents


class BrowserPool:
    """Lazily starts one shared browser window and loans tabs out per task.

    While the watchdog is running (start_watchdog, wired at server startup),
    a window closed externally while idle is quietly relaunched in the
    background, so the next task never has to wait on a launch.
    """

    def __init__(self, browser_kwargs_factory) -> None:
        self._kwargs_factory = browser_kwargs_factory
        self._session: Any | None = None      # PRIMARY session (owns the process)
        self._lock = asyncio.Lock()           # serial mode: one task at a time
        self._start_lock = asyncio.Lock()     # serialize (re)start
        self._last_cleanup = 0.0
        self.persistent_profile = False       # set on first start (from settings)
        self._parallel_tabs = 1               # clamped setting (1 = serial)
        # Parallel slots: keyed by the Slot object so a stale slot object can
        # never release someone else's entry.
        self._slot_sessions: dict[Slot, None] = {}
        self._slot_lock = asyncio.Lock()      # guards slot map + tab claims
        self._claim_lock = asyncio.Lock()     # one claim at a time (tab pinning)
        self._claimed_tab_ids: set[str] = set()  # tabs owned by live tasks
        self._session_pool_info: dict | None = None  # provenance of the active serial task
        # External-close watchdog: polls browser health and quietly relaunches
        # the window if the user closed it while no task was running.
        self._watchdog_task: asyncio.Task | None = None
        self._watchdog_interval = 2.0
        self._watchdog_enabled = False
        self._relaunch_failures = 0

    # ---------------------------------------------------------- pool provenance
    def _begin_pool_info(self, mode: str, tab_id: str | None = None) -> dict:
        """Open a provenance record for a task about to use the browser."""
        info: dict = {
            "mode": mode,             # "serial" | "parallel"
            "tab_id": tab_id,
            "started": _now_iso(),
            "incidents": [],          # recoveries/hiccups attributed to THIS task
        }
        if tab_id:
            info["tab_short"] = tab_id[-8:]
        return info

    def pool_info_for(self, session: Any) -> dict | None:
        """The provenance record for a session loaned from this pool, or None
        (session came from elsewhere / already finalized)."""
        if session is None:
            return None
        if session is self._session:
            return self._session_pool_info
        slot = self._slot_for(session)
        if slot is not None:
            return slot.meta
        return None

    def swap_pool_info(self, session: Any, info: dict) -> None:
        """Replace a live loan's provenance record with INFO.

        Used by the runner's browser-loss retry: the re-claim opens a fresh
        record, but the SAME task keeps its original record (with the
        browser_lost incident); this points the pool's bookkeeping back at
        the merged one so the exit path finalizes the right dict."""
        if session is None:
            return
        if session is self._session:
            self._session_pool_info = info
            return
        slot = self._slot_for(session)
        if slot is not None:
            slot.meta = info

    def record_browser_loss(self, session: Any, source: str,
                            error: str = "", session_id: str | None = None) -> None:
        """Flag that the shared browser connection was lost while SESSION was
        using it (called from the runner's failure paths).

        Marks the task's provenance with browser_lost=True, appends an
        incident, and writes a standalone pool event so recoveries are
        debuggable from History even without the run log.
        """
        info = self.pool_info_for(session)
        _record_session_event(info, "browser_lost", session_id,
                              source=source, error=error[:300])
        if info is not None:
            info["browser_lost"] = True

    def _note_cleanup_failure(self, info: dict | None, error: Exception) -> None:
        """Between-task tab cleanup failed: record it on the affected task's
        provenance so the NEXT task inheriting the tab is debuggable."""
        _record_session_event(info, "cleanup_failed", None,
                              error=f"{type(error).__name__}: {error}"[:300])
    @contextlib.asynccontextmanager
    async def session(self) -> AsyncIterator[Any]:
        """Loan the shared browser for one task, with cleanup after.

        Serial mode: yields the primary BrowserSession (exclusive lock).
        Parallel mode: yields a slot session pinned to its own tab; raises
        RuntimeError if parallel mode is unavailable (persistent profile).
        Between tasks the tab is cleaned and parked; the window stays up.
        """
        if self._parallel_slots() > 1:
            async with self._execute_session() as slot_session:
                yield slot_session
            return
        async with self._lock:
            session = await self._ensure_session()
            info = self._begin_pool_info("serial")
            self._session_pool_info = info
            record_pool_event("task_started", mode="serial")
            try:
                yield session
            finally:
                self._session_pool_info = None
                info["finished"] = _now_iso()
                record_pool_event("task_released", mode="serial",
                                  incidents=len(info["incidents"]))
                await self._clean_tab_for_next_task(session, info=info)

    @contextlib.asynccontextmanager
    async def _execute_session(self) -> AsyncIterator[Any]:
        """Claim a parallel slot (own tab), yield its session, release it."""
        slot = await self._claim_slot()
        slot.meta = self._begin_pool_info("parallel", tab_id=slot.tab_id)
        record_pool_event("task_started", mode="parallel",
                          tab=slot.meta["tab_short"])
        try:
            yield slot.session
        finally:
            slot.meta["finished"] = _now_iso()
            record_pool_event("task_released", mode="parallel",
                              tab=slot.meta.get("tab_short"),
                              incidents=len(slot.meta["incidents"]))
            await self._release_slot(slot)

    def _parallel_slots(self) -> int:
        return 1 if self.persistent_profile else max(1, self._parallel_tabs)

    # ------------------------------------------------------------- health API
    def health_snapshot(self) -> dict:
        """Small state bundle for the UI's pool-health strip: is the shared
        window up, how busy is it, and how long since the last recovery.
        Cheap (no I/O): reads live state + the in-memory event ring."""
        up = self.is_running
        last: dict | None = None
        for ev in recent_pool_events(200):  # newest first
            if ev.get("kind") in POOL_WARN_KINDS:
                last = ev
                break
        last_ago: float | None = None
        if last:
            try:
                t = time.mktime(time.strptime(last["ts"], "%Y-%m-%dT%H:%M:%S"))
                last_ago = max(0.0, time.time() - t)
            except (ValueError, TypeError, KeyError):
                last_ago = None
        slots = self._parallel_slots()
        health = "ok"
        if not up:
            health = "down"
        elif last_ago is not None and last_ago < 300:
            health = "degraded"  # recovered very recently - watch it
        return {
            "window_state": "up" if up else "down",
            "mode": "parallel" if slots > 1 else "serial",
            "active_slots": self.active_slots,
            "max_slots": slots,
            "watchdog": bool(self._watchdog_enabled and self._watchdog_task
                             and not self._watchdog_task.done()),
            "last_recovery": ({"kind": last.get("kind"), "ts": last.get("ts"),
                               "ago_s": round(last_ago)}
                              if last and last_ago is not None else None),
            "health": health,
        }

    async def _claim_slot(self) -> Slot:
        """Attach a BrowserSession to the shared browser and pin it to a
        fresh tab. Serializes on _claim_lock so two tasks can't race the tab
        snapshot + claim."""
        primary = await self._ensure_session()
        cdp_url = primary.cdp_url
        if not cdp_url:
            raise RuntimeError("shared browser has no CDP url - cannot attach a parallel tab")
        async with self._claim_lock:
            # Grab the tab snapshot BEFORE creating the session, then pin to
            # a tab that exists in the snapshot: a tab opened between the
            # snapshot and the attach can't be stolen.
            async with self._slot_lock:
                taken = set(self._claimed_tab_ids)
            existing = {t.target_id for t in (await primary.get_tabs() or [])}
            slot = Slot()
            fresh = existing - taken
            if fresh:
                slot.tab_id = sorted(fresh)[0]  # deterministic: leftmost free tab
                log.info("browser pool: parallel slot claims existing tab %s",
                         slot.tab_id[-8:])
            else:
                # All tabs taken (or none yet): open one more in the window.
                slot.tab_id = await asyncio.wait_for(
                    _open_tab_in_window(primary, PARK_URL), timeout=15)
                log.info("browser pool: parallel slot opened a new tab %s",
                         slot.tab_id[-8:])
            async with self._slot_lock:
                self._claimed_tab_ids.add(slot.tab_id)
                self._slot_sessions[slot] = None
            try:
                slot.session = await self._spawn_attached_session(cdp_url)
                await self._pin_session_to_tab(slot)
            except BaseException:
                await self._discard_slot(slot, cleanup_tab=False)
                raise
            log.info("browser pool: parallel slot ready (tab %s, %d slot(s) active)",
                     (slot.tab_id or "?")[-8:], len(self._slot_sessions))
            return slot

    async def _spawn_attached_session(self, cdp_url: str) -> Any:
        """A lightweight BrowserSession ATTACHED to the running browser.

        Shares the browser process via cdp_url; launches nothing. The
        profile/user_data_dir args are removed: the attached session must not
        think it owns a profile (Chromium allows one process per user-data-dir).
        """
        from browser_use import BrowserSession

        kwargs = dict(self._kwargs_factory())
        kwargs.pop("user_data_dir", None)
        kwargs.pop("keep_alive", None)      # meaningful only for a launcher
        kwargs["cdp_url"] = cdp_url
        session = BrowserSession(**kwargs)
        try:
            await session.start()
        except BaseException:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(session.kill(), timeout=10)
            raise
        return session

    async def _pin_session_to_tab(self, slot: Slot) -> None:
        """Point a fresh slot session at its own tab.

        Focus pinning is per-SESSION-OBJECT: agent_focus_target_id is a
        pydantic PrivateAttr, so setting it here affects only this slot, and
        navigate_to always reuses the focused tab - this agent can only ever
        act inside its own tab. The runner re-asserts the pin after every
        step (pool.reassert_focus) as belt-and-braces; the only library code
        that moves focus otherwise is dead-target recovery, where any
        behavior is best-effort anyway.
        """
        session = slot.session
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            sm = getattr(session, "session_manager", None)
            if sm is None:
                # Test fakes (and degenerate states) have no session manager:
                # nothing to wait for, pin directly.
                break
            if slot.tab_id is not None and sm.get_target(slot.tab_id) is not None:
                break
            await asyncio.sleep(0.1)
        else:
            raise RuntimeError("slot tab never registered with the attached session")
        session.agent_focus_target_id = slot.tab_id
        sm = getattr(session, "session_manager", None)
        if sm is not None:
            with contextlib.suppress(Exception):
                await sm.ensure_valid_focus(timeout=5)
        if session.agent_focus_target_id != slot.tab_id:
            raise RuntimeError("could not pin slot session to its tab")

    def _slot_for(self, session: Any) -> Slot | None:
        for slot in self._slot_sessions:
            if slot.session is session:
                return slot
        return None

    async def reassert_focus(self, session: Any) -> None:
        """Re-pin a slot session to its own tab (cheap, called per step).
        No-op for the primary session (serial mode)."""
        slot = self._slot_for(session)
        if slot is not None and slot.tab_id is not None \
                and session.agent_focus_target_id != slot.tab_id:
            with contextlib.suppress(Exception):
                session.agent_focus_target_id = slot.tab_id
                await session.session_manager.ensure_valid_focus(timeout=5)

    async def _release_slot(self, slot: Slot) -> None:
        """Clean the slot's OWN tab, then disconnect the slot session."""
        await self._clean_slot_tab(slot, info=slot.meta)
        await self._discard_slot(slot, cleanup_tab=False)

    async def _discard_slot(self, slot: Slot, cleanup_tab: bool = False) -> None:
        if cleanup_tab:
            await self._clean_slot_tab(slot)
        async with self._slot_lock:
            self._slot_sessions.pop(slot, None)
            self._claimed_tab_ids.discard(slot.tab_id)
        if slot.session is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(slot.session.stop(), timeout=10)
            log.info("browser pool: parallel slot released (browser untouched)")

    async def _clean_slot_tab(self, slot: Slot, info: dict | None = None) -> None:
        """Reset the slot's own tab between tasks. Never touches other tabs:
        in parallel mode a sibling task may be living in one right now."""
        session, tab_id = slot.session, slot.tab_id
        if session is None:
            return
        if not self.persistent_profile:
            with contextlib.suppress(Exception):
                await session.clear_cookies()
        try:
            await asyncio.wait_for(session.navigate_to(PARK_URL, new_tab=False),
                                   timeout=20)
        except Exception as exc:
            self._note_cleanup_failure(info, exc)
        with contextlib.suppress(Exception):
            await self._evaluate_in_tab(session, tab_id, _title_stamp_js(""))

    async def shutdown(self) -> None:
        """Stop the watchdog, drop slot sessions, close the window (shutdown)."""
        await self.stop_watchdog()
        slots = list(self._slot_sessions)
        async with self._slot_lock:
            self._slot_sessions.clear()
            self._claimed_tab_ids.clear()
        for slot in slots:
            if slot.session is not None:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(slot.session.stop(), timeout=5)
        async with self._start_lock:
            session, self._session = self._session, None
        if session is not None:
            try:
                await asyncio.wait_for(session.kill(), timeout=15)
                log.info("browser pool: window closed")
            except Exception as exc:
                log.warning("browser pool: window close failed: %s", exc)

    @property
    def is_running(self) -> bool:
        return self._session is not None

    @property
    def busy(self) -> bool:
        """True while any task holds the browser (serial: exclusive lock;
        parallel: any active slot)."""
        return self._lock.locked() or bool(self._slot_sessions)

    @property
    def active_slots(self) -> int:
        """Number of live parallel slots (0 in serial mode)."""
        return len(self._slot_sessions)

    def configure_parallel(self, parallel_tabs: int) -> None:
        """Clamped parallel-tab count (1 = serial). Persistent-profile mode
        always forces 1 (profile exclusivity beats throughput)."""
        n = max(1, min(int(parallel_tabs or 1), _MAX_PARALLEL))
        if self.persistent_profile:
            n = 1
        self._parallel_tabs = n

    # --------------------------------------------------------------- labels
    async def set_task_label(self, label: str, session: Any = None) -> None:
        """Prefix the active tab's title with the task name.

        The prefix shows up in the tab strip and the window title bar, so a
        queued task is identifiable at a glance. Sites rewrite document.title
        on navigation, so the runner re-stamps this after every step; the
        stamp expression strips any previous [label] prefix first so repeated
        calls never stack. Parallel slots pass their own session so the label
        lands in THEIR tab, not the primary's.
        """
        # Cosmetic only: any failure here must never break a task.
        try:
            if session is not None:
                await self._evaluate_in_tab(session, None, _title_stamp_js(label))
            else:
                await self._evaluate_in_active_tab(_title_stamp_js(label))
        except Exception as exc:
            log.debug("browser pool: tab label skipped (%s)", exc)

    async def clear_task_label(self) -> None:
        """Reset the parked tab's title to a neutral idle marker."""
        try:
            await self._evaluate_in_active_tab(
                f"(() => {{ try {{ document.title = {json.dumps(_IDLE_TITLE)}; }}"
                " catch (e) {} })()")
        except Exception as exc:
            log.debug("browser pool: tab label clear skipped (%s)", exc)

    # ------------------------------------------------------------ watchdog
    def start_watchdog(self, poll_interval: float = 2.0) -> None:
        """Start polling the shared browser's health (external-close detection).

        If the window is closed by hand while no task holds the browser, the
        dead session is discarded and a replacement window is opened quietly
        in the background, so the next task never waits on a launch (and the
        agent window is simply back, as if nothing happened).
        """
        self._watchdog_interval = poll_interval
        self._watchdog_enabled = True
        if self._watchdog_task is not None and not self._watchdog_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            log.debug("browser pool: watchdog start skipped (no running loop)")
            return
        self._watchdog_task = loop.create_task(self._watchdog_loop())

    async def stop_watchdog(self) -> None:
        """Stop the external-close watchdog (server shutdown)."""
        self._watchdog_enabled = False
        task, self._watchdog_task = self._watchdog_task, None
        if task is not None:
            task.cancel()
            # CancelledError is a BaseException on modern Python - suppress it
            # explicitly so a cancelling watchdog task can't abort shutdown.
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    async def _watchdog_loop(self) -> None:
        log.info("browser pool: external-close watchdog running (every %.0fs)",
                 self._watchdog_interval)
        retry_relaunch = False  # a relaunch failed; keep trying on later ticks
        while True:
            await asyncio.sleep(self._watchdog_interval)
            try:
                if not self._watchdog_enabled:
                    continue
                # A task holding the browser is stepping against it right now.
                # If the window dies mid-task, that task fails with a clear
                # error and the post-task cleanup discards the session - the
                # watchdog must not race that with a relaunch, since a fresh
                # window would steal focus and orphan the agent mid-step.
                if self.busy:
                    continue
                session = self._session
                if session is None:
                    if retry_relaunch:
                        # Previous tick saw a dead window but the relaunch
                        # failed (_session stays None until start() succeeds).
                        # Don't give up: try again this tick.
                        async with self._start_lock:
                            if (self._session is None and self._watchdog_enabled
                                    and not self.busy):
                                if await self._try_spawn_quietly():
                                    retry_relaunch = False
                    continue  # not started yet; opens lazily on the next task
                if await self._browser_alive(session):
                    retry_relaunch = False
                    continue
                # Re-check everything under the start lock. Note the watchdog
                # never takes self._lock: the task path locks _lock then
                # _start_lock, so _lock here would be an ABBA deadlock.
                async with self._start_lock:
                    # A task claimed the browser between the health check and
                    # now (or shutdown tore it down): it owns the dead
                    # session's cleanup - don't fight it.
                    if (self._session is None or not self._watchdog_enabled
                            or self.busy):
                        continue
                    if await self._browser_alive(self._session):
                        continue
                    log.info("browser pool: window was closed externally - relaunching")
                    record_pool_event("external_close_relaunch")
                    old, self._session = self._session, None
                    with contextlib.suppress(Exception):
                        await asyncio.wait_for(old.kill(), timeout=10)
                    if not await self._try_spawn_quietly():
                        retry_relaunch = True

            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.debug("browser pool: watchdog poll error: %s", exc)

    async def _try_spawn_quietly(self) -> bool:
        """Attempt a relaunch; on failure log with a decaying level and report.

        Returns True on success. On failure _session stays None and the caller
        (watchdog tick or next task) retries later. The first few failures log
        at WARNING; a persistently broken Chromium then drops to DEBUG so a
        retry every poll interval can't spam the log.
        """
        try:
            await self._spawn()
            self._relaunch_failures = 0
            return True
        except Exception as exc:
            self._relaunch_failures += 1
            level = (logging.WARNING if self._relaunch_failures <= 3
                     else logging.DEBUG)
            log.log(level, "browser pool: watchdog relaunch failed (%s) - will retry",
                    exc)
            record_pool_event("relaunch_failed",
                              failures=self._relaunch_failures,
                              error=f"{type(exc).__name__}: {exc}"[:300])
            return False

    async def _browser_alive(self, session: Any) -> bool:
        """Cheap, precise liveness check for the shared (locally launched)
        browser.

        1. PID check: the Chromium process from the launch subprocess still
           exists. Fast, no CDP round trip, and precise for the common case
           (the window was closed by hand / killed in task manager).
        2. Real CDP round trip: Runtime.evaluate proves the DevTools
           connection and message loop still respond. Cached getters
           (get_current_page_url / get_tabs) intentionally do NOT work here -
           they read session-manager state and succeed even on a dead socket.
           For remote cdp_url browsers (no local pid) this probe is the whole
           check.
        """
        try:
            pid = _browser_pid_of(session)
            if pid is not None:
                import psutil
                if not psutil.pid_exists(pid):
                    return False
        except Exception:
            pass  # a broken probe must never break the watchdog loop
        try:
            # "1" - a no-op expression that still exercises the full CDP path,
            # against exactly the session that was validated above (never a
            # different handle that may have been swapped in).
            await self._evaluate_in_active_tab("1", session=session)
            return True
        except asyncio.CancelledError:
            raise
        except Exception:
            return False

    async def _spawn(self) -> None:
        """Create and start a fresh shared session (call with _start_lock held
        and _session None). Both creation paths (task + watchdog) funnel
        through here so there is exactly one way to open the window.

        Chromium's startup is flaky (~1 in a dozen launches the process exits
        before CDP answers), so a launch failure is retried with a short
        backoff before giving up - a task should never die to a transient.
        Only ordinary Exceptions retry; cancellation propagates untouched.
        """
        from browser_use import BrowserSession

        last_exc: Exception | None = None
        for attempt in (1, 2, 3):
            session = BrowserSession(**self._kwargs_factory())
            try:
                await session.start()
                break
            except asyncio.CancelledError:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(session.kill(), timeout=10)
                raise
            except Exception as exc:
                last_exc = exc
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(session.kill(), timeout=10)
                if attempt == 3:
                    record_pool_event("launch_failed",
                                      error=f"{type(exc).__name__}: {exc}"[:300])
                    raise
                log.warning("browser pool: launch attempt %d failed (%s) - retrying",
                            attempt, exc)
                record_pool_event("launch_retry", attempt=attempt,
                                  error=f"{type(exc).__name__}: {exc}"[:300])
                await asyncio.sleep(1.5)
        self._session = session  # visible only once start() succeeded
        # New browser process: old slot sessions and claimed tab ids pointed
        # at the dead one; drop them so claims re-snapshot against reality.
        async with self._slot_lock:
            self._claimed_tab_ids.clear()
            self._slot_sessions.clear()
        self._last_cleanup = 0.0  # fresh window: first claim skips tab cleanup
        record_pool_event("window_opened")
        log.info("browser pool: shared agent window is back")

    async def get_active_tab_title(self) -> str:
        """Read the focused tab's document.title (tests / UI introspection)."""
        session = self._session
        if session is None:
            return ""
        cdp_session = await session.get_or_create_cdp_session(focus=False)
        try:
            result = await asyncio.wait_for(
                cdp_session.cdp_client.send.Runtime.evaluate(
                    params={"expression": "document.title"},
                    session_id=cdp_session.session_id,
                ), timeout=5)
            return str((result.get("result") or {}).get("value") or "")
        finally:
            with contextlib.suppress(Exception):
                await cdp_session.detach()

    async def _evaluate_in_active_tab(self, expression: str,
                                      session: Any | None = None) -> None:
        """Run a tiny JS snippet in the focused tab (no focus change)."""
        session = session if session is not None else self._session
        if session is None:
            return
        # focus=False: stamp the title WITHOUT switching tabs - the agent's
        # focus must stay exactly where it is.
        cdp_session = await session.get_or_create_cdp_session(focus=False)
        try:
            # Hard timeout: a wedged CDP connection must never stall the
            # agent's step loop (on_step_end awaits this between steps).
            await asyncio.wait_for(
                cdp_session.cdp_client.send.Runtime.evaluate(
                    params={"expression": expression},
                    session_id=cdp_session.session_id,
                ), timeout=5)
        finally:
            with contextlib.suppress(Exception):
                await cdp_session.detach()

    async def _evaluate_in_tab(self, session: Any, tab_id: str | None,
                               expression: str) -> None:
        """Run a tiny JS snippet in a SPECIFIC tab of a session (parallel
        slots use this so their labels land in their own tab)."""
        cdp_session = await session.get_or_create_cdp_session(
            target_id=tab_id, focus=False)
        try:
            await asyncio.wait_for(
                cdp_session.cdp_client.send.Runtime.evaluate(
                    params={"expression": expression},
                    session_id=cdp_session.session_id,
                ), timeout=5)
        finally:
            with contextlib.suppress(Exception):
                await cdp_session.detach()

    # ------------------------------------------------------------- internal
    async def _ensure_session(self) -> Any:
        async with self._start_lock:
            if self._session is None:
                log.info("browser pool: starting the shared agent window")
                await self._spawn()
            return self._session

    async def discard_session(self) -> None:
        """Drop a dead/broken shared session WITHOUT starting a replacement.

        Used on task-failure paths, where the failure itself already told the
        user the window died; the next task (or a watchdog tick, if the
        watchdog is running) then opens the replacement. Keeping this lazy
        here means a broken session can never hide behind an eager one.
        """
        async with self._start_lock:
            old, self._session = self._session, None
        async with self._slot_lock:
            self._slot_sessions.clear()
            self._claimed_tab_ids.clear()
        if old is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(old.kill(), timeout=10)
            record_pool_event("session_discarded",
                              reason="browser connection lost")
            log.info("browser pool: dead session discarded - a new window will open on the next task")

    async def _clean_tab_for_next_task(self, session: Any,
                                       info: dict | None = None) -> None:
        """Reset the tab between tasks so no task inherits the last one's state."""
        if time.monotonic() - self._last_cleanup < 0.05:
            return  # never cleaned yet / re-entry, nothing to reset
        try:
            await asyncio.wait_for(self._clean_tab_inner(session), timeout=25)
            self._last_cleanup = time.monotonic()
        except asyncio.CancelledError:
            # Server shutdown or cancel while cleaning: the browser is being
            # torn down anyway; never let this escape into the next task.
            with contextlib.suppress(Exception):
                raise
        except Exception as exc:
            log.warning("browser pool: tab cleanup skipped (%s)", exc)
            self._note_cleanup_failure(info, exc)
            if self._browser_dead(exc):
                with contextlib.suppress(Exception):
                    await self.discard_session()

    @staticmethod
    def _browser_dead(exc: Exception) -> bool:
        text = f"{type(exc).__name__}: {exc}".lower()
        return any(k in text for k in (
            "websocket", "target closed", "browser has been closed",
            "connection refused", "session closed", "cdp",
        ))

    async def _clean_tab_inner(self, session: Any) -> None:
        # Ephemeral mode: wipe cookies + site data so the next task starts
        # logged out. Persistent profile mode: keep logins, just reset focus.
        if not self.persistent_profile:
            with contextlib.suppress(Exception):
                await session.clear_cookies()

        # Park the tab on a neutral page. about:blank via navigate_to reuses
        # the focused tab (new_tab=False), so no new windows/tabs appear.
        with contextlib.suppress(Exception):
            await asyncio.wait_for(
                session.navigate_to(PARK_URL, new_tab=False), timeout=20)

        # Idle marker: the parked tab reads "LazyPCUser — idle" until the
        # next task stamps its own name on it.
        await self.clear_task_label()

        # Extra tabs (a target=_blank popup the site forced open) get closed
        # so the window is back to exactly one tab. The focused one survives.
        # Serial mode only: in parallel mode other tabs belong to sibling
        # tasks and must never be touched.
        if self._parallel_slots() <= 1:
            with contextlib.suppress(Exception):
                focus = getattr(session, "agent_focus_target_id", None)
                tabs = await session.get_tabs()
                for tab in tabs or []:
                    if tab.target_id != focus:
                        with contextlib.suppress(Exception):
                            await session._cdp_close_page(tab.target_id)


# Process-wide pool. runner.py wires the kwargs factory + profile mode at
# import/startup time (see lazypcuser.runner.setup_pool / configure_pool).
pool = BrowserPool(lambda: {})
_pool_configured = False


def configure_pool(browser_kwargs_factory, persistent_profile: bool,
                   parallel_tabs: int = 1) -> None:
    """Wire the process-wide pool with this process's settings (server start)."""
    global _pool_configured
    pool._kwargs_factory = browser_kwargs_factory
    pool.persistent_profile = persistent_profile
    pool.configure_parallel(parallel_tabs)
    _pool_configured = True


def _title_stamp_js(label: str) -> str:
    """JS expression that prefixes document.title with '[label] ', replacing
    any previous '[...] ' prefix instead of stacking. Label text is JSON-
    escaped so quotes/backslashes/emoji in task text stay safe."""
    text = " ".join((label or "").split())
    if len(text) > 48:
        text = text[:48].rstrip() + "…"
    prefix = json.dumps(f"[{text}] ") if text else json.dumps("")
    # Matches a leading '[up to 80 non-] chars] ' and drops it.
    return (
        "(() => { try {"
        f"document.title = {prefix} + document.title.replace(/^\\[[^\\]\\n]{{1,80}}\\]\\s*/, '');"
        "} catch (e) {} })()"
    )
