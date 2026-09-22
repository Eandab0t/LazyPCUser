"""Phase-2 history engine: search, pagination, replay, audit, export.

All queries are read-only over the two existing persistence layers — the
history index (logs/session_history.json) and the append-only JSONL run logs
(logs/runs/<id>.jsonl). No new durable state: history stays the source of
truth, run logs stay raw on disk, and every endpoint here can be served from
scratch after a restart.
"""
from __future__ import annotations

import csv
import io
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import lazypcuser

# Kinds inside a run log that carry the URL the agent was on. `step` events
# are the canonical per-step url source; navigate/go_to_url results cover
# older logs that predate step events, and actions hold the fallback url.
_URL_KINDS = {"step", "navigate", "go_to_url", "action"}

_DOMAIN_RE = re.compile(r"^[a-z0-9.-]+\.[a-z]{2,}$")


def _log_path(session_id: str) -> Path:
    """Validated run-log path (mirrors the /log endpoint's traversal guard)."""
    safe = Path(session_id).name
    path = lazypcuser.LOG_DIR / f"{safe}.jsonl"
    if not path.exists():
        raise FileNotFoundError(session_id)
    if not path.resolve().parent.samefile(lazypcuser.LOG_DIR):
        raise FileNotFoundError(session_id)
    return path


def iter_log(session_id: str):
    """Yield parsed run-log events one line at a time (constant memory)."""
    try:
        path = _log_path(session_id)
    except FileNotFoundError:
        return
    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except ValueError:
                continue  # torn last line after a crash


def _domain_of(url: str) -> str | None:
    if not url or "://" not in url and not url.startswith("//"):
        return None
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return None
    host = host.removeprefix("www.")
    return host if host and _DOMAIN_RE.match(host) else None


def extract_sites(session_id: str, cap: int = 80) -> list[str]:
    """Domains this run actually visited, in first-seen order."""
    sites: list[str] = []
    seen: set[str] = set()
    for ev in iter_log(session_id):
        url = ev.get("url") or ""
        if not url and ev.get("kind") in _URL_KINDS and isinstance(ev.get("params"), dict):
            url = str(ev["params"].get("url") or "")
        d = _domain_of(url)
        if d and d not in seen:
            seen.add(d)
            sites.append(d)
            if len(sites) >= cap:
                break
    return sites


def _parse_ts(value) -> float | None:
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value).timestamp()
        except ValueError:
            return None
    return None


# --------------------------------------------------------------------- replay
def read_replay(session_id: str, cap: int = 400) -> dict:
    """Condensed timeline: one entry per meaningful step.

    Folds noisy triples (action -> approval_request -> approval_result) into
    single entries so a 5,000-line log becomes a scannable ~200-line story.
    Raw rows stay in the run log; the UI links each entry back by seq.
    """
    _log_path(session_id)  # raises FileNotFoundError -> endpoint 404s
    steps: list[dict] = []
    approvals: dict[str, dict] = {}  # approval_id -> pending entry to enrich
    done = error = None

    def add(entry: dict) -> None:
        steps.append(entry)
        if len(steps) > cap:  # keep the TAIL: recent steps matter most
            steps.pop(0)

    for ev in iter_log(session_id):
        kind = ev.get("kind", "")
        if kind == "status":
            add({"kind": "status", "seq": ev.get("seq"), "ts": ev.get("ts"),
                 "status": ev.get("status"), "detail": ev.get("detail") or ""})
        elif kind == "step":
            add({"kind": "step", "seq": ev.get("seq"), "ts": ev.get("ts"),
                 "n": ev.get("n"), "url": ev.get("url") or ""})
        elif kind == "question":
            entry = {"kind": "question", "seq": ev.get("seq"), "ts": ev.get("ts"),
                     "question": ev.get("question") or "", "decision": None}
            add(entry)
            approvals[ev.get("approval_id", "")] = entry
        elif kind == "approval_request":
            entry = {"kind": "gate", "seq": ev.get("seq"), "ts": ev.get("ts"),
                     "action": ev.get("action") or "", "risk": ev.get("risk") or "",
                     "url": ev.get("url") or "", "decision": None}
            add(entry)
            approvals[ev.get("approval_id", "")] = entry
        elif kind == "approval_result":
            entry = approvals.pop(ev.get("approval_id", ""), None)
            if entry is not None:
                entry["decision"] = ev.get("decision")
                if ev.get("comment"):
                    entry["comment"] = ev["comment"]
            else:  # result without a seen request (old/truncated log)
                add({"kind": "gate", "seq": ev.get("seq"), "ts": ev.get("ts"),
                     "action": "?", "risk": "", "url": "",
                     "decision": ev.get("decision")})
        elif kind == "action_result":
            extracted = ev.get("extracted") or ""
            add({"kind": "action_result", "seq": ev.get("seq"), "ts": ev.get("ts"),
                 "action": ev.get("action") or "",
                 "summary": extracted[:160], "seconds": ev.get("seconds")})
        elif kind == "action_error":
            add({"kind": "action_error", "seq": ev.get("seq"), "ts": ev.get("ts"),
                 "action": ev.get("action") or "", "error": (ev.get("error") or "")[:160]})
        elif kind == "denied":
            add({"kind": "denied", "seq": ev.get("seq"), "ts": ev.get("ts"),
                 "action": ev.get("action") or "", "comment": ev.get("comment") or ""})
        elif kind == "done":
            done = ev.get("result") or ev.get("text") or ""
        elif kind == "error":
            error = ev.get("error") or ""

    return {"session_id": session_id, "steps": steps,
            "result_text": done, "error": error}


