"""Phase-1 regression tests: bug fixes + the global event backbone.

Run:  .venv/Scripts/python scripts/test_events_api.py
Set EVENTS_SKIP_REAL=1 to skip the real-browser end-to-end scenario.

Covers:
  1.  get_settings() caching + invalidate_settings()
  2.  events bus: publish / snapshot / since_seq / subscriber fan-out
  3.  Session.emit feeds the global bus (session_status / session_event)
  4.  runner._archive publishes history_changed (every final status path)
  5.  GET /api/events SSE: replay header + since_seq filtering (in-process)
  6.  GET /api/health: one payload with pool + queue + ollama + version
  7.  GET /api/sessions/{id} ?limit=&before= pagination (has_more / first_seq)
  8.  _prune_once() drops finished sessions from _ACTIVE
  9.  pool private-API helpers: pid probe None-safety + CDP tab-open fallback
  10. /api/sessions/{id}/log blocks path traversal
  11. desktop._virtual_screen fails with a clear message off-Windows
  12. frontend regression greps: no setInterval, Reply card, load-earlier,
      regenerated ui_preview
  13. (real browser) task through the genuine runner path still completes
      and publishes session_status events
"""
from __future__ import annotations

import os

os.environ["OLLAMA_BASE_URL"] = "http://127.0.0.1:8990/v1"
os.environ["OLLAMA_MODEL"] = "mock"
os.environ["OLLAMA_API_KEY"] = "ollama"
os.environ["HEADLESS"] = "true"

import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import lazypcuser
from lazypcuser import events
from lazypcuser.config import get_settings, invalidate_settings
from lazypcuser.session import Session, _FINAL_STATUSES

problems: list[str] = []


def _check(cond: bool, msg: str) -> None:
    if cond:
        print(f"  ok: {msg}")
    else:
        problems.append(msg)
        print(f"  FAIL: {msg}")


# ---------------------------------------------------------------------------
def scenario_settings(problems: list[str]) -> None:
    print("1. get_settings cache + invalidate")
    invalidate_settings()
    s1 = get_settings()
    s2 = get_settings()
    _check(s1 is s2, "repeated calls return the cached singleton")
    invalidate_settings()
    _check(get_settings() is not s1, "invalidate_settings() forces a re-read")


# ---------------------------------------------------------------------------
def scenario_bus(problems: list[str]) -> None:
    print("2. events bus semantics")
    seq0 = events.current_seq()
    e1 = events.publish("t_a", x=1)
    e2 = events.publish("t_b", y=2)
    _check(e1 and e2 and e2["seq"] == e1["seq"] + 1, "seq is monotonic")
    _check([e["kind"] for e in events.snapshot(seq0)] == ["t_a", "t_b"],
           "snapshot(since_seq) returns only newer events, oldest first")
    q = events.register_sub()
    e3 = events.publish("t_c")
    _check(q.qsize() == 1 and q.get_nowait() is e3, "subscriber receives live events")
    events.drop_sub(q)
    try:
        events.publish("t_d")  # no subscribers
        events.publish("t_e", weird=object())  # exotic payload must not raise
        _check(True, "publish never raises (no subs / exotic payload)")
    except Exception as exc:  # pragma: no cover
        _check(False, f"publish raised: {exc}")


# ---------------------------------------------------------------------------
def scenario_session_feed(problems: list[str]) -> None:
    print("3. Session.emit feeds the global bus")

    async def run() -> list[str]:
        before = events.current_seq()
        s = Session("evapi01", "t")
        await s.emit("status", status="running")
        await s.emit("step", n=1)
        await s.emit("approval_request", approval_id="a1", action="click")
        await s.emit("done", result="x")
        return [e["kind"] for e in events.snapshot(before)]

    kinds = asyncio.run(run())
    _check(kinds.count("session_status") == 2, "status + done -> session_status")
    _check("session_event" in kinds, "approval_request -> session_event")


