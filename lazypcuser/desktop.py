"""Optional desktop-control actions under the same approval gate.

Enabled with DESKTOP_CONTROL=true in .env. Uses pyautogui (mouse/keyboard)
and pygetwindow (window management). Design rules:

- Every mutating desktop action is ALWAYS gated: the browser's trusted-domain
  fast-path never applies to the desktop, because what page the agent is on
  says nothing about what is on the user's screen.
- `desktop_close_window` is HIGH risk (possible unsaved data).
- Passwords/2FA are still typed by the human via ask_user - the agent never
  guesses credentials, on the desktop just like in the browser.
- No shell/command execution exists here, by design.

Mouse/keyboard calls run in a worker thread (asyncio.to_thread) so the event
loop never stalls, and pyautogui's failsafe is left enabled: slamming the
mouse into a screen corner aborts any action mid-flight.
"""
from __future__ import annotations

import asyncio
import base64
import ctypes
import io
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from .config import get_settings

# ------------------------------------------------------------- screen capture
_POWERSHELL_OCR = r"""
$ErrorActionPreference = 'Stop'
[void][Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType = WindowsRuntime]
[void][Windows.Media.Ocr.OcrEngine, Windows.Media.Ocr, ContentType = WindowsRuntime]
[void][Windows.Storage.StorageFile, Windows.Storage, ContentType = WindowsRuntime]
[void][Windows.Globalization.Language, Windows.Globalization, ContentType = WindowsRuntime]
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object { $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]
function Await($WinRtTask, $ResultType) {
  $asTask = $asTaskGeneric.MakeGenericMethod($ResultType)
  $netTask = $asTask.Invoke($null, @($WinRtTask))
  $netTask.Wait(-1) | Out-Null
  $netTask.Result
}
$file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($env:LAZYOCR_PATH)) ([Windows.Storage.StorageFile])
$stream = Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
$decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
$bitmap = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
if (-not $engine) { $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage([Windows.Globalization.Language]::new('en-US')) }
if (-not $engine) { Write-Output '{"error":"no OCR language available - add one in Windows Settings > Time & Language"}'; exit 0 }
$result = Await ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
$lines = @()
foreach ($line in $result.Lines) {
  $words = @()
  foreach ($w in $line.Words) {
    $r = $w.BoundingRect
    $words += @{ t = $w.Text; x = [int][Math]::Round($r.X); y = [int][Math]::Round($r.Y); w = [int][Math]::Round($r.Width); h = [int][Math]::Round($r.Height) }
  }
  $lines += @{ text = $line.Text; words = $words }
}
Write-Output (ConvertTo-Json @{ lines = $lines } -Compress -Depth 4)
"""


def _virtual_screen() -> tuple[int, int, int, int]:
    """(left, top, width, height) of the whole virtual desktop, via ctypes."""
    if not sys.platform.startswith("win"):
        raise RuntimeError(
            "Desktop control is Windows-only: screen capture, OCR and the "
            "mouse/keyboard actions all rely on Windows APIs (user32, "
            "PowerShell OCR, pyautogui). Set DESKTOP_CONTROL=false on this "
            f"platform (running on {sys.platform}) - browser tasks work fine."
        )
    user32 = ctypes.windll.user32
    if user32.GetSystemMetrics(1) <= 0:  # SM_CXSCREEN sanity check
        return 0, 0, 1920, 1080
    left = user32.GetSystemMetrics(76)    # SM_XVIRTUALSCREEN
    top = user32.GetSystemMetrics(77)     # SM_YVIRTUALSCREEN
    width = user32.GetSystemMetrics(78)   # SM_CXVIRTUALSCREEN
    height = user32.GetSystemMetrics(79)  # SM_CYVIRTUALSCREEN
    return left, top, width, height


def _capture_screen() -> tuple[bytes, int, int]:
    """PNG bytes of the whole desktop plus the screen-space origin."""
    from PIL import ImageGrab

    left, top, width, height = _virtual_screen()
    img = ImageGrab.grab(bbox=(left, top, left + width, top + height), all_screens=True)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue(), left, top


def _ps_ocr(png_path: str) -> dict:
    """Run Windows OCR over a PNG; returns {'lines': [...]} or {'error': str}."""
    env = dict(os.environ, LAZYOCR_PATH=png_path)
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", _POWERSHELL_OCR],
        capture_output=True, timeout=90, text=True, encoding="utf-8", errors="replace", env=env)
    out = (proc.stdout or "").strip()
    if not out:
        return {"error": f"OCR engine failed: {(proc.stderr or '')[:200]}"}
    try:
        # strict=False: ConvertTo-Json can emit raw control chars in OCR text
        return json.loads(out.lstrip("\ufeff"), strict=False)
    except ValueError:
        return {"error": f"OCR returned unparseable output: {out[:200]}"}


