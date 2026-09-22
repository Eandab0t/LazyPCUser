"""Phase-2 tests: /api/sessions/browse, replay, exports, /api/audit.

Run:  .venv/Scripts/python scripts/test_phase2_history.py

Everything is sandboxed: lazypcuser.DATA_DIR / HISTORY_FILE / LOG_DIR are
rebound to a temp dir BEFORE lazypcuser.main is imported, so the real
History, queue, and run logs are never touched. Synthetic run logs cover the
event shapes found in real logs (step/question/approval_request/approval_result/
action_result/done/status).
"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import lazypcuser  # noqa: E402

_tmp = Path(tempfile.mkdtemp(prefix="lpu-phase2-"))
lazypcuser.DATA_DIR = _tmp
lazypcuser.HISTORY_FILE = _tmp / "session_history.json"
lazypcuser.LOG_DIR = _tmp / "runs"
lazypcuser.LOG_DIR.mkdir(parents=True, exist_ok=True)

from fastapi.testclient import TestClient  # noqa: E402

from lazypcuser.main import app  # noqa: E402

client = TestClient(app)

PASS = True


def check(cond: bool, label: str) -> None:
    global PASS
    print(("  ok: " if cond else "  FAIL: ") + label)
    if not cond:
        PASS = False


# ------------------------------------------------------------ fixtures
NOW = 1_800_000_000.0  # fixed epoch for deterministic date filters


def write_log(sid: str, events: list[dict]) -> None:
    with (lazypcuser.LOG_DIR / f"{sid}.jsonl").open("w", encoding="utf-8") as fh:
        for e in events:
            fh.write(json.dumps(e) + "\n")


def history_entry(sid: str, task: str, status: str = "done",
                  created: float = None) -> dict:
    # Deterministic stagger: A (newest) > B > C, so since/until windows and
    # "newest first" pagination have an unambiguous expected order.
    if created is None:
        created = {"aaaa1111": NOW + 2000, "bbbb2222": NOW + 1000,
                   "cccc3333": NOW}[sid]
    return {"id": sid, "task": task, "status": status, "created": created,
            "finished": created + 30, "steps": 2, "result_text": "ok",
            "error": None, "persistent_profile": False,
            "log": str(lazypcuser.LOG_DIR / f"{sid}.jsonl"),
            "pool": {"mode": "serial", "tab_id": None,
                     "started": "2026-09-17T00:00:00", "incidents": []}}


def archive(entry: dict) -> None:
    entries = lazypcuser.read_history()
    entries[:] = [e for e in entries if e.get("id") != entry["id"]]
    entries.insert(0, entry)
    lazypcuser.HISTORY_FILE.write_text(
        json.dumps(entries, indent=2), encoding="utf-8")


# Session A: gates + a question + a denied action + done
LOG_A = [
    {"seq": 0, "ts": "2026-09-17T10:00:00", "kind": "status", "status": "running"},
    {"seq": 1, "ts": "2026-09-17T10:00:01", "kind": "step", "n": 1,
     "url": "https://mail.example.com/inbox"},
    {"seq": 2, "ts": "2026-09-17T10:00:02", "kind": "approval_request",
     "approval_id": "g1", "action": "click", "risk": "medium",
     "url": "https://mail.example.com/inbox", "reasons": ["element interaction"]},
    {"seq": 3, "ts": "2026-09-17T10:00:05", "kind": "approval_result",
     "approval_id": "g1", "decision": "approve", "comment": ""},
    {"seq": 4, "ts": "2026-09-17T10:00:06", "kind": "question",
     "approval_id": "q1", "question": "Which account?"},
    {"seq": 5, "ts": "2026-09-17T10:00:09", "kind": "approval_result",
     "approval_id": "q1", "decision": "reply",
     "reply": "use the secondary account", "comment": ""},
    {"seq": 6, "ts": "2026-09-17T10:00:10", "kind": "approval_request",
     "approval_id": "g2", "action": "type_text", "risk": "high",
     "url": "https://mail.example.com/compose", "reasons": ["sensitive data"]},
    {"seq": 7, "ts": "2026-09-17T10:00:12", "kind": "approval_result",
     "approval_id": "g2", "decision": "deny", "comment": "not that address"},
    {"seq": 8, "ts": "2026-09-17T10:00:13", "kind": "denied",
     "action": "type_text", "comment": "not that address"},
    {"seq": 9, "ts": "2026-09-17T10:00:14", "kind": "action_result",
     "action": "navigate", "extracted": "🔗 https://shop.other.org/p/1"},
    {"seq": 10, "ts": "2026-09-17T10:00:15", "kind": "approval_request",
     "approval_id": "g3", "action": "done", "risk": "low",
     "url": "", "reasons": []},
    {"seq": 11, "ts": "2026-09-17T10:00:16", "kind": "approval_result",
     "approval_id": "g3", "decision": "approve", "comment": ""},
    {"seq": 12, "ts": "2026-09-17T10:00:17", "kind": "done", "result": "all finished"},
]
# Session B: crashed run, one unresolved gate -> audit "pending"
LOG_B = [
    {"seq": 0, "ts": "2026-09-17T11:00:00", "kind": "status", "status": "running"},
    {"seq": 1, "ts": "2026-09-17T11:00:01", "kind": "step", "n": 1,
     "url": "https://dash.corp.io/overview"},
    {"seq": 2, "ts": "2026-09-17T11:00:02", "kind": "approval_request",
     "approval_id": "g9", "action": "click", "risk": "medium",
     "url": "https://dash.corp.io/settings", "reasons": ["element interaction"]},
    {"seq": 3, "ts": "2026-09-17T11:00:03", "kind": "error", "error": "boom"},
]
write_log("aaaa1111", LOG_A)
write_log("bbbb2222", LOG_B)
archive(history_entry("aaaa1111", "Check mail on example.com"))
archive(history_entry("bbbb2222", "Watch the corp.io dashboard", status="error"))
archive(history_entry("cccc3333", "A session with no log file (export fallback)"))


def test_browse() -> None:
    print("1. /api/sessions/browse - filters + pagination")
    r = client.get("/api/sessions/browse", params={"limit": 2})
    d = r.json()
    check(r.status_code == 200, "200 on unfiltered browse")
    check(d["total"] == 3 and len(d["history"]) == 2, "total vs page size")
    check(d["has_more"] is True, "has_more true when an older page remains")
    r2 = client.get("/api/sessions/browse", params={"limit": 2, "offset": 2})
    check(len(r2.json()["history"]) == 1 and r2.json()["has_more"] is False,
          "second page returns the remainder")
    r = client.get("/api/sessions/browse", params={"status": "error"})
    check(r.json()["total"] == 1, "status filter")
    r = client.get("/api/sessions/browse", params={"q": "corp.io"})
    check(r.json()["total"] == 1 and r.json()["history"][0]["id"] == "bbbb2222",
          "q matches a visited site (from the run log)")
    r = client.get("/api/sessions/browse", params={"site": "example.com"})
    check(r.json()["total"] == 1 and r.json()["history"][0]["id"] == "aaaa1111",
          "site filter matches a visited domain")
    r = client.get("/api/sessions/browse",
                   params={"since": NOW - 1, "until": NOW + 1})
    check(r.json()["total"] == 1
          and r.json()["history"][0]["id"] == "cccc3333",
          "since/until window filters by created")
    r = client.get("/api/sessions/browse", params={"q": "nomatch-xyz"})
    check(r.json()["total"] == 0, "no match -> empty page, not an error")


def test_replay() -> None:
    print("2. /api/sessions/{id}/replay - condensed timeline")
    r = client.get("/api/sessions/aaaa1111/replay")
    d = r.json()
    check(r.status_code == 200, "200 on replay")
    kinds = [s["kind"] for s in d["steps"]]
    check(kinds.count("gate") == 3 and kinds.count("question") == 1,
          "gates + question present")
    g1 = next(s for s in d["steps"] if s.get("seq") == 2)
    check(g1["decision"] == "approve" and g1["action"] == "click",
          "gate entry folded with its decision")
    q1 = next(s for s in d["steps"] if s["kind"] == "question")
    check(q1["decision"] == "reply", "question folded with its reply decision")
    check(d["result_text"] == "all finished", "done result surfaced")
    r = client.get("/api/sessions/bbbb2222/replay")
    check(r.json()["error"] == "boom", "error surfaced for the crashed run")
    r = client.get("/api/sessions/does-not-exist/replay")
    check(r.status_code == 404, "404 on a missing run log")
    # The undone gate in B stays unresolved.
    rb = client.get("/api/sessions/bbbb2222/replay").json()
    g9 = next((s for s in rb["steps"] if s.get("seq") == 2), None)
    check(g9 is not None and g9["decision"] is None, "unresolved gate shows no decision")


def test_exports() -> None:
    print("3. exports - history CSV/JSON + per-session JSONL/gates CSV")
    r = client.get("/api/sessions/export", params={"status": "error"})
    check(r.status_code == 200 and "text/csv" in r.headers["content-type"],
          "history CSV content type")
    check("attachment" in r.headers.get("content-disposition", ""),
          "history CSV downloads as an attachment")
    rows = r.text.strip().splitlines()
    check(rows[0].startswith("id,status,task,"), "CSV header")
    check(len(rows) == 2, "one CSV row per filtered session")
    r = client.get("/api/sessions/export", params={"format": "json"})
    data = json.loads(r.text)
    check(isinstance(data, list) and len(data) == 3, "history JSON export")
    r = client.get("/api/sessions/aaaa1111/export")
    lines = [json.loads(l) for l in r.text.strip().splitlines()]
    check(len(lines) == len(LOG_A), "JSONL export carries every raw event")
    check(lines[2]["action"] == "click", "raw events preserved verbatim")
    r = client.get("/api/sessions/aaaa1111/export", params={"format": "csv"})
    rows = r.text.strip().splitlines()
    check(rows[0].startswith("seq,ts,kind,"), "gates CSV header")
    check(len(rows) - 1 == 5, "3 gates + question + denied row in the gates CSV")
    r = client.get("/api/sessions/cccc3333/export")
    check(r.status_code == 200 and json.loads(r.text.strip())["id"] == "cccc3333",
          "no-log session exports its history summary")
    r = client.get("/api/sessions/does-not-exist/export")
    check(r.status_code == 404, "404 exporting a fully unknown session")


def test_audit() -> None:
    print("4. /api/audit - decisions across sessions + filters + export")
    r = client.get("/api/audit", params={"limit": 100})
    d = r.json()
    check(r.status_code == 200, "200 on audit")
    kinds = [e["kind"] for e in d["entries"]]
    check(kinds.count("approve") == 2 and kinds.count("deny") == 1,
          "approve/deny rows present")
    check(kinds.count("reply") == 1, "question reply row present")
    check(kinds.count("pending") == 1, "unresolved gate shows as pending")
    row = next(e for e in d["entries"] if e["kind"] == "deny")
    check(row["action"] == "type_text" and row["risk"] == "high"
          and row["comment"] == "not that address",
          "deny row enriched from its request")
    reply = next(e for e in d["entries"] if e["kind"] == "reply")
    check(reply["question"] == "Which account?"
          and reply["reply_len"] == len("use the secondary account"),
          "reply row keeps the question; reply text stays hidden (length only)")
    r = client.get("/api/audit", params={"kinds": "approve,deny"})
    check(all(e["kind"] in ("approve", "deny") for e in r.json()["entries"]),
          "kinds filter")
    r = client.get("/api/audit", params={"q": "mail"})
    check(r.json()["total"] >= 1 and
          all("mail" in json.dumps(e).lower() for e in r.json()["entries"]),
          "q filter matches task text")
    r = client.get("/api/audit", params={"cursor": 1, "limit": 2})
    d2 = r.json()
    check(len(d2["entries"]) == 2 and
          (d2["next_cursor"] is None or d2["next_cursor"] == 3),
          "cursor pagination window")
    r = client.get("/api/audit/export")
    check(r.status_code == 200 and "text/csv" in r.headers["content-type"],
          "audit CSV export")
    rows = r.text.strip().splitlines()
    check(len(rows) - 1 == 5, "all 5 audit rows exported")
    check("edited" in rows[0].split(","), "audit CSV includes the edited column")


def test_backcompat() -> None:
    print("5. back-compat - legacy /api/sessions shape intact")
    r = client.get("/api/sessions")
    d = r.json()
    check(r.status_code == 200 and "active" in d and "history" in d,
          "legacy /api/sessions shape unchanged")
    r = client.get("/api/sessions/browse")
    check(set(r.json()) >= {"active", "history", "total", "has_more"},
          "browse response carries the legacy keys plus pagination")


def main() -> int:
    test_browse()
    test_replay()
    test_exports()
    test_audit()
    test_backcompat()
    print()
    print("PHASE-2 HISTORY/AUDIT PASS" if PASS else "PHASE-2 FAILURES ^^")
    return 0 if PASS else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    finally:
        shutil.rmtree(_tmp, ignore_errors=True)