# ---------------------------------------------------------------------------
def scenario_archive_feed(problems: list[str]) -> None:
    print("4. runner._archive publishes history_changed")
    from lazypcuser import runner
    before = events.current_seq()
    s = Session("evapi02", "t")
    s.status = "done"
    runner._archive(s)
    kinds = [e["kind"] for e in events.snapshot(before)]
    _check("history_changed" in kinds, "history_changed lands on the bus")


# ---------------------------------------------------------------------------
def scenario_global_stream(problems: list[str]) -> None:
    print("5. /api/events SSE (in-process)")
    from lazypcuser.main import api_events_global

    async def run() -> tuple[str, str]:
        events.publish("t_stream", z=3)
        resp = await api_events_global(since_seq=0)
        gen = resp.body_iterator
        chunks = []
        try:
            while True:  # drain the replay until the stream goes quiet
                chunks.append(await asyncio.wait_for(gen.__anext__(), timeout=2))
        except (StopAsyncIteration, asyncio.TimeoutError):
            pass
        await gen.aclose()
        full = "".join(chunks)
        resp2 = await api_events_global(since_seq=events.current_seq())
        gen2 = resp2.body_iterator
        chunks2 = []
        try:
            chunks2.append(await asyncio.wait_for(gen2.__anext__(), timeout=2))
        except (StopAsyncIteration, asyncio.TimeoutError):
            pass
        await gen2.aclose()
        return full, "".join(chunks2)

    full, fresh = asyncio.run(run())
    _check("retry: 3000" in full, "stream opens with the retry hint")
    _check("session_status" in full or "t_stream" in full,
           "history replays to a new subscriber")
    _check('"kind"' in full, "events are JSON data frames")
    _check("t_stream" not in fresh, "since_seq=now yields nothing old")


# ---------------------------------------------------------------------------
def scenario_health(problems: list[str]) -> None:
    print("6. /api/health aggregate")
    from lazypcuser.main import api_health
    data = asyncio.run(api_health())
    _check(set(data) >= {"version", "pool", "queue", "ollama",
                         "active_sessions", "events_seq"},
           f"one payload covers pool+queue+ollama+version ({sorted(data)})")
    _check(set(data["queue"]) >= {"total", "queued", "running"}, "queue counts present")
    _check("ok" in data["ollama"], "ollama status present (offline ok here)")


# ---------------------------------------------------------------------------
def scenario_session_pagination(problems: list[str]) -> None:
    print("7. /api/sessions/{id} limit/before pagination")
    from lazypcuser.main import _ACTIVE, api_session
    s = Session("evapi03", "t")

    async def fill() -> None:
        for i in range(30):
            await s.emit("step", n=i)

    asyncio.run(fill())
    _ACTIVE[s.id] = s
    try:
        full = asyncio.run(api_session(s.id, limit=0, before=0))
        _check(len(full["events"]) == 30 and full.get("has_more") is False,
               "no params -> full snapshot, nothing hidden")
        tail = asyncio.run(api_session(s.id, limit=10, before=0))
        _check([e["seq"] for e in tail["events"]] == list(range(20, 30)),
               "limit=10 returns the LAST 10 events")
        _check(tail["has_more"] is True and tail["first_seq"] == 20,
               "has_more + first_seq point at the older page")
        mid = asyncio.run(api_session(s.id, limit=5, before=20))
        _check([e["seq"] for e in mid["events"]] == list(range(15, 20)),
               "before=20 pages strictly older events")
        _check(mid["has_more"] is True, "older page still has more")
        head = asyncio.run(api_session(s.id, limit=5, before=5))
        _check(head["has_more"] is False, "seq 0 start -> no more pages")
    finally:
        _ACTIVE.pop(s.id, None)


# ---------------------------------------------------------------------------
def scenario_prune(problems: list[str]) -> None:
    print("8. _prune_once drops finished sessions")
    from lazypcuser import main as m
    from lazypcuser.main import _ACTIVE
    live = Session("evapi04", "t"); live.status = "running"
    dead = Session("evapi05", "t"); dead.status = "error"
    _ACTIVE[live.id] = live
    _ACTIVE[dead.id] = dead
    n = m._prune_once()
    _check(n == 1 and dead.id not in _ACTIVE and live.id in _ACTIVE,
           "finished sessions pruned, live ones kept")
    _ACTIVE.pop(live.id, None)