def _format_ocr(data: dict, origin_x: int, origin_y: int) -> str:
    """Turn OCR word rects into text + click-ready screen coordinates."""
    if "error" in data:
        return f"OCR unavailable: {data['error']}"
    lines = data.get("lines") or []
    if not lines:
        return "No text found on screen."
    out = ["Text found on screen. Coordinates are screen centers for desktop_click:"]
    for i, line in enumerate(lines[:200], 1):
        words = line.get("words") or []
        if not words:
            continue
        xs = [w["x"] for w in words]
        ys = [w["y"] for w in words]
        xe = [w["x"] + w["w"] for w in words]
        ye = [w["y"] + w["h"] for w in words]
        cx = origin_x + (min(xs) + max(xe)) // 2
        cy = origin_y + (min(ys) + max(ye)) // 2
        text = str(line.get("text", "")).strip()
        row = f'[{i}] click({cx},{cy}) "{text}"'
        # Short lines are usually buttons/links: give per-word centers too.
        if 1 < len(words) <= 5:
            parts = [f'"{w["t"]}"({origin_x + w["x"] + w["w"] // 2},{origin_y + w["y"] + w["h"] // 2})'
                     for w in words]
            row += " words: " + " ".join(parts)
        out.append(row)
    return "\n".join(out)


