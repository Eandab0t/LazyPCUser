"""End-to-end test: mock LLM + real app + real browser, driven over the REST API.

Runs three scenarios against a live server:
  1. approve the `done` gate          -> session completes
  2. deny the `done` gate, then approve the retry -> session completes
  3. cancel the `done` gate           -> session stops

Run:  .venv/Scripts/python scripts/e2e_test.py
"""
from __future__ import annotations

import os
import sys
import threading
import time

os.environ["OLLAMA_BASE_URL"] = "http://127.0.0.1:8990/v1"
os.environ["OLLAMA_MODEL"] = "mock"
os.environ["OLLAMA_API_KEY"] = "ollama"
os.environ["HEADLESS"] = "true"
os.environ["HOST"] = "127.0.0.1"
os.environ["PORT"] = "8123"
os.environ["GATE_MODE"] = "supervised"  # e2e asserts card behavior; the live .env may say auto
# Exercise the opt-in persistent-profile mode in every E2E run:
os.environ["BROWSER_PROFILE_DIR"] = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "logs", "test_profile")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _kill_leftover_profile_browsers() -> None:
    """Kill browser processes holding the test profile from an earlier aborted
    run. The janitor in runner.py deliberately never touches configured profile
    dirs (it must not kill a user's real browser), so the TEST harness cleans
    up its own profile here. Scoped exactly like the janitor: Chromium-family
    executables whose real --user-data-dir flag value points at the profile."""
    import psutil
    profile = os.path.normcase(os.path.normpath(
        os.environ["BROWSER_PROFILE_DIR"]))
    exe_names = {"chrome.exe", "msedge.exe", "chromium.exe", "brave.exe",
                 "opera.exe", "vivaldi.exe", "chrome", "msedge"}
    me = os.getpid()
    killed = 0
    for proc in psutil.process_iter(["pid", "name", "cmdline"]):
        try:
            if proc.info["pid"] == me:
                continue
            name = (proc.info["name"] or "").lower()
            if name not in exe_names:
                continue
            for arg in (proc.info["cmdline"] or [])[:1] + \
                    [a for a in (proc.info["cmdline"] or []) if
                     a.lower().startswith("--user-data-dir=")]:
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
        print(f"(killed {killed} leftover browser process(es) holding the test profile)")
        time.sleep(1.5)


_kill_leftover_profile_browsers()

import httpx  # noqa: E402

BASE = "http://127.0.0.1:8123"
_SCENARIOS: list[str] = []


def start_mock_llm() -> None:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import mock_llm

    thread = threading.Thread(
        target=mock_llm.ThreadingHTTPServer(
            ("127.0.0.1", mock_llm.PORT), mock_llm.Handler).serve_forever,
        daemon=True,
    )
    thread.start()


def start_app() -> None:
    import uvicorn

    from lazypcuser.main import app

    config = uvicorn.Config(app, host="127.0.0.1", port=8123, log_level="warning")
    server = uvicorn.Server(config)
    threading.Thread(target=server.run, daemon=True).start()


def wait_http_ready(client: httpx.Client, timeout: float = 30) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if client.get(f"{BASE}/api/config").status_code == 200:
                return
        except Exception:
            time.sleep(0.3)
    raise RuntimeError("app server did not come up")


def wait_for(client: httpx.Client, session_id: str, predicate, timeout: float,
             what: str) -> dict:
    deadline = time.time() + timeout
    snap: dict = {}
    while time.time() < deadline:
        snap = client.get(f"{BASE}/api/sessions/{session_id}").json()
        if predicate(snap):
            return snap
        time.sleep(0.4)
    raise TimeoutError(f"timed out waiting for {what}; last status={snap.get('status')}")