# ---------------------------------------------------------------------------
def scenario_pool_helpers(problems: list[str]) -> None:
    print("9. pool private-API helpers degrade gracefully")
    from lazypcuser.browserpool import _browser_pid_of, _open_tab_in_window

    class _WD:
        browser_pid = 1234
    s_with = type("S", (), {})()
    s_with._local_browser_watchdog = _WD()
    _check(_browser_pid_of(s_with) == 1234, "pid read from the watchdog when present")

    s_without = type("S", (), {})()
    _check(_browser_pid_of(s_without) is None,
           "missing watchdog -> None (CDP probe only), never raises")

    s_broken = type("S", (), {})()
    s_broken._local_browser_watchdog = property(lambda self: (_ for _ in ()).throw(RuntimeError("x")))
    try:
        _check(_browser_pid_of(s_broken) is None, "broken watchdog -> None")
    except Exception as exc:  # pragma: no cover
        _check(False, f"broken watchdog raised: {exc}")

    class _Client:
        async def send_raw(self, method, params):
            assert method == "Target.createTarget"
            return {"targetId": "TABFALLBACK"}

    class _Primary:  # private helper renamed -> fallback must kick in
        cdp_client = _Client()

        def _cdp_create_new_page(self, url):
            raise AttributeError("renamed in this browser-use version")

    tab = asyncio.run(_open_tab_in_window(_Primary(), "about:blank"))
    _check(tab == "TABFALLBACK", "tab-open falls back to raw CDP createTarget")

    class _Doomed:  # no private helper, no client -> honest error
        def _cdp_create_new_page(self, url):
            raise AttributeError("nope")
    try:
        asyncio.run(_open_tab_in_window(_Doomed(), "about:blank"))
        _check(False, "no-client case should raise a clear RuntimeError")
    except RuntimeError as exc:
        _check("cannot open a new tab" in str(exc), "no-client case raises a clear error")


# ---------------------------------------------------------------------------
def scenario_log_traversal(problems: list[str]) -> None:
    print("10. session log endpoint blocks path traversal")
    from fastapi import HTTPException
    from lazypcuser.main import api_session_log
    for evil in ("../../.env", "..\\..\\.env", "x/../../y"):
        try:
            asyncio.run(api_session_log(evil))
            _check(False, f"traversal '{evil}' was not blocked")
        except HTTPException as exc:
            _check(exc.status_code == 404, f"traversal '{evil}' -> 404")
        except (OSError, ValueError):
            _check(True, f"traversal '{evil}' rejected (path error)")


# ---------------------------------------------------------------------------
def scenario_desktop_guard(problems: list[str]) -> None:
    print("11. desktop._virtual_screen platform guard")
    if sys.platform.startswith("win"):
        print("  skip: on Windows the real path is the tested one")
        return
    from lazypcuser import desktop
    try:
        desktop._virtual_screen()
        _check(False, "non-Windows should raise")
    except RuntimeError as exc:
        _check("Windows-only" in str(exc) and "DESKTOP_CONTROL" in str(exc),
               "clear, actionable error off-Windows")