def _vl_describe(png_bytes: bytes, prompt: str) -> str:
    """Describe the screenshot with the configured small vision model."""
    import httpx
    from PIL import Image

    settings = get_settings()
    model = settings.desktop_vision_model
    if not model:
        return ""
    try:
        img = Image.open(io.BytesIO(png_bytes)).convert("RGB")
        if img.width > 1024:
            img = img.resize((1024, int(img.height * 1024 / img.width)))
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=85)
        b64 = base64.b64encode(buf.getvalue()).decode()
        last_err = ""
        for attempt in range(2):  # moondream occasionally returns an empty completion
            try:
                resp = httpx.post(
                    f"{settings.base_url.rstrip('/')}/chat/completions",
                    json={
                        "model": model,
                        "messages": [{"role": "user", "content": [
                            {"type": "text", "text": prompt},
                            {"type": "image_url",
                             "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                        ]}],
                        "max_tokens": 400,
                    },
                    timeout=180)
                resp.raise_for_status()
                text = str(resp.json()["choices"][0]["message"]["content"]).strip()
                if text:
                    return text
                last_err = "empty completion"
            except Exception as exc:
                last_err = f"{type(exc).__name__}: {exc}"
        return f"(vision describe failed: {last_err})"
    except Exception as exc:
        return f"(vision describe failed: {type(exc).__name__}: {exc})"


def _gui():
    """Lazy-import pyautogui with a helpful error if missing."""
    try:
        import pyautogui  # noqa: PLC0415
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError(
            "Desktop control needs pyautogui/pygetwindow - run "
            ".venv/Scripts/pip install -r requirements.txt"
        ) from exc
    pyautogui.FAILSAFE = True  # slam mouse into a corner to abort
    return pyautogui


def _windows():
    try:
        import pygetwindow  # noqa: PLC0415
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError(
            "Window actions need pygetwindow - run "
            ".venv/Scripts/pip install -r requirements.txt"
        ) from exc
    return pygetwindow


def _find_window(title_substring: str):
    gw = _windows()
    needle = (title_substring or "").strip().lower()
    matches = [w for w in gw.getAllWindows() if needle and needle in w.title.lower()]
    if not matches:
        raise ValueError(f"no open window title contains {title_substring!r}")
    return matches[0]


def register_desktop_actions(tools, session) -> None:
    """Register desktop_* actions into the (already gate-wrapped) Tools registry."""
    from browser_use import ActionResult

    @tools.action(
        description="Get the screen size in pixels and the current mouse position. "
                    "Read-only; call this first to plan desktop actions.",
    )
    async def desktop_screen_info() -> ActionResult:
        gui = _gui()

        def _probe():
            size = gui.size()
            pos = gui.position()
            return f"screen={size.width}x{size.height}px, mouse at ({pos.x}, {pos.y})"

        info = await asyncio.to_thread(_probe)
        return ActionResult(extracted_content=info, include_in_memory=True)

    @tools.action(
        description="Take a screenshot of the whole desktop and read it back as "
                    "text: OCR lines with ready-to-use screen coordinates for "
                    "desktop_click. Read-only; call this before clicking anything "
                    "so you aim at real on-screen text instead of guessing. "
                    "Optionally a small vision model also describes the scene.",
    )
    async def desktop_screenshot(prompt: str = "") -> ActionResult:
        def _shoot():
            png, ox, oy = _capture_screen()
            with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as fh:
                fh.write(png)
                path = fh.name
            try:
                ocr = _ps_ocr(path)
            finally:
                try:
                    Path(path).unlink()
                except OSError:
                    pass
            return png, ox, oy, ocr

        png, ox, oy, ocr = await asyncio.to_thread(_shoot)
        text = _format_ocr(ocr, ox, oy)
        vl_prompt = (prompt or "Describe what is on this screen: visible windows, "
                                 "buttons, dialogs, and anything that looks like an "
                                 "input field or a warning.").strip()
        desc = await asyncio.to_thread(_vl_describe, png, vl_prompt)
        if desc:
            text += "\n\nVision description:\n" + desc
        return ActionResult(extracted_content=text[:6000], include_in_memory=True)

    @tools.action(
        description="List titles of all open desktop windows (read-only). "
                    "Use a title with desktop_focus_window or desktop_close_window.",
    )
    async def desktop_list_windows() -> ActionResult:
        gw = _windows()

        def _titles():
            titles = [w.title for w in gw.getAllWindows() if w.title.strip()]
            return "\n".join(titles) if titles else "(no windows with titles found)"

        listing = await asyncio.to_thread(_titles)
        return ActionResult(extracted_content=listing[:2000], include_in_memory=True)

    @tools.action(
        description="Bring a desktop window to the foreground by (partial) title, "
                    "case-insensitive. The window keeps whatever state it has.",
    )
    async def desktop_focus_window(title: str) -> ActionResult:
        win = await asyncio.to_thread(_find_window, title)

        def _activate():
            try:
                win.activate()
            except Exception:
                try:
                    win.restore()
                except Exception as exc:
                    raise RuntimeError(f"could not focus window {win.title!r}") from exc
            return f"focused window: {win.title}"

        result = await asyncio.to_thread(_activate)
        return ActionResult(extracted_content=result, include_in_memory=True)

    @tools.action(
        description="Move the mouse to (x, y) on the screen and click "
                    "(button: left/right/middle, clicks: 1 or 2). Coordinates come "
                    "from desktop_screen_info and your knowledge of the layout.",
    )
    async def desktop_click(x: int, y: int, button: str = "left", clicks: int = 1) -> ActionResult:
        gui = _gui()
        button = button if button in {"left", "right", "middle"} else "left"
        clicks = max(1, min(int(clicks), 3))

        def _click():
            gui.click(int(x), int(y), button=button, clicks=clicks, duration=0.15)
            pos = gui.position()
            return f"clicked {button} x{clicks} at ({pos.x}, {pos.y})"

        result = await asyncio.to_thread(_click)
        return ActionResult(extracted_content=result, include_in_memory=True)

    @tools.action(
        description="Type text into whatever window currently has focus. For "
                    "passwords, PINs and one-time codes ALWAYS use ask_user instead "
                    "and let the human type them.",
    )
    async def desktop_type(text: str, interval: float = 0.03) -> ActionResult:
        gui = _gui()

        def _type():
            gui.write(text, interval=max(0.0, min(float(interval), 0.2)))
            return f"typed {len(text)} characters into the focused window"

        result = await asyncio.to_thread(_type)
        return ActionResult(extracted_content=result, include_in_memory=True)

    @tools.action(
        description="Press a key or key combination in the focused window, e.g. "
                    "\"enter\", \"esc\", \"ctrl+s\", \"ctrl+shift+t\". Combine "
                    "multiple keys with + for shortcuts.",
    )
    async def desktop_press(keys: str, presses: int = 1) -> ActionResult:
        gui = _gui()
        parts = [p.strip().lower() for p in (keys or "").split("+") if p.strip()]
        if not parts:
            raise ValueError("keys must look like 'enter' or 'ctrl+s'")
        presses = max(1, min(int(presses), 5))

        def _press():
            if len(parts) == 1:
                gui.press(parts[0], presses=presses)
            else:
                gui.hotkey(*parts)
            return f"pressed {'+'.join(parts)} (x{presses})"

        result = await asyncio.to_thread(_press)
        return ActionResult(extracted_content=result, include_in_memory=True)

    @tools.action(
        description="Scroll the desktop view under the mouse: positive amount "
                    "scrolls up, negative scrolls down (clicks of the wheel).",
    )
    async def desktop_scroll(amount: int = 3) -> ActionResult:
        gui = _gui()

        def _scroll():
            gui.scroll(int(amount))
            return f"scrolled {int(amount)} wheel clicks"

        result = await asyncio.to_thread(_scroll)
        return ActionResult(extracted_content=result, include_in_memory=True)

    @tools.action(
        description="Close a desktop window by (partial) title. High impact: the "
                    "human must approve this because of possible unsaved data.",
    )
    async def desktop_close_window(title: str) -> ActionResult:
        win = await asyncio.to_thread(_find_window, title)
        window_title = win.title

        def _close():
            win.close()
            return f"closed window: {window_title}"

        result = await asyncio.to_thread(_close)
        return ActionResult(extracted_content=result, include_in_memory=True)


def desktop_enabled() -> bool:
    return bool(get_settings().desktop_control)
