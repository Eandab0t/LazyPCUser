"""Tests for the model manager: /api/ollama/pick + /api/ollama/pull.

Run:  .venv/Scripts/python scripts/test_model_manager.py

A fake Ollama (threaded HTTP server) serves /api/tags and a streaming
/api/pull that emits the same NDJSON progress lines the real backend does -
no Ollama, no downloads. The .env target is sandboxed to a temp file.
"""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

_CHECKS = 0


def check(cond: bool, what: str) -> None:
    global _CHECKS
    _CHECKS += 1
    if not cond:
        print(f"FAIL: {what}")
        raise SystemExit(1)


FAKE_PORT = 8331
PULL_LINES: list[dict] = []  # test configures the NDJSON the fake serves
PULL_STATUS = {"code": 200}
PULLED: list[str] = []
TAGS_MODELS = ["qwen2.5:14b", "moondream:latest"]


class FakeOllama(BaseHTTPRequestHandler):
    def log_message(self, *a):  # silence request logging
        pass

    def _send(self, code: int, body: bytes, ctype: str = "application/json") -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/api/tags":
            body = json.dumps({"models": [{"name": m} for m in TAGS_MODELS]}).encode()
            self._send(200, body)
        else:
            self._send(404, b"{}")

    def do_POST(self):
        if self.path == "/api/pull":
            PULLED.append(self.path)
            length = int(self.headers.get("Content-Length", 0))
            payload = json.loads(self.rfile.read(length) or b"{}")
            name = payload.get("name", "?")
            if PULL_STATUS["code"] != 200:
                self._send(PULL_STATUS["code"], json.dumps(
                    {"error": f"pull model {name}: not found"}).encode())
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/x-ndjson")
            self.end_headers()
            for line in PULL_LINES:
                chunk = json.dumps(line).encode()
                self.wfile.write(chunk + b"\n")
                self.wfile.flush()
                time.sleep(0.02)
        else:
            self._send(404, b"{}")


def wait_for_bus(pred, timeout: float = 10.0):
    from lazypcuser import events
    deadline = time.time() + timeout
    seen: list[dict] = []
    while time.time() < deadline:
        seen = [e for e in events.snapshot(0) if e["kind"] == "ollama_changed"]
        if pred(seen):
            return seen
        time.sleep(0.05)
    return seen