def run_scenario(client: httpx.Client, name: str, first: str, second: str | None) -> dict:
    print(f"\n=== {name} ===")
    task = f"Scenario {len(_SCENARIOS) + 1}: go to example.com and extract the main heading."
    _SCENARIOS.append(task)
    snap = client.post(f"{BASE}/api/sessions", json={"task": task}).json()
    sid = snap["id"]
    print(f"session {sid} started")

    # Step 2 of the mock script: the agent asks the human a question.
    snap = wait_for(client, sid,
                    lambda s: s["approval"] is not None
                    and s["approval"]["kind"] == "question", 150, "ask_user gate")
    q = snap["approval"]
    print(f"question gate: {q['action']} -> {q['params'].get('question', '')[:60]!r}")
    assert q["action"] == "ask_user"
    r = client.post(f"{BASE}/api/sessions/{sid}/approval",
                    json={"approval_id": q["approval_id"], "action": "reply",
                          "reply": "Use the exact text: Example Domain"})
    print(f"reply sent: HTTP {r.status_code}")
    assert r.status_code == 200

    # Step 4 of the mock script: the done gate.
    snap = wait_for(client, sid, lambda s: s["approval"] is not None
                    and s["approval"]["kind"] == "action", 150, "approval gate")
    ap = snap["approval"]
    print(f"gated: {ap['action']} risk={ap['risk']} reasons={ap['reasons']}")
    assert ap["action"] == "done", f"expected gated 'done', got {ap['action']}"
    assert ap["risk"] == "medium", "done must gate with a visible confirmation"

    body = {"approval_id": ap["approval_id"], "action": first,
            "comment": "deny comment: do not finish yet" if first == "deny" else ""}
    r = client.post(f"{BASE}/api/sessions/{sid}/approval", json=body)
    print(f"verdict {first}: HTTP {r.status_code}")
    assert r.status_code == 200

    if second:
        snap = wait_for(client, sid,
                        lambda s: s["approval"] is not None
                        and s["approval"]["kind"] == "action", 150, "second approval gate")
        ap2 = snap["approval"]
        print(f"second gate: {ap2['action']}")
        assert ap2["action"] == "done"
        r = client.post(f"{BASE}/api/sessions/{sid}/approval",
                        json={"approval_id": ap2["approval_id"], "action": second})
        assert r.status_code == 200

    final = wait_for(client, sid,
                     lambda s: s["status"] in ("done", "error", "stopped"), 150, "final status")
    if not final.get("persistent_profile"):
        raise AssertionError("finished session must report persistent profile mode")
    print(f"final status: {final['status']} | result: {final['result_text']!r} "
          f"| error: {final['error']!r} | steps: {final['steps']} | persistent: {final['persistent_profile']}")
    log = client.get(f"{BASE}/api/sessions/{sid}/log").text
    print(f"log lines: {len(log.splitlines())}")
    return final


def main() -> int:
    start_mock_llm()
    start_app()
    with httpx.Client(timeout=20) as client:
        wait_http_ready(client)
        cfg = client.get(f"{BASE}/api/config").json()
        o = client.get(f"{BASE}/api/ollama/status").json()
        print(f"config: model={cfg['model']} url={cfg['base_url']} headless={cfg['headless']} "
              f"persistent_profile={cfg['persistent_profile']} step_timeout={cfg.get('step_timeout')}")
        assert cfg["persistent_profile"] is True, "BROWSER_PROFILE_DIR must surface in /api/config"
        assert cfg.get("step_timeout") == 0, "step timeout must be disabled by default (gate waits inside steps)"
        print(f"ollama status ok={o['ok']} models={o['models']}")

        failures = []
        final = run_scenario(client, "scenario 1: ask_user + approve", "approve", None)
        if final["status"] != "done" or "heading" not in (final["result_text"] or ""):
            failures.append("scenario 1")

        final = run_scenario(client, "scenario 2: deny then approve", "deny", "approve")
        if final["status"] != "done":
            failures.append("scenario 2")
        events = client.get(f"{BASE}/api/sessions/{final['id']}").json()["events"]
        if not any(e["kind"] == "denied" for e in events):
            failures.append("scenario 2: no denied event")

        final = run_scenario(client, "scenario 3: cancel", "cancel", None)
        if final["status"] not in ("stopped", "error"):
            failures.append("scenario 3")

        hist = client.get(f"{BASE}/api/sessions").json()
        print(f"\nhistory entries: {len(hist['history'])}, "
              f"active: {len(hist['active'])}")

        print("\n" + ("E2E PASS" if not failures else f"E2E FAIL: {failures}"))
        return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
