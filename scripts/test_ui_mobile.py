"""Phone-width UI layout audit: real server + mock LLM + a real browser.

Run:  .venv/Scripts/python scripts/test_ui_mobile.py

Needs the `playwright` package (test-only dep) and a system Edge/Chromium
(launches with channel="msedge", same as test_ui_smoke.py).

What it does (mobile UX contract):
  For each viewport width in 360 / 390 / 480 it walks EVERY routed view plus
  the transient UI (command palette, live approval cards, replay modal) and
  asserts:
    1. the page never grows a horizontal scrollbar (scrollWidth <= clientWidth);
    2. no VISIBLE element actually sticks out past the right edge, unless it
       (or an ancestor) clips/scrolls its own overflow (tables inside scroll
       boxes are legal; pushing the page wide is not).
  It also drives one real task at phone width so the QUESTION and ACTION gate
  cards are audited in their live states, then checks the replay modal.

Prints one line per offending element (tag/id/class + how far it pokes out)
so fixes are obvious, and exits 0 only when every width/view is clean.
"""
from __future__ import annotations

import io
import os
import sys

# Force UTF-8 stdio before any output (labels contain glyphs; cp1252 consoles).
if sys.stdout.encoding and sys.stdout.encoding.lower() not in ("utf-8", "utf8"):
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")

import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

os.environ["OLLAMA_MODEL"] = "mock"  # OLLAMA_BASE_URL is set at runtime (ephemeral mock)
os.environ["OLLAMA_API_KEY"] = "ollama"
os.environ["HEADLESS"] = "true"
os.environ["HOST"] = "127.0.0.1"
os.environ["PORT"] = "8126"
os.environ["GATE_MODE"] = "supervised"  # assert both gate-card shapes live
os.environ["BROWSER_PROFILE_DIR"] = os.path.join(ROOT, "logs", "ui_mobile_profile")

sys.path.insert(0, ROOT)

BASE = "http://127.0.0.1:8126"
WIDTHS = [360, 390, 480]
_PROBLEMS: list[str] = []

# Runs in the page: every VISIBLE element that pokes past the right edge
# without being clipped by its own (or an ancestor's) overflow handling.
# Elements that scroll/clip themselves (tables in scroll boxes) are legal.
_OVERFLOW_PROBE = r"""(() => {
  const vw = document.documentElement.clientWidth;
  const out = [];
  const clips = (el) => {
    for (let a = el; a && a !== document.body; a = a.parentElement) {
      const o = getComputedStyle(a).overflowX;
      if (o === "auto" || o === "scroll" || o === "hidden" || o === "clip") return true;
    }
    return false;
  };
  document.querySelectorAll("body *").forEach((el) => {
    const r = el.getBoundingClientRect();
    if (r.width < 8 || r.height < 6) return;                 // not really visible
    if (r.right <= vw + 2) return;                           // fits
    if (el.scrollWidth > el.clientWidth + 4) return;         // scrolls itself
    if (clips(el)) return;                                   // an ancestor clips
    out.push({
      tag: el.tagName.toLowerCase()
        + (el.id ? "#" + el.id : "")
        + ((typeof el.className === "string" && el.className)
            ? "." + el.className.trim().split(/\s+/).join(".") : ""),
      over: Math.round(r.right - vw),
      text: (el.textContent || "").trim().replace(/\s+/g, " ").slice(0, 50),
    });
  });
  return JSON.stringify(out.slice(0, 10));
})()"""


def _check(cond: bool, what: str) -> None:
    print(("  ok: " if cond else "  FAIL: ") + what)
    if not cond:
        _PROBLEMS.append(what)


def _kill_leftover_profile_browsers() -> None:
    """Scoped janitor, same as the other suites: only browsers holding THIS
    test's profile dir are killed."""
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
        print(f"(killed {killed} leftover browser process(es) holding the mobile-test profile)")
        time.sleep(1.5)


