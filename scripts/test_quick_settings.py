"""Tests for quick settings (one-click .env keys) and the step progress bar.

Run:  .venv/Scripts/python scripts/test_quick_settings.py

Scenarios:
  1. /api/config exposes result_validation (the popover's hydrate source).
  2. GET /api/quick_settings returns the full payload.
  3. POST round-trip with a sandboxed .env (the real .env is never touched):
     toggling result_validation persists with a backup, mirrors into
     os.environ, invalidates the settings cache, and publishes config_changed
     on the bus. A no-change POST reports an empty `changed` list.
  4. MAX_STEPS clamping: 0 and 501 are rejected 422; a valid value persists.
  5. Step progress data: Session.emit("step", n=..., max_steps=...) writes a
     JSONL line carrying both fields (the runner sends these on every step
     end; the UI's progress bar renders from them).
  6. Frontend greps: popover markup, wire-up on boot, SSE config_changed
     sync, palette entry, contract assertions.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys

sys.path.insert(0, ".")
sys.path.insert(0, "scripts")

os.environ["OLLAMA_BASE_URL"] = "http://127.0.0.1:8990/v1"
os.environ["OLLAMA_MODEL"] = "mock"
os.environ["OLLAMA_API_KEY"] = "ollama"
os.environ["HEADLESS"] = "true"

import lazypcuser  # noqa: E402,F401  (import order: sets BROWSER_USE_ACTION_TIMEOUT_S)
from lazypcuser.config import get_settings, invalidate_settings  # noqa: E402
from lazypcuser.session import Session  # noqa: E402

CHECKS: list[tuple[bool, str]] = []


def check(cond: bool, label: str) -> None:
    CHECKS.append((bool(cond), label))
    print(("  ok  " if cond else "  FAIL") + " " + label)


def main_sync_part() -> None:
    # -- 1. /api/config exposes the popover's values -------------------------
    from fastapi.testclient import TestClient

    from lazypcuser.main import app

    envfile = __import__("lazypcuser.envfile", fromlist=["envfile"])
    real_env_path = envfile.env_path
    sandbox = lazypcuser.DATA_DIR / "_quick_settings_test_env"
    sandbox.write_text("MAX_STEPS=40\n", encoding="utf-8")
    envfile.env_path = lambda: sandbox
    try:
        with TestClient(app) as client:
            cfg = client.get("/api/config").json()
            check("result_validation" in cfg
                  and "use_vision" in cfg and "desktop_control" in cfg
                  and "max_steps" in cfg,
                  "/api/config carries the quick-settings values")

            r = client.get("/api/quick_settings")
            data = r.json()
            check(r.status_code == 200
                  and set(data) == {"result_validation", "use_vision",
                                    "desktop_control", "max_steps"},
                  "GET /api/quick_settings returns the full payload")

            # -- 3. POST round-trip (sandboxed .env) -------------------------
            os.environ.pop("RESULT_VALIDATION", None)
            invalidate_settings()
            before = get_settings().result_validation
            r = client.post("/api/quick_settings",
                            json={"result_validation": not before})
            check(r.status_code == 200, "POST toggles result_validation")
            body = r.json()
            check(body["result_validation"] == (not before),
                  "ack carries the new value")
            check("RESULT_VALIDATION" in body["changed"], "changed lists the key")
            check(body.get("backup"), "a timestamped backup was made")
            check(f"RESULT_VALIDATION={'false' if before else 'true'}"
                  in sandbox.read_text(encoding="utf-8"),
                  "toggle persisted to the (sandboxed) .env")
            check(os.environ.get("RESULT_VALIDATION") ==
                  ("false" if before else "true"),
                  "os.environ mirrored so the running process sees the change")
            check(get_settings().result_validation == (not before),
                  "settings cache invalidated (env re-read)")
            check(any(ev.get("kind") == "config_changed"
                      and "RESULT_VALIDATION" in (ev.get("changed") or [])
                      for ev in lazypcuser.events.snapshot()),
                  "config_changed published on the bus")

            # No-change POST: the same value again.
            r = client.post("/api/quick_settings",
                            json={"result_validation": not before})
            check(r.status_code == 200 and r.json()["changed"] == [],
                  "no-change POST reports an empty changed list")

            # -- 4. MAX_STEPS clamping ---------------------------------------
            r = client.post("/api/quick_settings", json={"max_steps": 0})
            check(r.status_code == 422, "MAX_STEPS=0 rejected")
            r = client.post("/api/quick_settings", json={"max_steps": 501})
            check(r.status_code == 422, "MAX_STEPS=501 rejected")
            r = client.post("/api/quick_settings", json={"max_steps": 25})
            check(r.status_code == 200 and r.json()["max_steps"] == 25,
                  "MAX_STEPS=25 accepted and applied")
            check("MAX_STEPS=25" in sandbox.read_text(encoding="utf-8"),
                  "MAX_STEPS persisted to the (sandboxed) .env")
    finally:
        envfile.env_path = real_env_path
        sandbox.unlink(missing_ok=True)
        for key in ("RESULT_VALIDATION", "MAX_STEPS"):
            os.environ.pop(key, None)
        invalidate_settings()


def emit_part() -> None:
    # -- 5. step events carry the progress data ------------------------------
    async def go() -> tuple[dict, dict]:
        s = Session(session_id="qs-step-test", task="quick settings test")
        s.log_path.parent.mkdir(parents=True, exist_ok=True)
        await s.emit("step", n=1, max_steps=40, url="https://example.com/")
        return s.events[0], json.loads(
            s.log_path.read_text(encoding="utf-8").splitlines()[0])

    ev, logged = asyncio.run(go())
    check(ev["kind"] == "step" and ev["n"] == 1 and ev["max_steps"] == 40,
          "step event carries n and max_steps for the progress bar")
    check(logged["kind"] == "step" and logged["max_steps"] == 40
          and logged.get("url") == "https://example.com/",
          "JSONL log line keeps the full step payload (historyapi replay)")


def frontend_part() -> None:
    # -- 6. frontend greps ---------------------------------------------------
    html = open("static/index.html", encoding="utf-8").read()
    for needle in ("quickSettingsBtn", 'id="quickSettings"', "qsValidation",
                   "qsVision", "qsDesktop", "qsMaxSteps", "progressWrap",
                   "progressBar", "progressText"):
        check(needle in html, f"index.html has {needle}")

    boot = open("static/js/11-boot.js", encoding="utf-8").read()
    check("wireQuickSettings()" in boot, "boot wires the quick-settings panel")
    check("wireGatePill()" in boot, "boot wires the gate pill")
    check("state.qs.resultValidation" in boot,
          "refreshConfig hydrates the quick-settings state")

    bus = open("static/js/04-global-event-stream.js", encoding="utf-8").read()
    check('case "config_changed"' in bus and "refreshConfig()" in bus,
          "SSE bus syncs quick settings via config_changed")

    render = open("static/js/19-render.js", encoding="utf-8").read()
    check("renderProgress(" in render, "step events drive the progress bar")
    check("clearProgress()" in render, "run end clears the progress bar")

    pal = open("static/js/21-command-palette.js", encoding="utf-8").read()
    check("toggleQuickPanel" in pal, "palette has a quick-settings entry")

    contract = open("static/js/99-assert-contract.js", encoding="utf-8").read()
    for fn in ("renderProgress", "clearProgress", "renderQuickSettings",
               "wireQuickSettings"):
        check(f'{fn}: "' in contract, f"contract asserts {fn}")


def main() -> int:
    main_sync_part()
    emit_part()
    frontend_part()
    failed = [label for ok, label in CHECKS if not ok]
    print(f"\n{len(CHECKS) - len(failed)}/{len(CHECKS)} checks passed")
    if failed:
        print("FAILED:")
        for label in failed:
            print("  - " + label)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
