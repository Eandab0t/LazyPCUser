"""Weekly flakiness report: group pool recoveries by kind and affected domains.

Data sources (all under lazypcuser.DATA_DIR = logs/):
  pool_events.jsonl   - pool lifecycle events (one JSON object per line)
  runs/<sid>.jsonl    - per-session event logs (contain `url` payloads)
  session_history.json- session id -> task text (for the summary table)

Correlation: a recovery event with a `session` id points straight at the
affected task. Events without one (older format) are attributed by TIME: the
session whose run log overlaps the event timestamp (the browser is shared, so
whichever task was live when the window died is the affected one - and in
parallel mode that may be several).

Everything is read-only and stdlib-only; the report is a stable shape so it
can be emailed/pasted or consumed by other tooling.
"""
from __future__ import annotations

import json
import re
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import lazypcuser

# Recovery-worthy kinds (the pool's own warn set) plus a couple of adjacent
# lifecycle kinds that answer "how flaky was the week" (windows churned).
RECOVERY_KINDS = frozenset({
    "launch_retry", "launch_failed", "relaunch_failed",
    "external_close_relaunch", "session_discarded",
    "browser_lost", "task_retry", "cleanup_failed",
})
_CHURN_KINDS = frozenset({"window_opened", "task_started", "task_released"})

_RUNS_DIR = "runs"
_SESSION_ID_RE = re.compile(r"^[0-9a-f]{6,16}$")  # run-log filenames, not tray/vision tests

# Domain-looking tokens inside search queries/task text ("search flights on
# kayak.com prices"). Conservative TLD list: better to miss than to invent.
_QUERY_DOMAIN_RE = re.compile(
    r'''(?:^|[\s(\["'])([a-z0-9][a-z0-9-]{1,61}\.(?:com|net|org|io|co|dev|app|info|de|uk|me|tv))(?:$|[\s)\]"',.;:!?])''',
    re.IGNORECASE)

# Kinds whose detail carries an `error` string worth surfacing verbatim.
_ERROR_BEARING = frozenset({
    "launch_failed", "relaunch_failed", "browser_lost", "cleanup_failed",
    "session_discarded",
})


def _parse_ts(ts: str) -> float | None:
    """pool_events timestamps are local-time 'YYYY-MM-DDTHH:MM:SS'."""
    try:
        return time.mktime(time.strptime(ts, "%Y-%m-%dT%H:%M:%S"))
    except (ValueError, TypeError):
        return None


def _domain(url: str) -> str | None:
    """Registrable-ish domain from a URL ('https://a.b.example.com/x' ->
    'example.com'). Returns None for non-http(s) / junk."""
    if not isinstance(url, str) or not url.strip():
        return None
    try:
        host = (urlsplit(url.strip()).hostname or "").lower()
    except ValueError:
        return None
    if not host or host in ("about:blank", "localhost", "127.0.0.1"):
        return None
    parts = host.split(".")
    if len(parts) >= 2 and parts[-1].isalpha() and len(parts[-1]) >= 2:
        return ".".join(parts[-2:])
    return host or None


def _domains_from_run_log(path: Path) -> set[str]:
    """Every domain the session touched (approval URLs, navigate params,
    search queries, extracted-result URLs)."""
    domains: set[str] = set()
    try:
        fh = path.open(encoding="utf-8")
    except OSError:
        return domains
    with fh:
        for line in fh:
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            candidates: list[Any] = [ev.get("url")]
            params = ev.get("params")
            if isinstance(params, dict):
                candidates.append(params.get("url"))
                q = params.get("query")
                if isinstance(q, str):
                    # Searches often name the site: pull domain-looking
                    # tokens out of the query text.
                    for token in _QUERY_DOMAIN_RE.findall(q):
                        d = _domain(f"http://{token}")
                        if d:
                            domains.add(d)
            res = ev.get("result")
            if isinstance(res, str):
                candidates.append(res)
            for cand in candidates:
                if isinstance(cand, str) and cand.startswith("http"):
                    d = _domain(cand)
                    if d:
                        domains.add(d)
    return domains


