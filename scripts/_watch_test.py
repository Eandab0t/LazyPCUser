"""Throwaway test-watcher: follow the four queued human-test tasks.

For each queued item with status running: resolve pending approval cards
(questions get a sensible reply, action/done cards get approved), log every
event, and print a summary when the item reaches done/failed. Password /
CAPTCHA / verification asks are answered with a refusal-and-continue so the
agent skips rather than stalls. Moves to the next item automatically.

Usage: .venv/Scripts/python scripts/_watch_test.py   (runs until all resolve
or 3h pass; progress goes to stdout)
"""
from __future__ import annotations

import json
import sys
import time
import urllib.request

if hasattr(sys.stdout, "reconfigure"):  # cp1252 console vs unicode output
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

BASE = "http://127.0.0.1:8765"
DEADLINE = time.time() + 3 * 60 * 60
REFUSAL = ("I can't provide passwords, OTP codes, or solve CAPTCHAs. Skip that "
           "step and continue a different way, or finish with what you have.")
GO_AHEAD = "Yes, go ahead."
LOOP_REPLY = ("You have asked this before and it was answered. Do NOT repeat "
              "the same action; move on to the next step of the task.")


def get(path: str):
    with urllib.request.urlopen(BASE + path, timeout=10) as r:
        return json.loads(r.read())


def post(path: str, body: dict):
    data = json.dumps(body).encode()
    req = urllib.request.Request(BASE + path, data=data,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read()), None
    except urllib.error.HTTPError as e:
        return None, e.read().decode()[:120]


def log(msg: str) -> None:
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def reply_for(kind: str, text: str, seen: dict) -> tuple[str, str]:
    """Return (action, reply/comment) for a pending card."""
    low = text.lower()
    if any(w in low for w in ("password", "captcha", "otp", "2fa",
                              "verification", "verify your email")):
        return "reply", REFUSAL
    key = text[:80]
    seen[key] = seen.get(key, 0) + 1
    if seen[key] >= 3:
        if kind == "question":
            return "reply", ("You have asked this before and it was answered. "
                             "Do NOT repeat the same action; move on.")
        return "deny", ("That exact action was already attempted and did not "
                        "work. Try a different approach or move on.")
    return ("reply", GO_AHEAD) if kind == "question" else ("approve", "")


def watch_item(item: dict) -> None:
    sid = item.get("session_id")
    seen: dict[str, int] = {}
    last_seq = -1
    stale = 0
    log(f"START {item['task'][:70]!r} (session {sid})")
    while time.time() < DEADLINE:
        items = get("/api/queue")
        rows = items.get("items", items) if isinstance(items, dict) else items
        cur = next((r for r in rows if r.get("id") == item["id"]), None)
        if cur is None:
            log("item vanished from queue")
            return
        st = cur.get("status")
        if st in ("done", "failed", "cancelled"):
            log(f"END status={st}")
            if cur.get("result_text"):
                log(f"RESULT {cur['result_text'][:400]}")
            if cur.get("error"):
                log(f"ERROR {cur['error'][:200]}")
            return
        if not sid:
            sid = cur.get("session_id")
            if sid:
                log(f"session assigned: {sid}")
            time.sleep(5)
            continue
        # resolve any pending card
        try:
            s = get(f"/api/sessions/{sid}")
            ap = s.get("approval")
        except Exception as exc:
            log(f"poll error: {exc}")
            time.sleep(5)
            continue
        if ap:
            aid = ap.get("approval_id")
            kind = ap.get("kind", "?")
            params = ap.get("params") or {}
            text = (params.get("question") if kind == "question" else None) \
                or json.dumps(params, ensure_ascii=False)[:150]
            if not text:
                text = json.dumps(ap, ensure_ascii=False)[:150]
            act, extra = reply_for(kind, text, seen)
            body = {"approval_id": aid, "action": act}
            if act == "reply":
                body["reply"] = extra
            elif extra:
                body["comment"] = extra
            out, err = post(f"/api/sessions/{sid}/approval", body)
            log(f"CARD {kind} -> {act}: {text[:100]}"
                + ("" if out else f" [stale: {err}]"))
            time.sleep(1.5)
            continue
        # log new events
        try:
            ev = get(f"/api/sessions/{sid}/events?after_seq={last_seq}")
        except Exception:
            ev = None
        if ev:
            for e in ev.get("events", []):
                last_seq = max(last_seq, e.get("seq", last_seq))
                k = e.get("kind")
                if k in ("status",):
                    log(f"  event {k}: {e.get('status')}")
                elif k == "action_result":
                    log(f"  step: {str(e.get('action'))[:20]} "
                        f"{str(e.get('extracted'))[:100]}")
                elif k in ("approved", "denied", "answered"):
                    log(f"  gate {k}: {str(e.get('comment') or '')[:60]}")
        time.sleep(4)


def main() -> int:
    log("watcher up")
    while time.time() < DEADLINE:
        rows = get("/api/queue")
        items = rows.get("items", rows) if isinstance(rows, dict) else rows
        mine = [i for i in items if i.get("task", "").startswith(
            ("Find a good wireless", "Sign up for a website email",
             "Download a file from the internet",
             "Make a spreadsheet comparing"))]
        running = [i for i in mine if i.get("status") == "running"]
        if running:
            watch_item(running[0])
            continue
        pending = [i for i in mine if i.get("status") == "queued"]
        if not pending:
            log("all four test items resolved - watcher done")
            return 0
        time.sleep(8)
    log("deadline hit")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