def main() -> int:
    global PULL_LINES  # reassignments here must be seen by the fake handler
    server = ThreadingHTTPServer(("127.0.0.1", FAKE_PORT), FakeOllama)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    import lazypcuser
    tmp = Path(tempfile.mkdtemp(prefix="lpu-mm-test-"))
    lazypcuser.DATA_DIR = tmp
    lazypcuser.LOG_DIR = tmp / "runs"
    lazypcuser.LOG_DIR.mkdir(parents=True, exist_ok=True)
    import lazypcuser.queue as qmod
    qmod._QUEUE_FILE = tmp / "queue.json"
    qmod._QUEUE_FILE.write_text("", encoding="utf-8")

    from lazypcuser import envfile
    envp = tmp / ".env"
    envp.write_text("OLLAMA_MODEL=qwen2.5:14b\n", encoding="utf-8")
    real_env_path = envfile.env_path
    envfile.env_path = lambda: envp

    # Point the app's Ollama root at the fake: /api/ollama/* strips /v1.
    # Also pin the active model: the real .env rode into os.environ at import.
    import os
    os.environ["OLLAMA_BASE_URL"] = f"http://127.0.0.1:{FAKE_PORT}/v1"
    os.environ["OLLAMA_MODEL"] = "qwen2.5:14b"
    from lazypcuser.config import invalidate_settings
    invalidate_settings()

    from fastapi.testclient import TestClient
    from lazypcuser.main import app, _pull_running

    with TestClient(app) as client:
        # ---- status: ok + models + active, straight from the fake
        r = client.get("/api/ollama/status")
        check(r.status_code == 200, "status 200")
        d = r.json()
        check(d["ok"] is True and d["models"] == TAGS_MODELS, "status lists fake models")
        check(d["active"] == "qwen2.5:14b", "status carries the active model")

        # ---- pick: validation, 409 on unknown model, then the happy path
        r = client.post("/api/ollama/pick", json={"model": "bad name!"})
        check(r.status_code == 422, "pick: implausible name rejected")
        r = client.post("/api/ollama/pick", json={"model": "not-pulled:8b"})
        check(r.status_code == 409 and "not pulled" in r.json()["detail"],
              "pick: 409 for a model Ollama doesn't have")
        r = client.post("/api/ollama/pick", json={"model": "moondream:latest"})
        check(r.status_code == 200 and r.json()["model"] == "moondream:latest",
              "pick: 200 on a known model")
        check(r.json().get("applied_live") is True, "pick: reports live application")
        check("OLLAMA_MODEL=moondream:latest"
              in envp.read_text(encoding="utf-8"), "pick: persisted to .env")
        import lazypcuser.main as mm_mod
        from lazypcuser.config import get_settings
        check(get_settings().model == "moondream:latest",
              "pick: running process applies the new model live")
        check(os.environ.get("OLLAMA_MODEL") == "moondream:latest",
              "pick: env var updated")
        picked = [e for e in wait_for_bus(
            lambda evs: any(e["action"] == "picked" for e in evs))]
        check(any(e["action"] == "picked" and e["model"] == "moondream:latest"
                  for e in picked), "pick: ollama_changed(picked) on the bus")
        from lazypcuser import events as _ev
        check(any(e["kind"] == "config_changed" and "OLLAMA_MODEL" in e.get("changed", [])
                  for e in _ev.snapshot(0)),
              "pick: config_changed broadcast too")
        check(not any(e.get("restart_required") for e in picked),
              "pick: no restart required (live apply)")

        # ---- pull: guards, then the streaming happy path
        r = client.post("/api/ollama/pull", json={"model": "bad/../name"})
        check(r.status_code == 422, "pull: implausible name rejected")
        PULL_LINES = [  # configure BEFORE starting the pull
            {"status": "pulling manifest"},
            {"status": "downloading", "total": 4700000000, "completed": 2350000000},
            {"status": "downloading", "total": 4700000000, "completed": 4700000000},
            {"status": "verifying sha256 digest"},
            {"status": "success"},
        ]
        r = client.post("/api/ollama/pull", json={"model": "qwen2.5:7b"})
        check(r.status_code == 200 and r.json()["ok"], "pull: accepted and started")
        r = client.post("/api/ollama/pull", json={"model": "other:8b"})
        check(r.status_code == 409, "pull: second concurrent pull rejected (409)")

        seen = wait_for_bus(lambda evs: any(e["action"] == "success" for e in evs))
        check(any(e["action"] == "pulling" and e.get("pct") == 0 for e in seen),
              "pull: initial pulling(0) event")
        check(any(e.get("pct") == 50 for e in seen), "pull: 50% progress event")
        check(any(e.get("pct") == 100 for e in seen), "pull: 100% progress event")
        check(any(e["action"] == "success" and e["model"] == "qwen2.5:7b" for e in seen),
              "pull: success event")
        deadline = time.time() + 5
        while time.time() < deadline and mm_mod._pull_running:
            time.sleep(0.05)
        check(mm_mod._pull_running is False, "pull: slot released after success")

        # ---- pull failure path (ollama returns an error line)
        PULL_LINES = [{"error": "pull model nope: manifest unknown"}]
        r = client.post("/api/ollama/pull", json={"model": "nope:latest"})
        check(r.status_code == 200, "pull: error-line pull still starts")
        seen = wait_for_bus(lambda evs: any(e["action"] == "error" for e in evs))
        check(any(e["action"] == "error" and "manifest unknown" in (e.get("error") or "")
                  for e in seen), "pull: ollama error surfaced on the bus")
        deadline = time.time() + 5
        while time.time() < deadline and mm_mod._pull_running:
            time.sleep(0.05)
        check(mm_mod._pull_running is False, "pull: slot released after error")

        # ---- ollama-side HTTP failure
        PULL_STATUS["code"] = 404
        r = client.post("/api/ollama/pull", json={"model": "ghost:8b"})
        check(r.status_code == 200, "pull: non-200 from ollama starts the puller")
        seen = wait_for_bus(lambda evs: any(
            e["action"] == "error" and "ollama: 404" in (e.get("error") or "") for e in evs))
        check(bool(seen), "pull: ollama HTTP error surfaced on the bus")
        PULL_STATUS["code"] = 200

        # ---- vision readiness hints in status -------------------
        # Tags now serve mock:latest (plain), moondream:latest (vision),
        # qwen2.5:14b + qwen2.5:7b (plain). Exactly one looks vision-capable.
        r = client.get("/api/ollama/status")
        d = r.json()
        check(d["vision_models"] == ["moondream:latest"],
              "status: vision_models flags only the vision-capable model")
        check("use_vision" in d and "desktop_vision_model" in d,
              "status: carries current vision settings")

        # ---- vision endpoint: validation + guards ---------------
        r = client.post("/api/ollama/vision",
                        json={"model": "bad/../name", "role": "agent"})
        check(r.status_code == 422, "vision: implausible name rejected")
        r = client.post("/api/ollama/vision",
                        json={"model": "moondream:latest", "role": "bogus"})
        check(r.status_code == 422, "vision: invalid role rejected")
        r = client.post("/api/ollama/vision",
                        json={"model": "ghost:1b", "role": "agent"})
        check(r.status_code == 409, "vision: unknown model rejected")

        # ---- agent role (USE_VISION): clear first, then set, then off
        r = client.post("/api/ollama/vision",
                        json={"model": "moondream:latest", "role": "agent",
                              "enabled": False})
        check(r.status_code == 200, "vision: agent-off accepted (normalize)")
        r = client.post("/api/ollama/vision",
                        json={"model": "qwen2.5:14b", "role": "agent",
                              "enabled": True})
        check(r.status_code == 409 and "vision-capable" in r.json()["detail"],
              "vision: USE_VISION on a plain model refused (409)")
        r = client.post("/api/ollama/vision",
                        json={"model": "moondream:latest", "role": "agent",
                              "enabled": True})
        check(r.status_code == 200 and r.json()["applied_live"],
              "vision: USE_VISION set on the vision model")
        check("USE_VISION=true" in envp.read_text(encoding="utf-8"),
              "vision: USE_VISION persisted to .env")
        check(os.environ.get("USE_VISION") == "true", "vision: env var live")
        check(get_settings().use_vision is True,
              "vision: running process applies USE_VISION live")
        seen = wait_for_bus(lambda evs: any(
            e.get("action") == "vision" and e.get("role") == "agent"
            and e.get("enabled") for e in evs))
        check(any(e.get("action") == "vision" for e in seen),
              "vision: ollama_changed(vision) on the bus")
        from lazypcuser import events as _ev
        check(any(e["kind"] == "config_changed"
                  and "USE_VISION" in e.get("changed", [])
                  for e in _ev.snapshot(0)),
              "vision: config_changed broadcast too")
        r = client.post("/api/ollama/vision",
                        json={"model": "moondream:latest", "role": "agent",
                              "enabled": False})
        check(r.status_code == 200, "vision: USE_VISION off accepted")
        check("USE_VISION=false" in envp.read_text(encoding="utf-8"),
              "vision: USE_VISION=false persisted")
        check(get_settings().use_vision is False,
              "vision: off applies live too")
        r = client.post("/api/ollama/vision",
                        json={"model": "moondream:latest", "role": "agent",
                              "enabled": False})
        check(r.status_code == 200 and r.json().get("already") is True,
              "vision: clearing an already-clear setting is a no-op")

        # ---- desktop role (DESKTOP_VISION_MODEL) -----------------
        r = client.post("/api/ollama/vision",
                        json={"model": "moondream:latest", "role": "desktop",
                              "enabled": True})
        check(r.status_code == 200, "vision: desktop vision model set")
        check("DESKTOP_VISION_MODEL=moondream:latest"
              in envp.read_text(encoding="utf-8"),
              "vision: DESKTOP_VISION_MODEL persisted")
        check(get_settings().desktop_vision_model == "moondream:latest",
              "vision: desktop model applies live")
        r = client.post("/api/ollama/vision",
                        json={"model": "qwen2.5:14b", "role": "desktop",
                              "enabled": False})
        check(r.status_code == 409,
              "vision: clearing with the wrong (pulled) model refused (409)")
        r = client.post("/api/ollama/vision",
                        json={"model": "moondream:latest", "role": "desktop",
                              "enabled": False})
        check(r.status_code == 200, "vision: desktop vision cleared")
        check(get_settings().desktop_vision_model == "",
              "vision: desktop model cleared live")
        r = client.post("/api/ollama/vision",
                        json={"model": "qwen2.5:14b", "role": "desktop",
                              "enabled": False})
        check(r.status_code == 200 and r.json().get("already") is True,
              "vision: clearing when nothing set is a no-op")

    server.shutdown()
    envfile.env_path = real_env_path
    print(f"MODEL MANAGER PASS ({_CHECKS} checks)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