def _session_time_window(path: Path) -> tuple[float, float]:
    """(first_event_ts, last_file_ts) for run-log time-overlap attribution."""
    first: float | None = None
    try:
        with path.open(encoding="utf-8") as fh:
            for line in fh:
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                t = _parse_ts(ev.get("ts", ""))
                if t is not None:
                    first = t
                    break
        return (first if first is not None else 0.0, path.stat().st_mtime)
    except OSError:
        return (0.0, 0.0)


def build_report(days: int = 7, data_dir: Path | None = None,
                 now: float | None = None) -> dict:
    """Compute the weekly flakiness report as a plain dict.

    The dict is the stable contract: render_markdown() and callers (API,
    scheduled job, tests) all work from it.
    """
    root = Path(data_dir) if data_dir else lazypcuser.DATA_DIR
    now = now if now is not None else time.time()
    window_start = now - days * 86400

    events_file = root / "pool_events.jsonl"
    events: list[dict] = []
    if events_file.exists():
        try:
            for line in events_file.open(encoding="utf-8"):
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                t = _parse_ts(ev.get("ts", ""))
                # Exclude too-old events AND future ones (clock-skewed
                # entries, or analysis runs with a shifted `now`).
                if t is None or t < window_start or t > now + 60:
                    continue
                ev["_t"] = t
                events.append(ev)
        except OSError:
            pass

    # ---- session index: id -> task text + domains + run window -----------
    history: dict[str, dict] = {}
    hist_file = root / "session_history.json"
    if hist_file.exists():
        try:
            for entry in json.loads(hist_file.read_text(encoding="utf-8")):
                if isinstance(entry, dict) and entry.get("id"):
                    history[str(entry["id"])] = entry
        except (OSError, ValueError):
            pass

    runs_dir = root / _RUNS_DIR
    sessions: dict[str, dict] = {}
    if runs_dir.exists():
        for path in runs_dir.glob("*.jsonl"):
            sid = path.stem
            if not _SESSION_ID_RE.match(sid):
                continue  # tray-hook-test.jsonl etc. are not sessions
            entry = history.get(sid, {})
            sessions[sid] = {
                "task": str(entry.get("task") or "(unknown task)")[:80],
                "status": entry.get("status"),
                "attempt": entry.get("attempt", 1),
                "log_path": path,
                "domains": _domains_from_run_log(path),
                "window": _session_time_window(path),
            }

    # ---- group recovery events by kind -----------------------------------
    by_kind: dict[str, list[dict]] = defaultdict(list)
    for ev in events:
        kind = ev.get("kind", "?")
        if kind in RECOVERY_KINDS:
            by_kind[kind].append(ev)

    # ---- attribute each recovery to session(s) + domains ------------------
    def _attribute(ev: dict) -> list[str]:
        sid = ev.get("session")
        if sid and sid in sessions:
            return [sid]
        if sid:  # id with no run log (crashed before logging) - still index it
            sessions.setdefault(sid, {
                "task": str(history.get(sid, {}).get("task") or "(no run log)")
                        [:80],
                "status": history.get(sid, {}).get("status"),
                "attempt": history.get(sid, {}).get("attempt", 1),
                "log_path": None, "domains": set(), "window": (0.0, 0.0)})
            return [sid]
        # Time-overlap fallback: every session live at the event's ts.
        t = ev["_t"]
        hits = [s for s, meta in sessions.items()
                if meta["window"][0] and meta["window"][0] <= t <= meta["window"][1]]
        return sorted(hits)[:5]  # cap: a wedged window can overlap many

    # session_id -> recovery counts (for the per-task table)
    session_recoveries: Counter = Counter()
    for kind, evs in by_kind.items():
        for ev in evs:
            for sid in _attribute(ev):
                session_recoveries[sid] += 1

    # ---- assemble ---------------------------------------------------------
    kind_rows = []
    for kind, evs in sorted(by_kind.items(), key=lambda kv: -len(kv[1])):
        sid_lists = [_attribute(ev) for ev in evs]
        aff_sids = sorted({s for lst in sid_lists for s in lst})
        aff_domains: Counter = Counter()
        for sid in aff_sids:
            for d in sessions[sid]["domains"]:
                aff_domains[d] += 1
        errors = [str(e.get("detail", {}).get("error", ""))[:120]
                  for e in evs if e.get("detail", {}).get("error")]
        kind_rows.append({
            "kind": kind,
            "count": len(evs),
            "first": evs[0].get("ts"),
            "last": evs[-1].get("ts"),
            "affected_sessions": aff_sids,
            "affected_tasks": [sessions[s]["task"] for s in aff_sids][:10],
            "domains": dict(aff_domains.most_common(10)),
            "sample_errors": sorted(set(errors))[:5],
        })

    domain_totals: Counter = Counter()
    for row in kind_rows:
        for d, c in row["domains"].items():
            domain_totals[d] += c

    churn = {k: sum(1 for e in events if e.get("kind") == k)
             for k in sorted(_CHURN_KINDS)}

    worst = sorted(session_recoveries.items(), key=lambda kv: -kv[1])[:10]
    per_task = [{
        "session_id": sid,
        "task": sessions[sid]["task"],
        "recoveries": n,
        "retried": bool(sessions[sid].get("attempt", 1) and sessions[sid]["attempt"] > 1),
        "domains": sorted(sessions[sid]["domains"])[:6],
    } for sid, n in worst]

    return {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now)),
        "window_days": days,
        "window_start": time.strftime("%Y-%m-%dT%H:%M:%S",
                                      time.localtime(window_start)),
        "total_recoveries": sum(len(v) for v in by_kind.values()),
        "recovery_kinds": kind_rows,
        "domain_totals": dict(domain_totals.most_common(15)),
        "per_task": per_task,
        "churn": churn,
        "task_count": sum(1 for e in events if e.get("kind") == "task_started"),
    }


