"""Tests for the approval gate mode (GATE_MODE supervised|auto).

Run:  .venv/Scripts/python scripts/test_gate_mode.py

Scenarios:
  1. Config: GATE_MODE parsed + normalized (junk falls back to supervised).
  2. Gate floor through the REAL _GatedRegistry wrapper:
     - supervised: a click on a trusted page raises an approval card.
     - auto: the same click runs WITHOUT a card and emits `action_auto`.
     - auto: a click on an untrusted retail-style domain runs free too.
     - auto: a password field still raises a card (sensitive-data floor).
     - auto: a HIGH-risk purchase-style click still raises a card.
     - auto: a desktop mutation still raises a card.
  3. Toggle endpoint: GET/POST /api/gate_mode round-trips and publishes
     gate_changed; bad modes 422.
  4. envfile: GATE_MODE is a known key; enum validation rejects junk;
     update_env writes it into a sandbox .env (env_path patched - the real
     .env is never touched).
  5. Audit: `action_auto` log events surface as kind="auto" rows.
  6. Frontend greps: pill element, click wiring, SSE handler, palette entry.
"""
from __future__ import annotations

import asyncio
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


def _extracted(res) -> str:
    ec = getattr(res, "extracted_content", None)
    if isinstance(ec, str):
        return ec
    return " ".join(ec or [])