# ---------------------------------------------------------------------- audit
def build_audit(kinds: set[str] | None = None, q: str = "",
                limit: int = 50, cursor: int = 0) -> dict:
    """Approvals / denials / questions across all sessions, newest first.

    Indexed by the history file (newest-first, one row per task); each row's
    run log is parsed for its gate events. Sessions with no gates are free.
    """
    q_l = (q or "").strip().lower()
    out: list[dict] = []
    scanned = 0
    for entry in lazypcuser.read_history():
        sid = entry.get("id", "")
        task = entry.get("task", "")
        if not sid:
            continue
        reqs: dict[str, dict] = {}
        results: list[dict] = []
        autos: list[dict] = []
        for ev in iter_log(sid):
            kind = ev.get("kind", "")
            if kind == "approval_request" or kind == "question":
                # `question` is the ask_user gate's request kind; it carries
                # the question text the reply row should be enriched with.
                reqs[ev.get("approval_id", "")] = ev
            elif kind == "approval_result":
                results.append(ev)
            elif kind == "action_auto":
                autos.append(ev)
        if not reqs and not results and not autos:
            continue
        created = entry.get("created")

        # Result rows (the decision), enriched by their request.
        for ev in results:
            req = reqs.get(ev.get("approval_id", ""), {})
            decision = ev.get("decision") or "?"
            row = {
                "session_id": sid,
                "seq": ev.get("seq"),
                "ts": ev.get("ts"),
                "created": created or _parse_ts(ev.get("ts")),
                "kind": decision,
                "task": task,
                "action": req.get("action") or ev.get("action") or "",
                "url": req.get("url") or "",
                "risk": req.get("risk") or "",
                "reasons": req.get("reasons") or [],
                "comment": ev.get("comment") or "",
                "reply_len": len(ev.get("reply") or "") if isinstance(ev.get("reply"), str) else None,
                "question": req.get("question") or req.get("params", {}).get("question") if isinstance(req.get("params"), dict) else (req.get("question") or None),
                "edited": bool(ev.get("edited")),
            }
            if row["kind"] == "reply" and not row["question"]:
                row["kind"] = "comment"
            out.append(row)
        # Auto-ran actions (gate mode = auto): the machine's own decisions,
        # one row each, so auto mode stays as auditable as approvals.
        for ev in autos:
            out.append({
                "session_id": sid,
                "seq": ev.get("seq"),
                "ts": ev.get("ts"),
                "created": created or _parse_ts(ev.get("ts")),
                "kind": "auto",
                "task": task,
                "action": ev.get("action") or "",
                "url": ev.get("url") or "",
                "risk": ev.get("risk") or "",
                "reasons": ev.get("reasons") or [],
                "comment": "",
                "reply_len": None,
                "question": None,
                "edited": False,
            })
        # Unresolved requests (crashed/killed runs) surface as pending.
        resolved = {ev.get("approval_id", "") for ev in results}
        for aid, req in reqs.items():
            if aid in resolved:
                continue
            row = {
                "session_id": sid,
                "seq": req.get("seq"),
                "ts": req.get("ts"),
                "created": created or _parse_ts(req.get("ts")),
                "kind": "pending",
                "task": task,
                "action": req.get("action") or "",
                "url": req.get("url") or "",
                "risk": req.get("risk") or "",
                "reasons": req.get("reasons") or [],
                "comment": "",
                "reply_len": None,
                "question": req.get("question") or (req.get("params", {}).get("question") if isinstance(req.get("params"), dict) else None),
                "edited": False,
            }
            out.append(row)
        scanned += 1
        if scanned >= 500:  # hard bound: audit is an index, not an archive
            break

    out.sort(key=lambda r: (r.get("created") or 0, r.get("seq") or 0), reverse=True)

    if kinds:
        out = [r for r in out if r["kind"] in kinds]
    if q_l:
        def matches(r: dict) -> bool:
            blob = " ".join([r.get("task") or "", r.get("action") or "",
                             r.get("url") or "", r.get("comment") or "",
                             r.get("question") or "",
                             " ".join(r.get("reasons") or [])])
            return q_l in blob.lower()
        out = [r for r in out if matches(r)]

    total = len(out)
    page = out[cursor:cursor + max(1, limit)]
    return {"entries": page, "total": total, "next_cursor":
            cursor + len(page) if cursor + len(page) < total else None}


