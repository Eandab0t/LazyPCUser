"""Headless UI smoke test: real server + mock LLM + a real browser driving the UI.

Run:  .venv/Scripts/python scripts/test_ui_smoke.py

Needs the `playwright` package (test-only dep; the app itself never imports it)
and a system Edge/Chromium - it launches with channel="msedge" so no browser
download is required.

What it asserts (Phase-1 UI contract, the parts Phases 3-5 will rebuild on):
  1. Boot: pills hydrate and the ONE global EventSource is connected; theme
     starts dark (headless default), toggling flips the token set, persists
     in localStorage, and reload restores it (FOUC-free bootstrap).
  2. A task started through the form reaches its ask_user gate as a QUESTION
     card: Reply textarea + Send reply visible, Approve/Deny hidden.
  3. Keyboard: R focuses the reply box; Enter in it sends.
  4. The Send reply BUTTON actually posts (the reply text must reach the run
     log), and the follow-up done gate renders as an ACTION card (the inverse
     button visibility).
  5. A approves the done gate through the keyboard; the session completes and
     the live feed received the streamed events.
  6. Deep link: /?session=<id> opens that session (tray-toast shape) and
     cleans the query string.
"""
from __future__ import annotations

import io
import os
import sys

# Force UTF-8 stdio BEFORE any output: check labels contain glyphs (e.g. the
# palette's ⌘K) that crash print() on Windows cp1252 consoles otherwise.
if sys.stdout.encoding and sys.stdout.encoding.lower() not in ("utf-8", "utf8"):
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")

import threading
import time
import json

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

OLLAMA_BASE_URL = None  # chosen at runtime: the mock binds an EPHEMERAL port
os.environ["OLLAMA_MODEL"] = "mock"
os.environ["OLLAMA_API_KEY"] = "ollama"
os.environ["HEADLESS"] = "true"
os.environ["HOST"] = "127.0.0.1"
os.environ["PORT"] = "8124"
os.environ["GATE_MODE"] = "supervised"  # asserts approval cards; the live .env may say auto
os.environ["BROWSER_PROFILE_DIR"] = os.path.join(ROOT, "logs", "ui_test_profile")

sys.path.insert(0, ROOT)

BASE = "http://127.0.0.1:8124"
_PROBLEMS: list[str] = []


def _check(cond: bool, what: str) -> None:
    print(("  ok: " if cond else "  FAIL: ") + what)
    if not cond:
        _PROBLEMS.append(what)


def _kill_leftover_profile_browsers() -> None:
    """Same scoped janitor as e2e_test.py, pointed at THIS test's profile dir."""
    import psutil

    profile = os.path.normcase(os.path.normpath(os.environ["BROWSER_PROFILE_DIR"]))
    exe_names = {"chrome.exe", "msedge.exe", "chromium.exe", "brave.exe",
                 "opera.exe", "vivaldi.exe", "chrome", "msedge"}
    me = os.getpid()
    killed = 0
    for proc in psutil.process_iter(["pid", "name", "cmdline"]):
        try:
            if proc.info["pid"] == me:
                continue
            if (proc.info["name"] or "").lower() not in exe_names:
                continue
            for arg in (proc.info["cmdline"] or []):
                if arg.lower().startswith("--user-data-dir="):
                    val = os.path.normcase(os.path.normpath(
                        arg.split("=", 1)[1].strip().strip('"')))
                    if val == profile:
                        proc.kill()
                        killed += 1
                    break
        except Exception:
            continue
    if killed:
        print(f"(killed {killed} leftover browser process(es) holding the ui-test profile)")
        time.sleep(1.5)


def _wait_http(client, path: str, timeout: float = 30) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if client.get(f"{BASE}{path}").status_code == 200:
                return
        except Exception:
            time.sleep(0.3)
    raise RuntimeError(f"server never served {path}")


def _wait_session(client, sid: str, predicate, timeout: float, what: str) -> dict:
    deadline = time.time() + timeout
    snap: dict = {}
    while time.time() < deadline:
        snap = client.get(f"{BASE}/api/sessions/{sid}").json()
        if predicate(snap):
            return snap
        time.sleep(0.4)
    raise TimeoutError(f"timed out waiting for {what}; last status={snap.get('status')}")