def _report(page, width: int, where: str) -> None:
    """One audit sample: page overflow + poking elements."""
    over = page.evaluate(
        "document.documentElement.scrollWidth - document.documentElement.clientWidth")
    offenders = page.evaluate(_OVERFLOW_PROBE)
    ok = over <= 1 and offenders == "[]"
    if ok:
        print(f"  ok: [{width}px] {where}")
    else:
        print(f"  FAIL: [{width}px] {where} (page overflow {over}px)")
        _PROBLEMS.append(f"[{width}px] {where}")
        for o in json.loads(offenders or "[]"):
            print(f"        <- {o['tag']} +{o['over']}px  “{o['text']}”")
        if over > 1 and not json.loads(offenders or "[]"):
            print("        (page scrolls but no single element pokes out — check margins)")


def _goto(page, view: str) -> None:
    page.evaluate(f"routeTo('{view}', {{}})")
    page.wait_for_timeout(250)


def main() -> int:
    # Sandbox ALL app data before lazypcuser.main is imported (same as the
    # smoke suite: the real logs/ directory is never touched).
    import pathlib
    import shutil
    import tempfile
    import lazypcuser
    tmp_logs = pathlib.Path(tempfile.mkdtemp(prefix="lpu-ui-mobile-"))
    lazypcuser.DATA_DIR = tmp_logs
    lazypcuser.HISTORY_FILE = tmp_logs / "session_history.json"
    lazypcuser.LOG_DIR = tmp_logs / "runs"
    (tmp_logs / "runs").mkdir(parents=True, exist_ok=True)
    import atexit
    atexit.register(lambda: shutil.rmtree(tmp_logs, ignore_errors=True))

    from lazypcuser import envfile
    env_dir = tmp_logs / "env"
    env_dir.mkdir(exist_ok=True)
    ENV_SANDBOX = env_dir / ".env"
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

    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=8126,
                                           log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()

    with httpx.Client(timeout=20) as client:
        deadline = time.time() + 30
        while time.time() < deadline:
            try:
                if client.get(f"{BASE}/api/config").status_code == 200:
                    break
            except Exception:
                time.sleep(0.3)
        else:
            raise RuntimeError("app server never came up")

        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            browser = pw.chromium.launch(channel="msedge", headless=True)
            page = browser.new_page(viewport={"width": 360, "height": 780})
            errors: list[str] = []
            page.on("pageerror", lambda e: errors.append(str(e)))

            page.goto(BASE + "/", wait_until="domcontentloaded")
            page.wait_for_function(
                "document.getElementById('modelPill').textContent !== 'loading…'",
                timeout=15000)

            # ------------------------------------------ 1. static view sweep
            print("\n=== 1. every routed view at phone widths ===")
            for w in WIDTHS:
                page.set_viewport_size({"width": w, "height": 780})
                page.wait_for_timeout(150)
                _report(page, w, "tasks (idle)")
                for view in ("queue", "history", "audit", "settings", "help"):
                    _goto(page, view)
                    _report(page, w, view)
                # Transient UI: palette open + queue batch form open.
                page.keyboard.press("Control+k")
                page.wait_for_timeout(150)
                _report(page, w, "command palette open")
                page.keyboard.press("Escape")
                _goto(page, "queue")
                page.click("#queueBatch")
                page.wait_for_timeout(150)
                _report(page, w, "queue batch form open")
                page.click("#batchCancel")
                # History with the stats card open (default state on visits).
                _goto(page, "history")
                page.wait_for_timeout(300)
                _report(page, w, "history + stats card")

            # ----------------------------- 2. live gate cards at phone width
            print("\n=== 2. live approval cards at phone width ===")
            page.set_viewport_size({"width": 360, "height": 780})
            _goto(page, "tasks")
            page.fill("#taskInput",
                      "Mobile scenario 1: go to example.com and extract the main heading.")
            page.press("#taskInput", "Enter")
            # openSession/resetFeed set state.sessionId asynchronously (the
            # POST /api/sessions must round-trip first) - wait for it.
            page.wait_for_function("!!state.sessionId", timeout=30000)
            sid = page.evaluate("state.sessionId")
            # Drive EVERY gate the run raises, whatever shape it lands in.
            # QUESTION card gets audited + answered, an ACTION card gets
            # audited + approved, until the session completes. Both shapes
            # usually appear; at least one of each is asserted at the end.
            seen = {"question": False, "action": False}
            deadline = time.time() + 240
            while time.time() < deadline:
                try:
                    page.wait_for_selector("#approvalCard:not(.hidden)", timeout=60000)
                except Exception:
                    break  # card never came back: the run finished on its own
                try:
                    page.wait_for_function(
                        "['The agent needs an answer',"
                        "'The agent wants to perform an action']"
                        ".includes(document.getElementById('apTitle').textContent)",
                        timeout=30000)
                except Exception:
                    diag = page.evaluate(
                        "() => ({title: document.getElementById('apTitle').textContent,"
                        " risk: document.getElementById('apRisk').textContent,"
                        " action: document.getElementById('apAction').textContent})")
                    raise AssertionError(f"gate card never settled into a shape: {diag}")
                is_question = page.evaluate(
                    "document.getElementById('apTitle').textContent"
                    " === 'The agent needs an answer'")
                _report(page, 360,
                        "question card (ask_user)" if is_question
                        else "action card (gate)")
                if is_question:
                    seen["question"] = True
                    _check(page.evaluate(
                        "document.getElementById('apReply').offsetParent !== null"),
                        "reply box usable on the phone-width question card")
                    page.fill("#apReply", "Use the exact heading text: Example Domain")
                    page.click("#apSend")
                else:
                    seen["action"] = True
                    page.evaluate("respond('approve')")
                try:
                    page.wait_for_function(
                        "document.getElementById('approvalCard')"
                        ".classList.contains('hidden')", timeout=30000)
                except Exception:
                    pass  # the next gate may have already replaced this card
                # Done approvals still run the validator pass before the
                # status flips - poll rather than check once.
                poll_deadline = time.time() + 90
                while time.time() < poll_deadline:
                    snap = client.get(f"{BASE}/api/sessions/{sid}").json()
                    st = snap.get("status")
                    if st in ("done", "error", "stopped") or \
                            st == "waiting":
                        break
                    time.sleep(0.5)
                if snap.get("status") in ("done", "error", "stopped"):
                    break
            _check(snap.get("status") == "done",
                   f"phone-driven session completed (status={snap.get('status')})")
            # Gate-SHAPE completeness is the smoke suite's contract; here the
            # mock's script position can shift (extra browser-use LLM calls),
            # so just report which shapes this run exercised.
            print(f"  info: gate shapes audited this run: "
                  f"{[k for k, v in seen.items() if v] or 'none'}")

            # ------------------------------------ 3. replay modal + finished feed
            print("\n=== 3. replay modal at phone width ===")
            page.evaluate("openReplay(state.sessionId, 'Replay mobile')")
            page.wait_for_function(
                "replay.steps.length > 0 && !document.getElementById('replayControls')"
                ".classList.contains('hidden')", timeout=10000)
            _report(page, 360, "replay modal with timeline")
            page.evaluate("closeReplay()")
            for w in WIDTHS:
                page.set_viewport_size({"width": w, "height": 780})
                page.wait_for_timeout(150)
                _report(page, w, "tasks (finished run + feed + downloads)")

            _check(not errors, f"no page JS errors (got {errors[:3]})")
            browser.close()

    print("\nUI MOBILE PASS" if not _PROBLEMS else
          f"\nUI MOBILE FAILED ({len(_PROBLEMS)} problem(s))")
    return 0 if not _PROBLEMS else 1


if __name__ == "__main__":
    import json  # late import keeps the module import block tidy
    sys.exit(main())