# --------------------------------------------------------------------- export
def export_jsonl_rows(session_id: str):
    """Raw run-log lines for one session (falls back to a summary row)."""
    path = None
    try:
        path = _log_path(session_id)
    except FileNotFoundError:
        pass
    if path is not None:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if line:
                    yield line
        return
    for entry in lazypcuser.read_history():
        if entry.get("id") == session_id:
            yield json.dumps(entry, ensure_ascii=False)
            return


def export_csv_for_sessions(sessions: list[Any]) -> str:
    """Live Session objects (search rows) -> CSV text with the same columns."""
    cols = ["id", "status", "task", "created", "finished", "steps",
            "result_text", "error", "persistent_profile", "pool_mode",
            "pool_incidents"]
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(cols)
    for s in sessions:
        pool = getattr(s, "pool", None) or {}
        created = getattr(s, "created", None)
        finished = getattr(s, "finished", None)
        writer.writerow([
            getattr(s, "id", ""),
            getattr(s, "status", ""),
            getattr(s, "task", ""),
            datetime.fromtimestamp(created, tz=timezone.utc).isoformat() if created else "",
            datetime.fromtimestamp(finished, tz=timezone.utc).isoformat() if finished else "",
            len(getattr(s, "events", []) or []),
            (getattr(s, "result_text", None) or ""),
            (getattr(s, "error", None) or ""),
            "yes" if getattr(s, "persistent_profile", False) else "no",
            (pool.get("mode") if isinstance(pool, dict) else "") or "",
            len((pool.get("incidents") if isinstance(pool, dict) else []) or []),
        ])
    return buf.getvalue()


def export_csv(rows: list[dict]) -> str:
    """History index rows -> CSV text (one row per session)."""
    cols = ["id", "status", "task", "created", "finished", "steps",
            "result_text", "error", "persistent_profile", "pool_mode",
            "pool_incidents"]
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(cols)
    for r in rows:
        pool = r.get("pool") or {}
        created = r.get("created")
        finished = r.get("finished")
        writer.writerow([
            r.get("id", ""),
            r.get("status", ""),
            r.get("task", ""),
            datetime.fromtimestamp(created, tz=timezone.utc).isoformat() if created else "",
            datetime.fromtimestamp(finished, tz=timezone.utc).isoformat() if finished else "",
            r.get("steps", ""),
            r.get("result_text") or "",
            r.get("error") or "",
            "yes" if r.get("persistent_profile") else "no",
            pool.get("mode") or "",
            len(pool.get("incidents") or []),
        ])
    return buf.getvalue()


