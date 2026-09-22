"""Create real Windows shortcuts for LazyPCUser (desktop + Start Menu).

Each shortcut launches the tray app (tray_app.py) with pythonw: no console
window, server boots in its background thread, the UI opens at
http://127.0.0.1:8765, and toasts pop when the agent waits for approval.
The icon is drawn once from ui_icon.draw_icon() and cached in logs/.

Usage:
    .venv/Scripts/python scripts/make_shortcut.py            # create both
    .venv/Scripts/python scripts/make_shortcut.py --remove   # remove both
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PYTHONW = ROOT / ".venv" / "Scripts" / "pythonw.exe"
ICON = ROOT / "logs" / "LazyPCUser.ico"
DESKTOP = Path.home() / "Desktop" / "LazyPCUser.lnk"
START_MENU = (Path.home() / "AppData" / "Roaming" / "Microsoft"
              / "Windows" / "Start Menu" / "Programs" / "LazyPCUser.lnk")


def ensure_icon() -> bool:
    """Render the tray icon to a real .ico once (PIL, no image assets)."""
    try:
        if ICON.exists():
            return True
        sys.path.insert(0, str(ROOT))
        from ui_icon import draw_icon

        img = draw_icon("green", size=64)
        ICON.parent.mkdir(parents=True, exist_ok=True)
        img.save(ICON, format="ICO", sizes=[(16, 16), (32, 32), (48, 48), (64, 64)])
        return True
    except Exception as exc:  # icon is cosmetic; never block the shortcut
        print(f"  (icon generation skipped: {exc})")
        return False


def make_shortcut(path: Path) -> bool:
    import win32com.client

    shell = win32com.client.Dispatch("WScript.Shell")
    shortcut = shell.CreateShortCut(str(path))
    shortcut.TargetPath = str(PYTHONW)
    shortcut.Arguments = f'"{ROOT / "tray_app.py"}"'
    shortcut.WorkingDirectory = str(ROOT)
    if ICON.exists():
        shortcut.IconLocation = str(ICON)
    shortcut.Description = "LazyPCUser - local, human-supervised browser agent"
    shortcut.WindowStyle = 1
    shortcut.Save()
    return path.exists()


def main() -> int:
    if "--remove" in sys.argv:
        removed = []
        for path in (DESKTOP, START_MENU):
            if path.exists():
                path.unlink()
                removed.append(str(path))
        print("Removed:\n  " + "\n  ".join(removed) if removed else "Nothing to remove.")
        return 0

    if not PYTHONW.exists():
        print("pythonw.exe not found - run start.bat once so the venv exists:\n"
              f"  expected: {PYTHONW}")
        return 1

    ensure_icon()
    made, failed = [], []
    for path in (DESKTOP, START_MENU):
        try:
            (made if make_shortcut(path) else failed).append(str(path))
        except Exception as exc:
            failed.append(f"{path}  ({exc})")
    if made:
        print("Created:\n  " + "\n  ".join(made))
    if failed:
        print("FAILED:\n  " + "\n  ".join(failed))
        return 1
    print("\nDouble-click either to launch: server + tray icon + web UI.")
    print("(If the app is already running, the tray attaches to it instead of starting a second one.)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
