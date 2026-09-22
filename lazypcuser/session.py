"""Per-run session: event stream, approval gate, and history persistence."""
from __future__ import annotations

import asyncio
import json
import time
import uuid
from datetime import datetime, timezone
from typing import Any

import lazypcuser
from . import events, notify
from .gate import Decision

_FINAL_STATUSES = {"done", "error", "cancelled", "stopped"}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _sanitize(obj, _depth: int = 0) -> None:
    """Make an event payload JSON-safe in place (strings pass through)."""
    if _depth > 6:
        return
    if isinstance(obj, dict):
        for k, v in list(obj.items()):
            if isinstance(v, (dict, list, tuple)):
                _sanitize(v, _depth + 1)
            elif not isinstance(v, (str, int, float, bool)) and v is not None:
                obj[k] = str(v)
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            if isinstance(v, (dict, list, tuple)):
                _sanitize(v, _depth + 1)
            elif not isinstance(v, (str, int, float, bool)) and v is not None:
                obj[i] = str(v)


class ApprovalRequest:
    __slots__ = ("id", "kind", "action", "params", "decision", "url", "future", "created")

    def __init__(self, kind: str, action: str, params: dict,
                 decision: Decision, url: str = ""):
        self.id = uuid.uuid4().hex[:12]
        self.kind = kind          # "action" | "question"
        self.action = action
        self.params = params
        self.decision = decision
        self.url = url
        self.future: asyncio.Future | None = None
        self.created = time.time()