def render_markdown(report: dict) -> str:
    """Render the report dict as the weekly markdown."""
    days = report["window_days"]
    lines: list[str] = []
    lines.append(f"# Browser-pool flakiness report "
                 f"({report['window_start']} .. {report['generated_at']})")
    lines.append("")
    lines.append(f"Window: last {days} day(s) - "
                 f"{report['task_count']} task run(s), "
                 f"{report['total_recoveries']} pool recovery event(s).")
    churn = report.get("churn", {})
    if churn:
        lines.append("")
        lines.append("Lifecycle: " + ", ".join(
            f"{k.replace('_', ' ')} x{n}" for k, n in churn.items() if n))
    lines.append("")

    if not report["recovery_kinds"]:
        lines.append("No pool recoveries in this window - the week was boring "
                     "(the best kind).")
        lines.append("")
        return "\n".join(lines)

    lines.append("## Recoveries by kind")
    lines.append("")
    lines.append("| kind | count | first | last |")
    lines.append("|---|---|---|---|")
    for row in report["recovery_kinds"]:
        lines.append(f"| `{row['kind']}` | {row['count']} | "
                     f"{row['first']} | {row['last']} |")
    lines.append("")

    lines.append("## Recoveries by affected domain")
    lines.append("")
    if report["domain_totals"]:
        lines.append("| domain | recovery hits |")
        lines.append("|---|---|")
        for d, c in report["domain_totals"].items():
            lines.append(f"| {d} | {c} |")
    else:
        lines.append("(No domains could be attributed - recoveries happened "
                     "while no task was running, e.g. the window closed while "
                     "idle.)")
    lines.append("")

    lines.append("## By kind, with affected tasks")
    lines.append("")
    for row in report["recovery_kinds"]:
        lines.append(f"### `{row['kind']}` x{row['count']}")
        if row["affected_tasks"]:
            for t in row["affected_tasks"][:5]:
                lines.append(f"- {t}")
        else:
            lines.append("- (no task was live; idle-window event)")
        if row["domains"]:
            lines.append(f"- domains: {', '.join(row['domains'])}")
        if row["sample_errors"]:
            lines.append(f"- errors: {'; '.join(row['sample_errors'][:3])}")
        lines.append("")

    if report["per_task"]:
        lines.append("## Most affected tasks")
        lines.append("")
        lines.append("| recoveries | task | retried | domains |")
        lines.append("|---|---|---|---|")
        for r in report["per_task"]:
            flag = "↻" if r["retried"] else ""
            lines.append(f"| {r['recoveries']}{flag} | {r['task']} | "
                         f"{'yes' if r['retried'] else 'no'} | "
                         f"{', '.join(r['domains']) or '-'} |")
        lines.append("")

    return "\n".join(lines)