# ---------------------------------------------------------------------------
def scenario_frontend(problems: list[str]) -> None:
    print("12. frontend regression greps")
    # app.js is served as a concatenation of static/js/*.js (see main.py);
    # greps run over the joined sections exactly as the browser sees them.
    jsdir = lazypcuser.STATIC_DIR / "js"
    app = "\n".join(p.read_text(encoding="utf-8") for p in sorted(jsdir.glob("*.js")))
    css = (lazypcuser.STATIC_DIR / "style.css").read_text(encoding="utf-8")
    html = (lazypcuser.STATIC_DIR / "index.html").read_text(encoding="utf-8")
    preview = (lazypcuser._APP_DIR / "scripts" / "ui_preview.html").read_text(encoding="utf-8")
    _check("setInterval(" not in app, "no setInterval pollers left in app.js")
    _check("connectBus(" in app and "/api/events?since_seq=" in app,
           "single global EventSource with since_seq")
    _check('id="apReply"' in html and 'respond("reply")' in app,
           "question cards have a real Send reply button")
    _check("apReply" in app and "apComment" in app,
           "reply textarea + note field both wired")
    _check('id="loadEarlier"' in html and "loadEarlier" in app,
           "load-earlier control present")
    _check("FEED_CAP" in app and "HISTORY_CAP" in app,
           "feed and history render caps in place")
    _check('id="styleCss"' not in html and "--red:" in css
           and "var(--danger)" not in css and "var(--danger)" not in html,
           "CSS tokens resolved (no undefined var(--danger))")
    _check("scheduleHistoryRefresh" in app and "schedulePoolRefresh" in app,
           "bus bursts are debounced (history + pool health)")
    _check("children.length >= 4" in app,
           "toast stack is capped")
    _check("connectBus" in preview and "poolPill" in preview,
           "ui_preview.html regenerated (bug 9)")
    _check((lazypcuser._APP_DIR / "scripts" / "make_archive.py").exists(),
           "make_archive.py exists (bug 10)")


# ---------------------------------------------------------------------------
def scenario_real_task(problems: list[str]) -> None:
    print("13. real task through the runner (mock LLM) end to end")
    if os.environ.get("EVENTS_SKIP_REAL") == "1":
        print("  skip: EVENTS_SKIP_REAL=1")
        return
    import threading
    script_dir = os.path.dirname(os.path.abspath(__file__))
    if script_dir not in sys.path:
        sys.path.insert(0, script_dir)
    import mock_llm
    threading.Thread(
        target=mock_llm.ThreadingHTTPServer(
            ("127.0.0.1", mock_llm.PORT), mock_llm.Handler).serve_forever,
        daemon=True).start()
    from lazypcuser.browserpool import configure_pool, pool
    from lazypcuser.main import _ACTIVE
    from lazypcuser.runner import _browser_kwargs, start_session

    async def run() -> tuple[Session, list[str]]:
        kwargs = _browser_kwargs(get_settings())
        kwargs["headless"] = True
        configure_pool(lambda: kwargs, persistent_profile=False, parallel_tabs=1)
        before = events.current_seq()
        await pool._ensure_session()
        s = start_session("Events API test: go to example.com, extract the main "
                          "heading, then ask me whether to finish.")
        _ACTIVE[s.id] = s

        async def approver() -> None:
            while s.status not in ("done", "error", "stopped", "cancelled"):
                ap = s.approval
                if ap is not None and ap.future is not None and not ap.future.done():
                    if ap.kind == "question":
                        s.resolve_approval(ap.id, {"action": "reply", "reply": "yes, finish"})
                    else:
                        s.resolve_approval(ap.id, {"action": "approve"})
                await asyncio.sleep(0.1)

        try:
            await asyncio.wait_for(
                asyncio.gather(approver(), s.task_ref), timeout=240)
        finally:
            _ACTIVE.pop(s.id, None)
            import contextlib
            with contextlib.suppress(Exception):
                await asyncio.wait_for(pool.shutdown(), timeout=30)
        return s, [e["kind"] for e in events.snapshot(before)]

    s, kinds = asyncio.run(run())
    _check(s.status == "done", f"task completes (status={s.status}: {s.error})")
    _check("session_status" in kinds, "the real run publishes session_status events")
    _check("history_changed" in kinds, "history_changed published on archive")


# ---------------------------------------------------------------------------
def main() -> int:
    for fn in (scenario_settings, scenario_bus, scenario_session_feed,
               scenario_archive_feed, scenario_global_stream, scenario_health,
               scenario_session_pagination, scenario_prune,
               scenario_pool_helpers, scenario_log_traversal,
               scenario_desktop_guard, scenario_frontend, scenario_real_task):
        try:
            fn(problems)
        except Exception as exc:
            import traceback
            traceback.print_exc()
            problems.append(f"{fn.__name__} crashed: {type(exc).__name__}: {exc}")
    print()
    if problems:
        print(f"FAIL ({len(problems)}):")
        for p in problems:
            print(f"  - {p}")
        return 1
    print("ALL PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
