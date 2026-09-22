"""LazyPCUser system-tray app for Windows.

One process, no console (run with pythonw): the FastAPI server runs in a
background thread and a pystray icon lives on the main thread. Whenever the
agent waits for an approval or asks a question, a Windows toast pops up and
the tray icon turns amber until it is resolved.

Autostart with Windows uses the per-user HKCU Run key (no admin needed) and
is enabled by default on first run; toggle it any time from the tray menu.

Attach mode: if the server is already running (e.g. you launched start.bat),
the tray joins it and polls for pending approvals instead of starting a
second server - the tooltip shows "(attached)".

Run with:
    .venv\\Scripts\\pythonw.exe tray_app.py
or just use start_tray.bat.
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
import urllib.request
import winreg
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent

# Under pythonw there is no console: sys.stdout/stderr are None, and any
# library that logs (uvicorn, browser-use) would crash on write. Route them
# into a log file instead - this also gives us a diagnostic trail.
if sys.stdout is None or sys.stderr is None:
    LOG_FILE = APP_DIR / "logs" / "tray.log"
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    sys.stdout = sys.stderr = open(LOG_FILE, "a", buffering=1, encoding="utf-8")  # noqa: SIM115

sys.path.insert(0, str(APP_DIR))

import lazypcuser  # noqa: E402  (loads .env, creates logs/ dirs)
from lazypcuser import notify  # noqa: E402

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
VALUE_NAME = "LazyPCUser"
PREFS_FILE = lazypcuser.DATA_DIR / "tray_prefs.json"
HOST = "127.0.0.1"
PORT = 8765
BASE_URL = f"http://{HOST}:{PORT}"

_state = {"attached": False, "waiting": False}
_icon = None  # pystray.Icon, set in main()


# --------------------------------------------------------------------- prefs
def load_prefs() -> dict:
    try:
        return json.loads(PREFS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_prefs(prefs: dict) -> None:
    try:
        PREFS_FILE.parent.mkdir(parents=True, exist_ok=True)
        PREFS_FILE.write_text(json.dumps(prefs, indent=2), encoding="utf-8")
    except OSError:
        pass


# ----------------------------------------------------------------- autostart
def _tray_command() -> str:
    pythonw = APP_DIR / ".venv" / "Scripts" / "pythonw.exe"
    exe = pythonw if pythonw.exists() else Path(sys.executable)
    return f'"{exe}" "{APP_DIR / "tray_app.py"}"'


def autostart_enabled() -> bool:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            winreg.QueryValueEx(key, VALUE_NAME)
        return True
    except OSError:
        return False


def set_autostart(enabled: bool) -> bool:
    try:
        if enabled:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0,
                                winreg.KEY_SET_VALUE) as key:
                winreg.SetValueEx(key, VALUE_NAME, 0, winreg.REG_SZ, _tray_command())
        else:
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0,
                                    winreg.KEY_SET_VALUE) as key:
                    winreg.DeleteValue(key, VALUE_NAME)
            except FileNotFoundError:
                pass
        prefs = load_prefs()
        prefs["autostart_requested"] = enabled
        save_prefs(prefs)
        return True
    except OSError:
        return False


def _ensure_autostart() -> None:
    """First run: enable autostart by default (it is the point of the tray)."""
    prefs = load_prefs()
    if "autostart_requested" not in prefs and not autostart_enabled():
        set_autostart(True)


# ---------------------------------------------------------------- server api
def server_is_up(timeout: float = 2.0) -> bool:
    try:
        with urllib.request.urlopen(f"{BASE_URL}/api/config", timeout=timeout) as resp:
            return resp.status == 200
    except OSError:
        return False


def active_waiting() -> bool:
    """True if any active session is waiting for the user."""
    try:
        with urllib.request.urlopen(f"{BASE_URL}/api/sessions", timeout=2.5) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        return any(s.get("status") == "waiting" for s in data.get("active", []))
    except (OSError, ValueError):
        return False


# -------------------------------------------------------------------- toasts
_POWERSHELL_AUMID = (r"{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}"
                     r"\WindowsPowerShell\v1.0\powershell.exe")


def _xml_escape(text: str) -> str:
    return (text.replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;").replace("'", "&apos;"))


def _ps_quote(text: str) -> str:
    """Escape for a PowerShell single-quoted string."""
    return text.replace("'", "''")


def _toast_xml(title: str, message: str, launch: str | None) -> str:
    """Toast XML; with `launch`, clicking the toast opens that URL."""
    launch_attr = (f' launch="{_xml_escape(launch)}" activationType="protocol"'
                   if launch else "")
    return (
        f"<toast{launch_attr}>"
        "<visual><binding template=\"ToastGeneric\">"
        f"<text>{_xml_escape(title)}</text>"
        f"<text>{_xml_escape(message)}</text>"
        "</binding></visual></toast>"
    )


def _show_toast(title: str, message: str, launch: str | None = None) -> None:
    """Fire-and-forget Windows toast. With `launch`, the toast is clickable
    and opens that URL in the default browser (WinRT protocol activation);
    plyer (not clickable) is the fallback."""

    def _worker():
        if launch:
            try:
                _toast_powershell(title, message, launch)
                return
            except Exception:
                pass
        try:
            from plyer import notification
            notification.notify(title=title[:200], message=message[:200],
                                app_name="LazyPCUser", timeout=6)
            return
        except Exception:
            pass
        if not launch:
            try:
                _toast_powershell(title, message, None)
            except Exception:
                pass

    threading.Thread(target=_worker, daemon=True).start()


def _toast_powershell(title: str, message: str, launch: str | None) -> None:
    import subprocess
    xml = _ps_quote(_toast_xml(title, message, launch))
    aumid = _ps_quote(_POWERSHELL_AUMID)
    ps = (
        "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, "
        "ContentType = WindowsRuntime] | Out-Null; "
        "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, "
        "ContentType = WindowsRuntime] | Out-Null; "
        "$xml = New-Object Windows.Data.Xml.Dom.XmlDocument; "
        f"$xml.LoadXml('{xml}'); "
        "$toast = New-Object Windows.UI.Notifications.ToastNotification $xml; "
        "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier("
        f"'{aumid}').Show($toast)"
    )
    subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                   capture_output=True, timeout=15)


# ---------------------------------------------------------------------- icon
def _set_icon_state(state: str, tooltip: str) -> None:
    if _icon is None:
        return
    try:
        from ui_icon import draw_icon
        _icon.icon = draw_icon(state)
        _icon.title = tooltip
    except Exception:
        pass


def _open_ui() -> None:
    import webbrowser
    webbrowser.open(BASE_URL)


def _toggle_autostart() -> None:
    set_autostart(not autostart_enabled())


def _quit() -> None:
    if _icon is not None:
        _icon.stop()


def build_menu():
    import pystray
    return pystray.Menu(
        pystray.MenuItem("Open LazyPCUser", lambda *_: _open_ui(), default=True),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Start with Windows",
                         lambda *_: _toggle_autostart(),
                         checked=lambda _item: autostart_enabled()),
        pystray.MenuItem("Test notification",
                         lambda *_: _show_toast(
                             "LazyPCUser",
                             "This is what an approval request looks like.")),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Quit", lambda *_: _quit()),
    )


# -------------------------------------------------------------------- events
def _oldest_waiting_url() -> str | None:
    """Deep-link URL of the longest-waiting session, if any."""
    try:
        with urllib.request.urlopen(f"{BASE_URL}/api/sessions", timeout=2.5) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        waiting = [s for s in data.get("active", []) if s.get("status") == "waiting"]
        if not waiting:
            return None
        waiting.sort(key=lambda s: s.get("created") or 0)
        return f"{BASE_URL}/?session={waiting[0]['id']}"
    except (OSError, ValueError, KeyError):
        return None


def _on_event(session_id: str, kind: str, payload: dict) -> None:
    if kind in ("approval_request", "question"):
        _state["waiting"] = True
        url = f"{BASE_URL}/?session={session_id}"
        if kind == "question":
            _show_toast("LazyPCUser has a question",
                        "The agent needs an answer - click to open it.", launch=url)
        else:
            action = payload.get("action", "action")
            risk = payload.get("risk", "")
            _show_toast("Approval needed",
                        f"The agent wants to {action}"
                        + (f" ({risk} risk)" if risk else "")
                        + " - click to review.", launch=url)
        _set_icon_state("amber", "LazyPCUser - needs your approval")
    elif kind in ("done", "cancelled", "stopped", "error"):
        _state["waiting"] = False
        _set_icon_state("green", f"LazyPCUser - idle ({BASE_URL})")


# -------------------------------------------------------------------- server
def run_server_thread() -> None:
    import uvicorn

    import lazypcuser.main as app_main
    from lazypcuser.main import app

    config = uvicorn.Config(app, host=HOST, port=PORT, log_level="warning")
    server = uvicorn.Server(config)
    # Close-on-last-tab handoff: when the app decides to shut down (SHUTDOWN_
    # WHEN_UI_CLOSES), the watcher calls this hook instead of os._exit so the
    # lifespan teardown (agent browser window closed, scheduler stopped) runs
    # properly; the daemon-thread watcher below then ends the whole tray app.
    app_main.install_shutdown_hook(lambda: setattr(server, "should_exit", True))
    threading.Thread(target=server.run, name="lazypcuser-server",
                     daemon=True).start()
    threading.Thread(target=_exit_when_server_ends, name="lazypcuser-server-watch",
                     daemon=True).start()


def _exit_when_server_ends() -> None:
    """When the hosted uvicorn thread finishes, end the whole tray process:
    with SHUTDOWN_WHEN_UI_CLOSES the server deciding to stop must also take
    the icon down, and a crashed server thread must never leave a zombie
    tray icon pointing at a dead port. Uses os._exit: the pystray message
    loop runs on the non-main thread here and is not reliably stoppable."""
    while True:
        for t in threading.enumerate():
            if t.name == "lazypcuser-server" and not t.is_alive():
                _show_toast("LazyPCUser closed",
                            "The web UI closed, so the local AI shut down with it.")
                time.sleep(0.5)
                os._exit(0)
        time.sleep(1.0)



def poll_attached(icon) -> None:
    """Attached mode: poll for waiting sessions (no event hook across processes).
    Also follows the host into exit: if the server process goes away (closed
    from the browser via SHUTDOWN_WHEN_UI_CLOSES, or killed), an attached
    tray must not linger as a zombie icon pointing at a dead port."""
    last: bool | None = None
    down_streak = 0
    while True:
        if server_is_up(2.0):
            down_streak = 0
        else:
            down_streak += 1
            if down_streak >= 3:  # ~6s of consecutive failures, not a blip
                _show_toast("LazyPCUser closed",
                            "The web UI closed, so the local AI shut down with it.")
                time.sleep(0.5)
                os._exit(0)
        url = _oldest_waiting_url()
        waiting = url is not None
        if waiting != last:
            if waiting:
                _show_toast("LazyPCUser needs you",
                            "An action is waiting for your approval - click to review.",
                            launch=url)
            _set_icon_state("amber" if waiting else "green",
                            "LazyPCUser - needs your approval (attached)"
                            if waiting else "LazyPCUser - idle (attached)")
            last = waiting
        time.sleep(2)


# ---------------------------------------------------------------------- main
def main() -> int:
    global _icon

    import pystray
    from ui_icon import draw_icon

    _state["attached"] = server_is_up(1.5)
    if not _state["attached"]:
        run_server_thread()
        for _ in range(60):
            if server_is_up(1.0):
                break
            time.sleep(0.5)
        else:
            print("LazyPCUser server failed to start", file=sys.stderr)
            return 1
        notify.subscribe(_on_event)

    _ensure_autostart()

    waiting = _state["attached"] and active_waiting()
    _state["waiting"] = waiting
    tooltip = ("needs approval" if waiting else "idle") + f" ({BASE_URL})"
    if _state["attached"]:
        tooltip += " (attached)"
    _icon = pystray.Icon("LazyPCUser", icon=draw_icon("amber" if waiting else "green"),
                         title=f"LazyPCUser - {tooltip}", menu=build_menu())

    if _state["attached"]:
        threading.Thread(target=poll_attached, args=(_icon,), daemon=True).start()

    _show_toast("LazyPCUser is running",
                "Open it from the tray icon. Approval requests will pop up here.")
    _icon.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