# ------------------------------------------------------------------ filtering
def filter_history(history: list[dict], status: str = "", q: str = "",
                   since: float | None = None, until: float | None = None,
                   site: str = "") -> list[dict]:
    """Apply the History-view filters to a newest-first history index."""
    q_l = (q or "").strip().lower()
    out = history
    if status:
        wanted = {s.strip() for s in status.split(",") if s.strip()}
        out = [e for e in out if e.get("status") in wanted]
    if since:
        out = [e for e in out if (e.get("created") or 0) >= since]
    if until:
        out = [e for e in out if (e.get("created") or 0) <= until]
    if site:
        s_l = site.strip().lower().removeprefix("www.")
        if s_l:
            matched = []
            for e in out:
                if s_l in (e.get("task") or "").lower():
                    matched.append(e)
                    continue
                if s_l in extract_sites(e.get("id", ""), cap=40):
                    matched.append(e)
            out = matched
    if q_l:
        matched = []
        for e in out:
            if q_l in (e.get("task") or "").lower():
                matched.append(e)
                continue
            if q_l in (e.get("result_text") or "").lower():
                matched.append(e)
                continue
            blob = " ".join(str(s) for s in extract_sites(e.get("id", ""), cap=40))
            if q_l in blob:
                matched.append(e)
        out = matched
    return out


# ----------------------------------------------------------- success stats --

# Statuses that count as a finished run vs. never-completed runs. `done`
# means the run reached its done card and passed result validation; the
# rest are ways a run can end without proving it accomplished the task.
_STAT_STATUSES = ("done", "error", "failed", "stopped", "cancelled",
                  "timeout")


def build_stats(history: list[dict], window_days: int = 30,
                top: int = 12) -> dict:
    """Aggregate finished runs into per-site x per-status success rates.

    The point (per the capability review): replace vibes with numbers. A site
    row shows how often runs targeting it actually finished, so recurring
    failure modes surface instead of hiding inside a single overall number.

    A run is attributed to the FIRST domain in its run log (the target site);
    runs with no attributable domain fall in the "other" row. Recent window
    (last N days) sits next to the all-time numbers because agent fixes make
    older rows stale. read_history() is re-read per call - no caching - so
    the endpoint never serves stale aggregates, and run-log parsing is the
    same bounded extract_sites() the History filters already use.
    """
    recent_cutoff = datetime.now(timezone.utc).timestamp() - max(1, window_days) * 86400

    # site -> status -> count. "other" catches runs with no first domain.
    sites: dict[str, dict[str, int]] = {}
    statuses_all: dict[str, int] = {}
    statuses_recent: dict[str, int] = {}

    for e in history:
        status = str(e.get("status") or "unknown")
        if status not in _STAT_STATUSES:
            continue
        statuses_all[status] = statuses_all.get(status, 0) + 1
        if (e.get("created") or 0) >= recent_cutoff:
            statuses_recent[status] = statuses_recent.get(status, 0) + 1

        first = None
        sites_list = extract_sites(e.get("id", ""), cap=40)
        if sites_list:
            first = sites_list[0]
        row = sites.setdefault(first or "other", {})
        row[status] = row.get(status, 0) + 1

    rows: list[dict] = []
    for site, by_status in sites.items():
        total = sum(by_status.values())
        done = by_status.get("done", 0)
        rows.append({
            "site": site,
            "total": total,
            "done": done,
            "by_status": dict(sorted(by_status.items(), key=lambda kv: -kv[1])),
            "success_rate": round(done / total, 3) if total else 0.0,
        })
    rows.sort(key=lambda r: -r["total"])

    t_all = sum(statuses_all.values())
    t_recent = sum(statuses_recent.values())
    return {
        "window_days": window_days,
        "totals": {
            "all": t_all,
            "recent": t_recent,
            "done_all": statuses_all.get("done", 0),
            "done_recent": statuses_recent.get("done", 0),
            "success_rate_all": round(statuses_all.get("done", 0) / t_all, 3) if t_all else 0.0,
            "success_rate_recent": round(statuses_recent.get("done", 0) / t_recent, 3) if t_recent else 0.0,
        },
        "sites": rows[:max(1, top)],
    }
