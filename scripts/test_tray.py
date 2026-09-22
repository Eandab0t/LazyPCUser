"""Smoke tests for the tray app pieces (no GUI interaction needed).

Run:  .venv/Scripts/python scripts/test_tray.py
"""
from __future__ import annotations

import os
import sys

os.environ.setdefault("HEADLESS", "true")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import tray_app  # noqa: E402
import ui_icon  # noqa: E402
from lazypcuser import notify  # noqa: E402


def main() -> int:
    problems: list[str] = []

    # 1. Icon draws in every state.
    for state in ("green", "amber", "red"):
        img = ui_icon.draw_icon(state)
        if img.size[0] != 64:
            problems.append(f"icon {state} wrong size {img.size}")
    print("icon states draw OK")

    # 2. Prefs round-trip (uses the real logs/ dir, tray_prefs.json).
    prefs = tray_app.load_prefs()
    prefs["test_marker"] = True
    tray_app.save_prefs(prefs)
    if not tray_app.load_prefs().get("test_marker"):
        problems.append("prefs round-trip failed")
    print("prefs round-trip OK")

    # 3. Autostart helpers behave (read-only checks; we do NOT touch the real
    #    Run key here - set_autostart(False) is a no-op when it is absent).
    before = tray_app.autostart_enabled()
    if before:
        print("autostart currently: enabled")
    else:
        if not tray_app.set_autostart(False):
            problems.append("set_autostart(False) errored on absent value")
        print("autostart currently: disabled (left untouched)")
    print("autostart helpers OK")

    # 4. Notify pub-sub delivers session events.
    got: list[tuple] = []
    fn = lambda sid, kind, payload: got.append((sid, kind, payload.get("kind")))
    notify.subscribe(fn)
    try:
        notify.fire("s1", "approval_request", {"kind": "approval_request"})
        notify.fire("s1", "step", {"kind": "step"})
        bad = lambda sid, kind, payload: 1 / 0
        notify.subscribe(bad)
        notify.fire("s1", "done", {"kind": "done"})  # bad listener must not break others
    finally:
        notify.unsubscribe(fn)
        try:
            notify.unsubscribe(bad)  # type: ignore[name-defined]
        except Exception:
            pass
    if [g[2] for g in got] != ["approval_request", "step", "done"]:
        problems.append(f"notify delivery wrong: {got}")
    print("notify pub-sub OK (broken listener isolated)")

    # 5. Toast path is safe even if plyer/powershell fail (swallowed).
    tray_app._show_toast("test title", "test message")
    print("toast dispatch OK")

    # 6. Session.emit reaches notify listeners end to end.
    import asyncio
    from lazypcuser.session import Session

    seen: list[str] = []
    fn2 = lambda sid, kind, payload: seen.append(kind)
    notify.subscribe(fn2)
    try:
        session = Session(session_id="tray-hook-test", task="hook test")

        async def emit_two():
            await session.emit("approval_request", action="click")
            await session.emit("done", result="x")

        asyncio.run(emit_two())
    finally:
        notify.unsubscribe(fn2)
    if "approval_request" not in seen or "done" not in seen:
        problems.append(f"Session.emit did not reach notify: {seen}")
    print("Session.emit -> notify OK")

    # 7. Command for the Run key points at pythonw + tray_app.py.
    cmd = tray_app._tray_command()
    if "pythonw" not in cmd.lower() or "tray_app.py" not in cmd:
        problems.append(f"run-key command looks wrong: {cmd}")
    print(f"run-key command OK: {cmd}")

    print("\n" + ("TRAY TESTS PASS" if not problems else f"TRAY TESTS FAIL: {problems}"))
    return 0 if not problems else 1


if __name__ == "__main__":
    sys.exit(main())