class Session:
    """Holds one agent run: live events, the pending approval, and its log file."""

    def __init__(self, session_id: str, task: str):
        self.id = session_id
        self.task = task
        self.status = "starting"   # starting|running|waiting|done|error|cancelled|stopped
        self.created = time.time()
        self.events: list[dict] = []
        self._cond = asyncio.Condition()
        self.approval: ApprovalRequest | None = None
        self.result_text: str | None = None
        self.error: str | None = None
        self.steps = 0
        self.agent: Any = None
        self.stop_requested = False
        self.watch_notes: list[str] = []  # stuck-run watchdog diagnostics, shown on session cards
        self._last_watch_comment = ""    # deny comment from the most recent watchdog intervention
        self._watchdog_stopped = False   # set when the stuck-run watchdog ends the run
        self.persistent_profile = False  # set by the runner when BROWSER_PROFILE_DIR is active
        self.pool_info: dict | None = None  # provenance: serial/parallel, tab, incidents
        self.attempt = 1                    # >1 after a browser-loss auto-retry
        self.log_path = lazypcuser.LOG_DIR / f"{session_id}.jsonl"

    # ------------------------------------------------------------------ events
    async def emit(self, kind: str, **payload) -> None:
        event = {"seq": len(self.events), "ts": _now_iso(), "kind": kind, **payload}
        _sanitize(event)
        self.events.append(event)
        try:
            with self.log_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(event, ensure_ascii=False) + "\n")
        except (OSError, TypeError, ValueError):
            # Logging must never break a run: one weird payload (a stray
            # coroutine, an unserializable object) used to kill the whole
            # session with "Object of type coroutine is not JSON serializable".
            # Retry with repr() fallbacks so the event still reaches the UI.
            try:
                with self.log_path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(event, ensure_ascii=False, default=repr) + "\n")
            except Exception:
                pass
        async with self._cond:
            self._cond.notify_all()
        # Notify external listeners (tray app) - sync, best-effort, never
        # allowed to break a run.
        notify.fire(self.id, kind, event)
        # Server-wide lifecycle feed: a small subset of each session's events
        # goes to the global bus so every open UI tab can react (auto-follow a
        # queue advance, flag "needs approval") without setInterval polling.
        try:
            # NB: no `seq=` here - the bus owns its own monotonic seq; the
            # session's per-event seq only means anything on the session's
            # own SSE stream.
            if kind == "status":
                events.publish("session_status", session_id=self.id,
                               status=payload.get("status", ""))
            elif kind in ("approval_request", "question"):
                events.publish("session_event", session_id=self.id,
                               event_kind=kind,
                               action=payload.get("action", ""))
            elif kind in _FINAL_STATUSES:
                events.publish("session_status", session_id=self.id,
                               status=kind)
        except Exception:
            pass  # the global feed must never break a run

    async def wait_for_events(self, after_seq: int) -> None:
        """Block until a new event appears (or a short timeout for SSE keepalive)."""
        async with self._cond:
            if len(self.events) > after_seq or self.status in _FINAL_STATUSES:
                return
            try:
                await asyncio.wait_for(self._cond.wait(), timeout=20)
            except asyncio.TimeoutError:
                pass

    # ---------------------------------------------------------------- snapshot
    def snapshot(self, after: int = 0) -> dict:
        return {
            "id": self.id,
            "task": self.task,
            "status": self.status,
            "created": self.created,
            "steps": self.steps,
            "next_seq": len(self.events),
            "result_text": self.result_text,
            "error": self.error,
            "events": self.events[after:],
            "approval": self.approval_payload(),
            "persistent_profile": bool(getattr(self, "persistent_profile", False)),
            "attempt": int(getattr(self, "attempt", 1) or 1),
            "watch_notes": list(getattr(self, "watch_notes", []) or []),
        }

    def approval_payload(self) -> dict | None:
        req = self.approval
        if not req:
            return None
        return {
            "approval_id": req.id,
            "kind": req.kind,
            "action": req.action,
            "params": req.params,
            "url": req.url,
            "risk": req.decision.risk.label,
            "reasons": req.decision.reasons,
            "key_type": req.decision.key_type,
            "age_seconds": round(time.time() - req.created, 1),
        }

    def summary(self) -> dict:
        return {
            "id": self.id, "task": self.task, "status": self.status,
            "created": self.created, "steps": self.steps,
            "result_text": self.result_text, "error": self.error,
            "attempt": int(getattr(self, "attempt", 1) or 1),
        }

    def history_summary(self) -> dict:
        entry = {
            "id": self.id, "task": self.task, "status": self.status,
            "created": self.created, "finished": time.time(), "steps": self.steps,
            "result_text": self.result_text, "error": self.error,
            "persistent_profile": bool(getattr(self, "persistent_profile", False)),
            "log": str(self.log_path),
        }
        # Pool provenance: which window/tab ran this, and what the pool had to
        # recover while it ran (relaunches, CDP drops, cleanup failures).
        info = getattr(self, "pool_info", None)
        if info:
            entry["pool"] = info
        attempt = int(getattr(self, "attempt", 1) or 1)
        if attempt > 1:
            entry["attempt"] = attempt
        return entry

    # ----------------------------------------------------------- approval gate
    async def request_approval(self, kind: str, action: str, params: dict,
                               decision: Decision, url: str = "") -> dict:
        """Pause the agent until the human answers. Returns the verdict dict:
        {"action": "approve"|"deny"|"cancel"|"reply", "params": ..., "comment": ..., "reply": ...}
        """
        req = ApprovalRequest(kind, action, params, decision, url)
        self.approval = req
        self.status = "waiting"
        if kind == "question":
            await self.emit("question", approval_id=req.id,
                            question=str(params.get("question", "")))
        else:
            await self.emit("approval_request", approval_id=req.id, action=action,
                            params=params, url=url, risk=decision.risk.label,
                            reasons=decision.reasons, key_type=decision.key_type)

        loop = asyncio.get_running_loop()
        req.future = loop.create_future()
        # Approval cards (kind="action") wait for the human with no timeout:
        # the whole point of this app is that the agent pauses indefinitely
        # while you are away; the amber tray icon says it is waiting. The old
        # 5-minute auto-cancel turned every unanswered - or asleep-at-the-wheel
        # - approval into a dead run. `done` cards are included: cancelling a
        # finished task discarded its result and made good runs look broken.
        # Only security questions could ever need a cap, and even those are
        # safer waiting than dying: a dead session re-runs the whole task.
        try:
            verdict = await req.future
        finally:
            self.approval = None  # clear the card even if the wait is cancelled

        detail = ""
        if verdict.get("action") == "reply":
            # Never write the human's reply into the event stream/log: ask_user
            # is commonly used for passwords and one-time codes.
            detail = f"<{len(verdict.get('reply', '') or '')} characters, hidden>"
        await self.emit("approval_result", approval_id=req.id,
                        decision=verdict.get("action", "cancel"),
                        comment="" if kind == "question" else verdict.get("comment", ""),
                        reply_hidden=detail if kind == "question" else None,
                        edited=bool(verdict.get("params")))
        self.status = "running"
        return verdict

    def resolve_approval(self, approval_id: str, verdict: dict) -> bool:
        req = self.approval
        if not req or req.id != approval_id:
            return False
        if req.future is None or req.future.done():
            return False
        req.future.set_result(verdict)
        return True