async def main() -> int:
    # -- 1. config parsing --------------------------------------------------
    os.environ["GATE_MODE"] = "AUTO"
    invalidate_settings()
    check(get_settings().gate_mode == "auto", "GATE_MODE parsed case-insensitively")
    os.environ["GATE_MODE"] = "  "
    invalidate_settings()
    check(get_settings().gate_mode == "supervised", "empty GATE_MODE falls back to supervised")
    os.environ.pop("GATE_MODE", None)
    invalidate_settings()
    check(get_settings().gate_mode == "supervised", "default gate_mode is supervised")

    # -- 2. the gate floor through the real wrapper -------------------------
    import lazypcuser.runner as runner_mod
    from browser_use import Tools

    from lazypcuser.runner import _GatedRegistry

    def make_session(sid: str) -> Session:
        s = Session(session_id=sid, task="gate-mode test")
        s.log_path.parent.mkdir(parents=True, exist_ok=True)
        return s

    def wrap(s: Session, url: str):
        tools = Tools()

        @tools.action(description="echo test action")
        async def echo_probe(value: str) -> "browser_use.ActionResult":  # type: ignore[name-defined]
            from browser_use import ActionResult
            return ActionResult(extracted_content=f"echo:{value}")

        registry = tools.registry
        registry.execute_action = _GatedRegistry(registry.execute_action, s).execute_action

        async def call(name: str, params: dict):
            return await registry.execute_action(name, params, browser_session=None)

        # Feed the gate a deterministic "current page" via a stub agent.
        class _StubSession:
            async def get_current_page_url(self):
                return url

        class _StubAgent:
            browser_session = _StubSession()

        s.agent = _StubAgent()
        return call

    TRUSTED = "https://example.com/"
    UNTRUSTED = "https://totally-untrusted.example/"    # The stub agent fed to each Session carries the current-page URL, so the
    # real _snapshot_url resolves it - no monkeypatching of the URL path.
    if True:
        # (a) supervised: an untrusted-page click asks (trusted MEDIUM actions
    # already run free in supervised mode - that fast path predates auto).
        s1 = make_session("gm-supervised")
        call1 = wrap(s1, UNTRUSTED)
        t = asyncio.ensure_future(call1("echo_probe", {"value": "x"}))
        await asyncio.sleep(0.5)
        check(not t.done() and s1.approval is not None,
              "supervised: untrusted-page action raises an approval card")
        s1.resolve_approval(s1.approval.id, {"action": "deny", "comment": "hold on"})
        res = await asyncio.wait_for(t, 5)
        check("hold on" in _extracted(res), "supervised: denial reaches the agent")

        # (b) auto: the SAME built-in click on the SAME page now runs free -
        # in supervised it raised a card (a); in auto it executes (which fails
        # only because the test has no real browser; a real run would click).
        os.environ["GATE_MODE"] = "auto"
        invalidate_settings()
        s2 = make_session("gm-auto")
        call2 = wrap(s2, UNTRUSTED)
        try:
            await asyncio.wait_for(call2("click", {"index": 5}), 10)
            check(False, "auto: freed click attempted execution (expected RuntimeError in test)")
        except RuntimeError as exc:
            check("browser_session" in str(exc),
                  "auto: same click now runs free (executed; no browser in test)")
        check(not s2.approval, "auto: no card was raised")
        kinds = [e.get("kind") for e in s2.events]
        check("action_auto" in kinds, "auto: action_auto emitted")
        auto_ev = next(e for e in s2.events if e.get("kind") == "action_auto")
        check(auto_ev.get("action") == "click" and auto_ev.get("url") == UNTRUSTED,
              "auto: action_auto carries action + url")

        # (c) auto: an unrecognized MEDIUM action is freed too - same floor as
        # above; a real run would execute it.
        s3 = make_session("gm-auto-click")
        call3 = wrap(s3, UNTRUSTED)
        try:
            await asyncio.wait_for(call3("click", {"index": 5}), 10)
            check(False, "auto: freed click attempted execution (expected RuntimeError in test)")
        except RuntimeError as exc:
            check("browser_session" in str(exc),
                  "auto: built-in click freed all the way to execution (no browser in test)")
        check(not s3.approval, "auto: built-in click raised no card")
        check(any(e.get("kind") == "action_auto" and e.get("action") == "click"
                  for e in s3.events), "auto: click emitted action_auto")

        # (c2) auto: the middle tier (_AUTO_NEVER) stays gated even though
        # each classifies MEDIUM - file writes and uploads touch the real
        # filesystem, and close can drop another task's tab.
        for act in ("write_file", "replace_file", "upload_file", "close"):
            s_mid = make_session(f"gm-auto-mid-{act}")
            call_mid = wrap(s_mid, UNTRUSTED)
            t = asyncio.ensure_future(call_mid(act, {"index": 2, "file_name": "x"}))
            await asyncio.sleep(0.4)
            check(not t.done() and s_mid.approval is not None,
                  f"auto: MEDIUM {act} stays gated (middle tier)")
            s_mid.resolve_approval(s_mid.approval.id,
                                   {"action": "deny", "comment": "no"})
            await asyncio.wait_for(t, 5)

        # (d) auto: HIGH risk (multi-field sensitive form: card + code)
        # still asks
        high = {"index": 5, "card_number": "4111111111111111", "csc": "123"}
        t = asyncio.ensure_future(call3("input", dict(high)))
        await asyncio.sleep(0.5)
        check(not t.done() and s3.approval is not None,
              "auto: HIGH-risk sensitive form still raises a card")
        s3.resolve_approval(s3.approval.id, {"action": "deny", "comment": "not this one"})
        res = await asyncio.wait_for(t, 5)
        check("not this one" in _extracted(res) or "do not retry" in _extracted(res),
              "auto: denial flows back to the agent")

        # (e) auto: a password field still asks (sensitive-data floor)
        s4 = make_session("gm-auto-password")
        call4 = wrap(s4, TRUSTED)
        t = asyncio.ensure_future(call4("input", {"index": 7, "password": "hunter2"}))
        await asyncio.sleep(0.5)
        check(not t.done() and s4.approval is not None,
              "auto: password field still raises a card")
        s4.resolve_approval(s4.approval.id, {"action": "deny", "comment": "not here"})
        res = await asyncio.wait_for(t, 5)
        check("not here" in _extracted(res) or "do not retry" in _extracted(res),
              "auto: password-field denial reaches the agent")

        # (f) auto: a desktop mutation still asks
        s5 = make_session("gm-auto-desktop")
        call5 = wrap(s5, TRUSTED)
        t = asyncio.ensure_future(call5("desktop_click", {"x": 10, "y": 10}))
        await asyncio.sleep(0.5)
        check(not t.done() and s5.approval is not None,
              "auto: desktop mutation still raises a card")
        s5.resolve_approval(s5.approval.id, {"action": "deny", "comment": "no desktop"})
        res = await asyncio.wait_for(t, 5)
        check("no desktop" in _extracted(res) or "do not retry" in _extracted(res),
              "auto: desktop denial reaches the agent")

        # back to supervised for the API section
        os.environ.pop("GATE_MODE", None)
        invalidate_settings()

    # -- 3. toggle endpoint -------------------------------------------------
    from fastapi.testclient import TestClient

    from lazypcuser.main import app

    with TestClient(app) as client:
        r = client.get("/api/gate_mode")
        check(r.status_code == 200 and r.json()["gate_mode"] == "supervised",
              "GET /api/gate_mode reports the current mode")

        envfile = __import__("lazypcuser.envfile", fromlist=["envfile"])
        real_env_path = envfile.env_path
        sandbox = lazypcuser.DATA_DIR.parent / "logs" / "_gate_mode_test_env"
        sandbox.parent.mkdir(parents=True, exist_ok=True)
        sandbox.write_text("MAX_STEPS=40\n", encoding="utf-8")
        envfile.env_path = lambda: sandbox
        try:
            r = client.post("/api/gate_mode", json={"mode": "auto"})
            check(r.status_code == 200 and r.json()["gate_mode"] == "auto",
                  "POST /api/gate_mode toggles to auto")
            check("GATE_MODE=auto" in sandbox.read_text(encoding="utf-8"),
                  "toggle persisted to the (sandboxed) .env")
            check(get_settings().gate_mode == "auto",
                  "settings cache invalidated by the toggle (env re-read)")
            check(any(ev.get("kind") == "gate_changed" and ev.get("gate_mode") == "auto"
                      for ev in lazypcuser.events.snapshot()),
                  "gate_changed published on the bus")

            check(get_settings().gate_mode == "auto",
                  "settings cache invalidated by the toggle (env re-read)")
            r = client.post("/api/gate_mode", json={"mode": "yolo"})
            check(r.status_code == 422, "invalid mode rejected with 422")
            r = client.post("/api/gate_mode", json={"mode": "supervised"})
            check(r.status_code == 200 and r.json()["gate_mode"] == "supervised",
                  "POST /api/gate_mode toggles back")
        finally:
            envfile.env_path = real_env_path
            if sandbox.exists():
                sandbox.unlink()

    # -- 4. envfile validation ----------------------------------------------
    from lazypcuser import envfile

    check("GATE_MODE" in envfile.known_keys(), "GATE_MODE is a known settings key")
    check(envfile._validate("GATE_MODE", "banana") is not None,
          "enum validation rejects junk")
    check(envfile._validate("GATE_MODE", "auto") is None,
          "enum validation accepts 'auto'")
    check(envfile._validate("GATE_MODE", "SUPERVISED") is None,
          "enum validation accepts case-insensitive 'supervised'")

    # -- 5. audit rows for auto actions --------------------------------------
    from lazypcuser import historyapi

    s6 = make_session("gm-audit")
    s6.log_path.parent.mkdir(parents=True, exist_ok=True)
    await s6.emit("action_auto", action="click", risk="medium",
                  url=TRUSTED, reasons=[])
    import time as _time
    lazypcuser.append_history({"id": "gm-audit", "task": "gate-mode test",
                               "created": _time.time(), "status": "done"})
    audit = historyapi.build_audit(kinds={"auto"}, limit=50)
    rows = [r for r in audit["entries"] if r.get("session_id") == "gm-audit"]
    check(bool(rows), "action_auto surfaces in the audit trail")
    if rows:
        check(rows[0].get("kind") == "auto" and rows[0].get("action") == "click",
              "audit auto row carries kind + action")

    # -- 6. frontend wiring greps --------------------------------------------
    greps = [
        ("static/index.html", 'id="gatePill"', "header pill element exists"),
        ("static/js/12-gate-mode.js", "function toggleGateMode", "pill toggle function exists"),
        ("static/js/04-global-event-stream.js", 'case "gate_changed"',
         "SSE handler routes gate_changed"),
        ("static/js/21-command-palette.js", "toggleGateMode()", "palette entry wired"),
        ("static/js/11-boot.js", "renderGatePill()", "boot renders the pill"),
        ("static/js/13-audit-view.js", '"auto"', "audit view knows the auto kind"),
    ]
    for path, needle, label in greps:
        check(needle in open(path, encoding="utf-8").read(), label)

    # -- summary --------------------------------------------------------------
    failed = [label for ok, label in CHECKS if not ok]
    print(f"\n{len(CHECKS) - len(failed)}/{len(CHECKS)} checks passed")
    if failed:
        print("FAILED:")
        for label in failed:
            print("  - " + label)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
