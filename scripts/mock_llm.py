"""Mock OpenAI-compatible LLM for end-to-end testing without Ollama.

Speaks just enough of the /v1/chat/completions protocol (tool-calls and
json-schema responses) to drive browser-use through a fixed 3-step script:

  step 1: navigate to example.com   (read-only, runs without approval)
  step 2: extract the page heading  (read-only)
  step 3: done with a summary       (gated - needs human approval)

Run it, then point LazyPCUser at it:
    OLLAMA_BASE_URL=http://127.0.0.1:8990/v1 OLLAMA_MODEL=mock python main.py
"""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = 8990  # legacy default for `python scripts/mock_llm.py` standalone runs

# Tests bind the mock on an EPHEMERAL port (bind port 0) and point the app at
# the chosen port via base_url. Binding a fixed port made suites collide:
# two servers on one Windows port both "succeed" (SO_REUSEADDR), and then
# chat completions land on whichever process last bound - their step counters
# are independent, so the scripted navigate -> ask -> extract -> done order
# silently shifts and gate-shape assertions flake. Ephemeral ports make that
# structurally impossible.
_requests: list[dict] = []
_counters: dict[str, int] = {}


def start_mock_thread():
    """Bind a fresh ThreadingHTTPServer on an ephemeral port and serve it on a
    daemon thread. Returns (base_url, server) - point OLLAMA_BASE_URL at the
    returned base_url; call server.shutdown() to stop it."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return f"http://127.0.0.1:{port}/v1", server


def _script_payload(step: int) -> dict:
    if step == 1:
        return {
            "evaluation_previous_goal": "Fresh start.",
            "memory": "Task just started.",
            "next_goal": "Open example.com to inspect the page.",
            "action": [{"navigate": {"url": "https://example.com"}}],
        }
    if step == 2:
        return {
            "evaluation_previous_goal": "Navigation succeeded.",
            "memory": "On example.com.",
            "next_goal": "Ask the human which wording to record.",
            "action": [{"ask_user": {"question": "Which wording should I record for the heading?"}}],
        }
    if step == 3:
        return {
            "evaluation_previous_goal": "Human answered.",
            "memory": "Proceeding with extraction.",
            "next_goal": "Extract the page heading.",
            "action": [{"extract": {"query": "the main heading text"}}],
        }
    return {
        "evaluation_previous_goal": "Extraction done.",
        "memory": "Got the heading.",
        "next_goal": "Finish the task.",
        "action": [{"done": {"text": "Extracted the heading from example.com", "success": True}}],
    }


def _extract_tool_name(body: dict) -> str | None:
    for tool in body.get("tools", []) or []:
        name = tool.get("function", {}).get("name", "")
        if "agent" in name.lower() or "output" in name.lower():
            return name
    return (body.get("tools") or [{}])[0].get("function", {}).get("name")


PULLED: list[str] = []  # models "pulled" via /api/pull (model-manager tests)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):  # quiet
        pass

    def do_GET(self):
        if self.path == "/health":
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"ok": true}')
        elif self.path == "/api/tags":  # same shape Ollama serves
            models = ([{"name": "mock:latest"}, {"name": "moondream:latest"}]
                      + [{"name": n} for n in PULLED])
            data = json.dumps({"models": models}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    def do_POST(self):
        if self.path == "/api/pull":  # fake Ollama pull: NDJSON progress
            length = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(length) or b"{}")
            name = body.get("name", "mock-pulled:latest")
            if name not in PULLED:
                PULLED.append(name)
            self.send_response(200)
            self.send_header("Content-Type", "application/x-ndjson")
            self.end_headers()
            for chunk in (
                {"status": "pulling manifest"},
                {"status": "downloading", "total": 100, "completed": 40},
                {"status": "downloading", "total": 100, "completed": 100},
                {"status": "success"},
            ):
                self.wfile.write(json.dumps(chunk).encode() + b"\n")
                self.wfile.flush()
                import time as _t
                _t.sleep(0.05)
            return
        if not self.path.endswith("/chat/completions"):
            self.send_response(404)
            self.end_headers()
            return
        length = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(length) or b"{}")
        _requests.append(body)
        # Each e2e scenario embeds a unique "scenario N:" marker in its task;
        # count requests per scenario so every run starts at script step 1.
        blob = json.dumps(body.get("messages", []))
        import re as _re
        marker = _re.search(r"scenario \d+", blob, _re.IGNORECASE)
        if not marker:
            marker = _re.search(r"queue test \d+", blob, _re.IGNORECASE)
        key = marker.group(0) if marker else "default"
        _counters[key] = _counters.get(key, 0) + 1
        if key.lower().startswith("queue test"):
            # Fast-track: queue tests only need the done gate.
            payload = {"evaluation_previous_goal": "Done.", "memory": "Done.",
                       "next_goal": "Finish immediately.",
                       "action": [{"done": {"text": f"{key} finished.", "success": True}}]}
        else:
            payload = _script_payload(_counters[key])

        if "strict, skeptical supervisor" in blob:
            # This is the result VALIDATOR grading a done claim (its prompt is
            # unique - agent calls carry the task text, not this). The mock's
            # job is the happy path: PASS. (Dedicated FAIL/outage scenarios
            # use their own stub LLM; a scripted-JSON reply here would bounce
            # every done and spin the agent forever.)
            message = {"role": "assistant", "content": "PASS"}
        elif body.get("tools"):
            tool_name = _extract_tool_name(body)
            message = {
                "role": "assistant",
                "content": None,
                "tool_calls": [{
                    "id": f"call_{step}",
                    "type": "function",
                    "function": {"name": tool_name, "arguments": json.dumps(payload)},
                }],
            }
        else:
            message = {"role": "assistant", "content": json.dumps(payload)}

        response = {
            "id": f"chatcmpl-mock-{_counters[key]}",
            "object": "chat.completion",
            "created": 0,
            "model": body.get("model", "mock"),
            "choices": [{"index": 0, "message": message, "finish_reason": "tool_calls"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20},
        }
        data = json.dumps(response).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


if __name__ == "__main__":
    print(f"mock LLM on http://127.0.0.1:{PORT}/v1 - script: navigate -> extract -> done")
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