def main() -> int:
    # Sandbox ALL app data (history, queue, chips, pool events, run logs) into
    # a temp dir BEFORE lazypcuser.main is imported - unlike e2e_test.py, this
    # test shares nothing with the real logs/ directory.
    import pathlib
    import shutil
    import tempfile
    import lazypcuser
    tmp_logs = pathlib.Path(tempfile.mkdtemp(prefix="lpu-ui-smoke-"))
    lazypcuser.DATA_DIR = tmp_logs
    lazypcuser.HISTORY_FILE = tmp_logs / "session_history.json"
    lazypcuser.LOG_DIR = tmp_logs / "runs"
    (tmp_logs / "runs").mkdir(parents=True, exist_ok=True)  # real layout: __init__ creates it
    import atexit
    atexit.register(lambda: shutil.rmtree(tmp_logs, ignore_errors=True))

    # Sandbox the Settings page's .env target too: saves from the UI must
    # never touch the real project .env.
    from lazypcuser import envfile
    env_dir = tmp_logs / "env"
    env_dir.mkdir(exist_ok=True)
    ENV_SANDBOX = env_dir / ".env"
    # The explicit (empty) BROWSER_PROFILE_DIR key matters: /api/profile
    # falls back to the process env only when the key is ABSENT from .env,
    # and this test sets BROWSER_PROFILE_DIR in os.environ for its own
    # browser pool (line ~40). Without the key, that leftover value leaks
    # into the profile card and 1h's waits resolve against stale state.
    ENV_SANDBOX.write_text("MAX_STEPS=40\nBROWSER_PROFILE_DIR=\n", encoding="utf-8")
    envfile.env_path = lambda: ENV_SANDBOX

    _kill_leftover_profile_browsers()

    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import mock_llm

    # Ephemeral-port mock (see mock_llm.start_mock_thread): a fixed port made
    # parallel suites trade requests and flake the scripted gate order.
    mock_url, _mock_server = mock_llm.start_mock_thread()
    os.environ["OLLAMA_BASE_URL"] = mock_url

    import httpx
    import uvicorn
    from lazypcuser.main import app

    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=8124,
                                           log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()

    with httpx.Client(timeout=20) as client:
        _wait_http(client, "/api/config")

        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="msedge", headless=True)
            page = browser.new_page(viewport={"width": 1280, "height": 900})
            errors: list[str] = []
            page.on("pageerror", lambda e: errors.append(str(e)))

            # ---------------------------------------------------- 1. boot
            print("\n=== 1. boot: pills hydrate, one global SSE, no theme yet ===")
            page.goto(BASE + "/", wait_until="domcontentloaded")
            page.wait_for_function(
                "document.getElementById('modelPill').textContent !== 'loading…'",
                timeout=15000)
            _check(True, "model pill hydrated from /api/config + ollama status")
            _check(page.evaluate("!!document.getElementById('poolPill')"),
                   "pool pill present in the header")
            _check(page.evaluate("state.bus && state.bus.readyState <= 1"),
                   "the single global EventSource is connected")
            _check(page.evaluate("document.documentElement.dataset.theme") == "light",
                   "headless boot is light (Chromium default prefers-color-scheme)")

            # ------------------------------------------- 1b. theme machinery
            # Headless Chromium defaults to prefers-color-scheme: LIGHT, so a
            # first visit (empty localStorage) must boot light via the OS
            # fallback - which is exactly what we assert first.
            print("\n=== 1b. theme: OS fallback, toggle, persist, restore ===")
            page.evaluate("localStorage.removeItem('lpu_theme')")
            page.reload(wait_until="domcontentloaded")
            _check(page.evaluate("document.documentElement.dataset.theme") == "light",
                   "first visit: prefers-color-scheme: light boots light (OS fallback)")
            _check(page.evaluate(
                "getComputedStyle(document.body).backgroundColor")
                in ("rgb(245, 246, 248)", "rgb(245,246,248)"),
                "light token set is applied (body bg #f5f6f8)")
            page.click("#themeBtn")
            _check(page.evaluate("document.documentElement.dataset.theme === undefined"),
                   "toggle to dark: no data-theme attribute (absence = dark)")
            _check(page.evaluate(
                "getComputedStyle(document.body).backgroundColor")
                in ("rgb(16, 19, 24)", "rgb(16,19,24)"),
                "dark token set is applied (body bg #101318)")
            _check(page.evaluate("localStorage.getItem('lpu_theme')") == "dark",
                   "choice persisted in localStorage")
            _check(page.evaluate("document.getElementById('themeBtn').textContent") == "\u263e",
                   "glyph shows moon while dark")
            page.reload(wait_until="domcontentloaded")
            _check(page.evaluate("document.documentElement.dataset.theme === undefined"),
                   "reload restores saved dark (FOUC-free bootstrap ran)")
            _check(page.evaluate(
                "getComputedStyle(document.body).backgroundColor")
                in (                "rgb(16, 19, 24)", "rgb(16,19,24)"),
                "dark tokens live after reload")
            page.click("#themeBtn")
            _check(page.evaluate("localStorage.getItem('lpu_theme')") == "light",
                   "toggle to light persists light")
            _check(page.evaluate("document.getElementById('themeBtn').textContent") == "\u2600",
                   "glyph shows sun while light")
            page.reload(wait_until="domcontentloaded")
            _check(page.evaluate("document.documentElement.dataset.theme") == "light",
                   "reload restores saved light (FOUC-free bootstrap ran)")
            _check(page.evaluate(
                "getComputedStyle(document.body).backgroundColor")
                in (                "rgb(245, 246, 248)", "rgb(245,246,248)"),
                "light tokens live after reload")
            page.click("#themeBtn")  # back to dark for the remaining scenarios
            _check(page.evaluate("document.documentElement.dataset.theme === undefined"),
                   "back to dark for the remaining scenarios")

            # --------------------------------- 1c. shell: router + views
            print("\n=== 1c. shell: nav routes, deep links, settings fill ===")
            _check(page.evaluate("!!document.querySelector('#nav a[data-view=\"tasks\"]')")
                   and page.evaluate("document.querySelectorAll('.view').length") == 6,
                   "nav + six routed views present")
            page.click("#nav a[data-view='history']")
            page.wait_for_function(
                "!document.getElementById('view-history').classList.contains('hidden')",
                timeout=5000)  # anchor clicks fire hashchange asynchronously
            _check(page.evaluate("location.hash") == "#/history",
                   "clicking History shows the history view")
            page.click("#nav a[data-view='settings']")
            page.wait_for_function(
                "document.querySelectorAll('#settingsTable tbody tr').length >= 5",
                timeout=10000)
            _check(True, "settings view fills from /api/config + /api/health")
            page.evaluate("routeTo('tasks', { session: 'x-does-not-exist' })")
            _check(page.evaluate("location.hash") == "#/tasks"
                   and page.evaluate("!document.getElementById('view-tasks').classList.contains('hidden')"),
                   "deep link #/tasks?session= opens Tasks and cleans the query")
            page.click("#nav a[data-view='help']")
            _check(page.evaluate(
                "document.getElementById('view-help').textContent.includes('Keyboard shortcuts')"),
                   "help view documents the shortcuts")

            # --------------------------------- 1c'. success stats render
            # Regression: the card ships OPEN, so it never fires a toggle
            # event - without a boot fill it sat on "Loading…" forever.
            print("\n=== 1c'. success-by-site renders without a toggle ===")
            page.click("#nav a[data-view='history']")
            page.wait_for_function(
                "document.getElementById('statsBox').open && "
                "document.getElementById('statsBody').textContent"
                ".includes('finished runs')", timeout=10000)
            _check(True, "born-open stats card fills itself on first visit")
            _check(page.evaluate(
                "document.querySelectorAll('#statsBody .stats-table tr').length >= 2"
                " || document.getElementById('statsBody').textContent"
                ".includes('No finished runs yet')"),
                "stats table (or empty state) rendered in place of Loading…")

            # ------------------- 1c''. header must never overflow the viewport
            print("\n=== 1c''. header: no horizontal overflow at narrow widths ===")
            for w in (360, 700, 1000):
                page.set_viewport_size({"width": w, "height": 800})
                page.wait_for_timeout(150)
                overflow = page.evaluate(
                    "document.documentElement.scrollWidth - "
                    "document.documentElement.clientWidth")
                _check(overflow <= 1,
                       f"no horizontal scroll at {w}px (overflow={overflow}px)")
            page.set_viewport_size({"width": 1280, "height": 900})

            # ------------------------- 1d. command palette (Ctrl/Cmd+K)
            print("\n=== 1d. command palette: open, filter, run, shortcuts ===")
            page.keyboard.press("Control+k")
            _check(page.evaluate("!document.getElementById('palette').classList.contains('hidden')")
                   and page.evaluate("document.activeElement && document.activeElement.id") == "paletteInput",
                   "Ctrl+K opens the palette focused on its input")
            page.keyboard.press("Escape")
            _check(page.evaluate("document.getElementById('palette').classList.contains('hidden')"),
                   "Escape closes the palette")
            page.keyboard.press("Control+k")
            page.fill("#paletteInput", "queue")
            _check(page.evaluate("pal.items.length >= 1 && pal.items[0].label.includes('Queue')"),
                   "filtering to 'queue' surfaces the Queue command")
            page.keyboard.press("Enter")
            _check(page.evaluate("document.getElementById('palette').classList.contains('hidden')")
                   and page.evaluate("location.hash") == "#/queue"
                   and page.evaluate("!document.getElementById('view-queue').classList.contains('hidden')"),
                   "running the command navigates to Queue and closes the palette")
            page.keyboard.press("Control+k")
            page.fill("#paletteInput", "theme")
            page.keyboard.press("Enter")
            _check(page.evaluate("document.documentElement.dataset.theme") == "light",
                   "palette Toggle-theme switches dark -> light")
            page.keyboard.press("Control+k")
            page.fill("#paletteInput", "theme")
            page.keyboard.press("Enter")
            _check(page.evaluate("document.documentElement.dataset.theme === undefined"),
                   "palette Toggle-theme switches light -> dark (and stays)")
            page.keyboard.press("Control+k")
            page.fill("#paletteInput", "retry")
            page.keyboard.press("Enter")
            page.wait_for_timeout(600)  # toast for 'nothing to retry' may be gone fast
            _check(page.evaluate("pal.open === false"),
                   "Retry failed runs safely (empty queue -> no-op toast)")
            _check(page.evaluate(
                "typeof retryAllFailed === 'function' && typeof routeTo === 'function'"),
                   "palette actions wired (retry + navigation present)")
            _check(page.evaluate("!!document.getElementById('paletteBtn')"),
                   "header shows the palette (⌘K) button")

            # ------------------- 1e. queue power features (Phase 6)
            print("\n=== 1e. queue: pause, batch paste, drag reorder ===")
            page.click("#nav a[data-view='queue']")
            page.wait_for_selector("#view-queue:not(.hidden)")
            # Pause first: nothing the queue holds may ever start here.
            page.click("#queuePause")
            page.wait_for_function(
                "!document.getElementById('queuePausedTag').classList.contains('hidden')")
            _check(page.evaluate("document.getElementById('queuePause').textContent") == "Resume",
                   "Pause toggles the button to Resume and shows the paused tag")
            page.click("#queueBatch")
            page.fill("#batchText",
                      "Smoke batch A: go to example.com.\n"
                      "Smoke batch B: go to example.com.\n"
                      "Smoke batch C: go to example.com.")
            page.click("#batchSubmit")
            page.wait_for_function(
                "document.querySelectorAll('#queueList .session-link').length === 3",
                timeout=10000)
            _check(True, "batch paste queued 3 tasks (one per line)")
            page.wait_for_timeout(1500)
            q = client.get(f"{BASE}/api/queue").json()
            _check(q["paused"] is True
                   and all(it["status"] == "queued" for it in q["items"]),
                   "paused worker kept every batched item queued")
            # Drag C (row 3) before A (row 1): synthetic DragEvents, the way
            # headless tests drive HTML5 drag & drop.
            moved = page.evaluate("""() => {
              const rows = [...document.querySelectorAll('#queueList .session-link')];
              const dt = new DataTransfer();
              rows[2].dispatchEvent(new DragEvent('dragstart', {dataTransfer: dt, bubbles: true}));
              rows[0].dispatchEvent(new DragEvent('dragover', {dataTransfer: dt, bubbles: true, cancelable: true}));
              rows[0].dispatchEvent(new DragEvent('drop', {dataTransfer: dt, bubbles: true}));
              rows[2].dispatchEvent(new DragEvent('dragend', {dataTransfer: dt, bubbles: true}));
              return [...document.querySelectorAll('#queueList .session-link')]
                .map((r) => r.querySelector('.task').textContent);
            }""")
            _check(bool(moved) and moved[0].startswith("Smoke batch C"),
                   "drag moved C to the front (local reorder)")
            page.wait_for_timeout(500)
            q2 = client.get(f"{BASE}/api/queue").json()
            order = [it["task"] for it in q2["items"]]
            _check(bool(order) and order[0].startswith("Smoke batch C"),
                   "reorder persisted server-side")
            # Inline edit: double-click opens an input on a queued row; Enter
            # saves via POST /api/queue/{id}/update and the row re-renders.
            page.dblclick("#queueList .session-link:nth-child(1) .task")
            page.wait_for_selector("#queueList .q-edit", timeout=5000)
            _check(page.evaluate(
                "document.activeElement && document.activeElement.className") == "q-edit",
                "double-click opens an inline editor, focused")
            page.fill("#queueList .q-edit", "Smoke batch A2 (edited): go to example.com.")
            page.keyboard.press("Enter")
            page.wait_for_function(
                "!document.querySelector('#queueList .q-edit') && "
                "[...document.querySelectorAll('#queueList .task')]"
                ".some(t => t.textContent.includes('Smoke batch A2'))",
                timeout=8000)
            _check(True, "Enter saves the edit and the row re-renders")
            qe = client.get(f"{BASE}/api/queue").json()["items"]
            _check(qe[0]["task"].startswith("Smoke batch A2"),
                   "edit persisted server-side")
            # Escape cancels: text unchanged on the second row.
            page.dblclick("#queueList .session-link:nth-child(2) .task")
            page.wait_for_selector("#queueList .q-edit", timeout=5000)
            page.fill("#queueList .q-edit", "SHOULD NOT SAVE")
            page.keyboard.press("Escape")
            page.wait_for_function(
                "!document.querySelector('#queueList .q-edit')", timeout=5000)
            qe2 = client.get(f"{BASE}/api/queue").json()["items"]
            _check(qe2[1]["task"].startswith("Smoke batch A"),
                   "Escape cancels the edit without saving")
            # Leave a clean slate: clear the queued rows, resume the worker.
            page.evaluate("fetch('/api/queue/clear', {method: 'POST'})")
            page.click("#queuePause")
            page.wait_for_function(
                "document.getElementById('queuePausedTag').classList.contains('hidden')")
            q3 = client.get(f"{BASE}/api/queue").json()
            _check(q3["paused"] is False
                   and not any(it["status"] == "queued" for it in q3["items"]),
                   "cleanup: resumed with an empty queue (nothing ran)")

            # ------------------------- 1f. settings: .env editor (Phase 5)
            print("\n=== 1f. settings: grouped form, validation, save, banner ===")
            page.click("#nav a[data-view='settings']")
            page.wait_for_function(
                "document.querySelectorAll('#envForm details').length >= 5",
                timeout=10000)
            _check(page.evaluate(
                "document.querySelectorAll('#envForm .env-key').length") >= 15,
                "env form renders grouped editable keys")
            _check(page.evaluate("!!document.querySelector('#envForm .risky-chip')"),
                   "risky keys carry a visible risky chip")
            _check(page.evaluate(
                "document.querySelectorAll('#envForm input[type=checkbox]').length") >= 3,
                "boolean keys render as switches")
            # Invalid int: client-side per-key error, no request, no banner.
            # The double settings-load race is fixed server-side (a newer
            # load supersedes an older one's render), so the form is stable;
            # retry once in case a refresh still lands mid-typing.
            page.evaluate(
                "document.getElementById('envkey-PORT').value = '70000'; markEnvDirty()")
            page.click("#envSave")
            page.wait_for_timeout(400)
            err_state = page.evaluate("""(() => {
              const el = document.querySelector('#envForm .env-key[data-key="PORT"] .env-err');
              return el ? (el.style.display + '|' + el.textContent) : 'missing';
            })()""")
            if not err_state.startswith("block"):
                page.evaluate(
                    "document.getElementById('envkey-PORT').value = '70000'; markEnvDirty()")
                page.click("#envSave")
                page.wait_for_timeout(600)
                err_state = page.evaluate("""(() => {
                  const el = document.querySelector('#envForm .env-key[data-key="PORT"] .env-err');
                  return el ? (el.style.display + '|' + el.textContent) : 'missing';
                })()""")
            _check(err_state.startswith("block"),
                   f"invalid PORT shows a per-key error (got {err_state!r})")
            _check(page.evaluate(
                "document.getElementById('restartBanner').style.display") == "none",
                "rejected save shows no restart banner")
            # Valid save: banner + backup note + server-side .env actually changed.
            page.evaluate("document.getElementById('envkey-PORT').value = '8765'")
            page.evaluate("document.getElementById('envkey-MAX_STEPS').value = '44'")
            page.click("#envSave")
            page.wait_for_function(
                "document.getElementById('restartBanner').style.display !== 'none'",
                timeout=8000)
            _check(True, "valid save shows the restart-required banner")
            # The note lands after saveEnv's form refresh resolves - wait for it.
            page.wait_for_function(
                "document.getElementById('envSaveStatus').textContent"
                ".toLowerCase().includes('backup')", timeout=8000)
            _check(True, "save reports the backup file")
            _check("MAX_STEPS=44" in ENV_SANDBOX.read_text(encoding="utf-8"),
                   "save wrote the sandboxed .env (never the real one)")
            diffs = client.get(f"{BASE}/api/env/diff").json()["diffs"]
            _check(any(d["key"] == "MAX_STEPS" and d["in_env"] == "44" for d in diffs),
                   "restart-diff endpoint reflects the saved .env")
            # S shortcut saves pending changes.
            page.evaluate("document.getElementById('envkey-MAX_STEPS').value = '45'")
            page.evaluate("markEnvDirty()")
            page.evaluate("document.activeElement && document.activeElement.blur()")
            page.keyboard.press("s")
            page.wait_for_function(
                "document.getElementById('envkey-MAX_STEPS') && "
                "document.getElementById('envkey-MAX_STEPS').value === '45'",
                timeout=8000)
            _check(True, "S shortcut saves pending .env changes")
            page.click("#envDismissRestart")
            _check(page.evaluate(
                "document.getElementById('restartBanner').style.display") == "none",
                "restart banner is dismissible")

            # ------------------- 1g. model manager: list, pull, pick (Phase 5)
            print("\n=== 1g. model manager: ollama status, pull progress, pick ===")
            page.wait_for_function(
                "mm.loaded === true", timeout=10000)
            _check(page.evaluate("mm.ok === true && mm.models.includes('mock:latest')"),
                   "model list renders from Ollama (/api/tags via mock)")
            _check(page.evaluate(
                "[...document.querySelectorAll('#mmList .mm-row')].length >= 1"),
                "one row per pulled model with Use/active chips")
            # Pull a new model: progress events stream over the global bus.
            page.fill("#mmPullInput", "smoke:1b")
            page.click("#mmPullBtn")
            page.wait_for_function(
                "[...document.querySelectorAll('#mmList .mm-name')]"
                ".some(el => el.textContent === 'smoke:1b')",
                timeout=15000)  # pull -> success -> list refresh
            _check(True, "pull completes and the model appears in the list")
            _check(page.evaluate(
                "document.getElementById('mmBarFill').style.width") == "100%",
                "progress bar reached 100% (bus events drove it)")
            # Pick it: applied live, persisted to the sandboxed .env.
            page.evaluate("pickModel('smoke:1b')")
            page.wait_for_function(
                "mm.active === 'smoke:1b'", timeout=8000)
            _check(page.evaluate(
                "[...document.querySelectorAll('#mmList .mm-active-chip')]"
                ".some(el => el.closest('.mm-row').querySelector('.mm-name')"
                ".textContent === 'smoke:1b')"),
                "picked model carries the active chip")
            cfg = client.get(f"{BASE}/api/config").json()
            _check(cfg["model"] == "smoke:1b", "picked model is live in /api/config")
            _check("OLLAMA_MODEL=smoke:1b" in ENV_SANDBOX.read_text(encoding="utf-8"),
                   "pick persisted to the sandboxed .env (never the real one)")
            # Vision readiness: moondream:latest ships in the mock's tag list;
            # it gets a chip and one-click vision buttons, plain models don't.
            page.wait_for_function(
                "mm.vision.includes('moondream:latest')", timeout=8000)
            _check(page.evaluate(
                "[...document.querySelectorAll('#mmList .mm-row')]"
                ".some(r => r.querySelector('.mm-name').textContent"
                " === 'moondream:latest'"
                " && r.querySelector('.mm-vision-chip'))"),
                "vision-capable model carries a vision chip")
            _check(page.evaluate(
                "[...document.querySelectorAll('#mmList .mm-row')]"
                ".some(r => r.querySelector('.mm-name').textContent"
                " === 'smoke:1b' && !r.querySelector('.mm-vision-chip'))"),
                "plain model carries no vision chip")
            # One-click: turn page vision on (applies live, no restart).
            page.evaluate("setVision('moondream:latest', 'agent', true)")
            page.wait_for_function("mm.useVision === true", timeout=8000)
            cfg2 = client.get(f"{BASE}/api/config").json()
            _check(cfg2["use_vision"] is True, "USE_VISION live after one click")
            _check("USE_VISION=true" in ENV_SANDBOX.read_text(encoding="utf-8"),
                   "USE_VISION persisted to the sandboxed .env")
            # Desktop vision one-click + both buttons show the on state.
            page.evaluate("setVision('moondream:latest', 'desktop', true)")
            page.wait_for_function(
                "mm.desktopVision === 'moondream:latest'", timeout=8000)
            _check(page.evaluate(
                "(() => { const rows = [...document.querySelectorAll('#mmList .mm-row')]" 
                ".filter(r => r.querySelector('.mm-name') && r.querySelector('.mm-name').textContent === 'moondream:latest'); "
                "const btns = rows.flatMap(r => [...r.querySelectorAll('button')].map(b => b.textContent)); "
                "return btns.some(t => t.includes('page vision') && t.charAt(0) === '\u2713') " 
                "&& btns.some(t => t.includes('desktop vision') && t.charAt(0) === '\u2713'); })()"),
                "vision buttons show the on state (checkmark) after enabling")
            cfg3 = client.get(f"{BASE}/api/config").json()
            _check(cfg3["desktop_vision_model"] == "moondream:latest",
                   "DESKTOP_VISION_MODEL live after one click")
            # Restore: vision off (agent + desktop) so later scenarios are unaffected.
            page.evaluate("setVision('moondream:latest', 'agent', false)")
            page.evaluate("setVision('moondream:latest', 'desktop', false)")
            page.wait_for_function("mm.useVision === false && mm.desktopVision === ''",
                                   timeout=8000)
            # Restore the default mock model for any later scenarios.
            page.evaluate("pickModel('mock:latest')")
            page.wait_for_function("mm.active === 'mock:latest'", timeout=8000)
            # Restore USE_VISION off last (its persistence is what 1f's checks
            # key on); disabling agent vision also flips the mm buttons back.
            page.evaluate("setVision('moondream:latest', 'agent', false)")
            page.wait_for_function("mm.useVision === false", timeout=8000)

            # ------------------- 1h. profile manager: enable + wipe (Phase 5)
            print("\n=== 1h. profile manager: enable, status, wipe confirm ===")
            # The model card's progress bar hides on a timer and shifts every
            # button below it - wait it out or clicks land on the wrong spot.
            # Two polls ~1.1s apart must BOTH report hidden (the hide lands on
            # a 4s setTimeout; a single poll can win the race mid-shift).
            page.wait_for_function(
                "(() => { const el = document.getElementById('mmProgress'); "
                "const now = el.classList.contains('hidden'); "
                "return new Promise(res => setTimeout(() => "
                "res(now && el.classList.contains('hidden')), 1100)); })()",
                timeout=15000)
            page.wait_for_function(
                "document.getElementById('pfStatus')"
                ".textContent.indexOf('Loading') === -1", timeout=8000)
            pf_dir = env_dir / "pf"
            page.fill("#pfPathInput", str(pf_dir))
            page.click("#pfCreateBtn")
            page.wait_for_function("pf.configured === true && pf.exists === true",
                                   timeout=8000)
            _check(pf_dir.is_dir(), "Enable created the profile folder")
            _check("BROWSER_PROFILE_DIR=" in ENV_SANDBOX.read_text(encoding="utf-8"),
                   "Enable persisted to the sandboxed .env (never the real one)")
            _check(page.evaluate(
                "document.getElementById('restartBanner').style.display") != "none",
                "restart banner shown after enabling a profile")
            _check(str(pf_dir) in page.evaluate(
                "document.getElementById('pfStatus').textContent"),
                "status line shows the profile path")
            page.click("#envDismissRestart")
            page.wait_for_function(
                "document.getElementById('restartBanner').style.display === 'none'",
                timeout=8000)
            # Wipe: first click only arms the button - nothing deleted yet.
            page.click("#pfWipeBtn")
            _check(page.evaluate(
                "document.getElementById('pfWipeBtn').classList.contains('arm')"),
                "delete arms on the first click")
            _check(pf_dir.exists(), "armed click deleted nothing")
            # Second click within the arm window confirms.
            page.click("#pfWipeBtn")
            page.wait_for_function("pf.configured === false", timeout=8000)
            _check(not pf_dir.exists(),
                   "confirmed wipe deleted the folder")
            _check("BROWSER_PROFILE_DIR=\n" in ENV_SANDBOX.read_text(encoding="utf-8"),
                   "wipe unset BROWSER_PROFILE_DIR in the sandboxed .env")

            # --------------------------------------- 2. form start -> question card
            print("\n=== 2. task via form -> question card shape ===")
            page.click("#nav a[data-view='tasks']")  # 1c ended on Help
            page.fill("#taskInput",
                      "Scenario 9: go to example.com and extract the main heading.")
            page.press("#taskInput", "Enter")
            page.wait_for_selector("#approvalCard:not(.hidden)", timeout=150000)
            _check(page.evaluate("document.getElementById('apTitle').textContent")
                   == "The agent needs an answer", "ask_user renders as a question card")
            _check(page.evaluate("document.getElementById('apReply').offsetParent !== null"),
                   "reply textarea is the primary field")
            _check(page.evaluate("document.getElementById('apSend').offsetParent !== null"),
                   "Send reply button visible on a question card")
            _check(page.evaluate(
                "['apApprove','apDeny'].every(id => "
                "document.getElementById(id).offsetParent === null)"),
                "Approve/Deny hidden on a question card")

            # ------------------------------------------------- 3. R shortcut
            print("\n=== 3. keyboard: R focuses the reply box ===")
            page.evaluate("document.activeElement && document.activeElement.blur()")
            page.keyboard.press("r")
            _check(page.evaluate("document.activeElement && document.activeElement.id")
                   == "apReply", "R focuses the reply textarea")

            # ------------------------------- 4. Send reply BUTTON posts for real
            print("\n=== 4. Send reply button posts; done gate = action card ===")
            page.fill("#apReply", "Use the exact text: Example Domain")
            page.click("#apSend")
            page.wait_for_selector("#approvalCard.hidden", state="attached", timeout=15000)
            _check(True, "card hides after Send reply")
            sid1 = page.evaluate("state.sessionId")
            page.wait_for_selector("#approvalCard:not(.hidden)", timeout=150000)
            _check(page.evaluate("document.getElementById('apTitle').textContent")
                   == "The agent wants to perform an action",
                   "done gate renders as an action card")
            _check(page.evaluate(
                "['apApprove','apDeny'].every(id => "
                "document.getElementById(id).offsetParent !== null) && "
                "document.getElementById('apSend').offsetParent === null"),
                "Approve/Deny visible + Send reply hidden on an action card")
            _check(page.evaluate(
                "document.getElementById('apPlain').textContent.length > 20"),
                "plain-English line rendered")
            _check(page.evaluate(
                "document.querySelectorAll('#apTable tbody tr').length >= 1"),
                "structured param table rendered")
            _check(page.evaluate(
                "document.getElementById('apAdvanced').open === false && "
                "document.getElementById('apParams').textContent.trim().startsWith('{')"),
                "raw JSON folded behind Advanced (populated for editing)")
            _check(page.evaluate(
                "!document.getElementById('apWhyBox').classList.contains('hidden') && "
                "document.getElementById('apWhy').textContent.includes('needs your OK')"),
                "why-gated line present on the action card")
            page.click("#apAdvanced > summary")
            _check(page.evaluate("document.getElementById('apAdvanced').open === true"),
                   "Advanced drawer opens")

            # -------------------------------------- 5. A approves; session done
            print("\n=== 5. A approves the done gate; feed streamed the events ===")
            page.keyboard.press("a")
            final = _wait_session(client, sid1,
                                  lambda s: s["status"] in ("done", "error", "stopped"),
                                  150, "final status after keyboard approve")
            _check(final["status"] == "done",
                   f"session completed via UI (status={final['status']})")
            _check(page.evaluate("document.getElementById('feed').childElementCount > 3"),
                   "live feed received the streamed events")
            # The reply TEXT is hidden from logs by design (passwords/OTPs);
            # the approval_result event records its LENGTH - the deterministic
            # fingerprint that the Send reply button really posted our text.
            reply = "Use the exact text: Example Domain"
            evs = client.get(f"{BASE}/api/sessions/{sid1}?limit=500").json()["events"]
            _check(any(e.get("kind") == "approval_result"
                       and e.get("reply_hidden") == f"<{len(reply)} characters, hidden>"
                       for e in evs),
                   "the UI-typed reply really posted (length fingerprint in the event log)")
            _check(not errors, f"no page JS errors (got {errors[:3]})")

            # ----------------------------------------------------- 6. deep link
            # ------------------------- 5b. replay scrubber on the finished run
            print("\n=== 5b. replay scrubber: step, slider, gates-only, raw events ===")
            page.evaluate("openReplay(state.sessionId, 'Replay smoke')")
            page.wait_for_function(
                "replay.steps.length > 0 && !document.getElementById('replayControls')"
                ".classList.contains('hidden')", timeout=10000)
            n_steps = page.evaluate("replay.steps.length")
            _check(page.evaluate(
                "document.querySelectorAll('#replayBody .replay-step').length") == n_steps,
                "timeline rendered once with one row per step")
            _check(page.evaluate(
                "document.querySelector('#replayBody .replay-step').classList.contains('current')"),
                "scrubber lands on the first step")
            _check(page.evaluate("document.getElementById('replayCount').textContent") == f"1 / {n_steps}",
                   "counter shows 1 / N at the start")
            page.keyboard.press("ArrowRight")
            page.keyboard.press("ArrowRight")
            _check(page.evaluate("document.getElementById('replayCount').textContent").startswith("3 / "),
                   "arrow keys advance the position")
            page.keyboard.press("ArrowLeft")
            _check(page.evaluate("document.getElementById('replayCount').textContent").startswith("2 / "),
                   "left arrow steps back")
            page.evaluate("replaySetPosition(replay.steps.length - 1)")
            _check(page.evaluate("document.getElementById('replayNext').disabled"),
                   "next disables at the end of the timeline")
            page.evaluate("document.getElementById('replaySlider').value = 0")
            page.evaluate("document.getElementById('replaySlider').dispatchEvent(new Event('input'))")
            page.wait_for_function(
                "document.getElementById('replayCount').textContent.startsWith('1 / ')")
            _check(True, "slider jumps back to the start")
            page.evaluate("document.getElementById('replayGatesOnly').click()")
            page.wait_for_function(
                "document.getElementById('replayGatesOnly').matches(':not(:checked)') === false")
            n_gates = page.evaluate(
                "replay.steps.filter(s => ['gate','question','denied'].includes(s.kind)).length")
            _check(page.evaluate("document.getElementById('replayCount').textContent") == f"1 / {n_gates}",
                   "gates-only filters to the gate count")
            page.evaluate("document.getElementById('replayGatesOnly').click()")
            page.wait_for_function(
                f"document.getElementById('replayCount').textContent === '1 / {n_steps}'")
            _check(True, "toggling gates-only off restores the full count")
            page.evaluate("document.getElementById('replayRaw').click()")
            page.wait_for_function(
                "document.querySelectorAll('#replayRawBox .replay-raw-row').length > 0",
                timeout=8000)
            _check(True, "raw drawer fetches the bounded raw-event window")
            _check(page.evaluate(
                "[...document.querySelectorAll('#replayRawBox .replay-raw-seq')]"
                ".some(el => el.textContent === String(replay.steps[(replayVisibleIdx() || replay.steps.map((_, n) => n))[replay.i]].seq))"),
                "raw drawer includes the current step's seq")
            page.evaluate("closeReplay()")

            print("\n=== 6. deep link /?session=<id> (tray-toast shape) ===")
            snap = client.post(f"{BASE}/api/sessions",
                               json={"task": "Scenario 10: go to example.com "
                                             "and extract the main heading."}).json()
            sid2 = snap["id"]
            page.goto(f"{BASE}/?session={sid2}", wait_until="domcontentloaded")
            # openSession is async (fetches the snapshot); wait for it to land.
            page.wait_for_function(
                "state.sessionId === " + json.dumps(sid2), timeout=15000)
            _check(True, "deep link opens the referenced session")
            _check(page.evaluate("location.search") == "",
                   "query string cleaned after opening")
            try:
                page.wait_for_selector("#approvalCard:not(.hidden)", timeout=150000)
            except Exception:
                diag = page.evaluate(
                    "() => ({ es: state.es && state.es.readyState, "
                    "esUrl: state.es && state.es.url, cursor: state.cursor, "
                    "sid: state.sessionId, card: "
                    "document.getElementById('approvalCard').className, "
                    "rows: [...document.getElementById('feed').children] "
                    ".slice(-5).map(r => r.textContent.slice(0, 60)) })")
                print("  DIAG:", diag)
                raise
            _check(page.evaluate("document.getElementById('apTitle').textContent")
                   == "The agent needs an answer",
                   "deep-linked session's question card is on screen")
            # Leave nothing running: cancel the deep-linked task through the UI.
            page.click("#apCancel")
            _wait_session(client, sid2, lambda s: s["status"] == "stopped",
                          60, "deep-linked session stopped via UI")

            browser.close()

    print("\nUI SMOKE PASS" if not _PROBLEMS else
          f"\nUI SMOKE FAILED ({len(_PROBLEMS)} problem(s))")
    return 0 if not _PROBLEMS else 1


if __name__ == "__main__":
    sys.exit(main())
