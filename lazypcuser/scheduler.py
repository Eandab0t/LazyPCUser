"""Scheduled tasks (the Cowork-style "work that continues without you").

A schedule is a task text plus a cadence. The scheduler loop wakes every
_TICK seconds, finds enabled schedules whose next_run has arrived, enqueues
the task into the durable TaskQueue (same pipeline as a hand-typed task:
gate, approvals, watchdog, history - nothing is bypassed), then advances
next_run. Every enqueue publishes queue_changed, so the UI live feed shows
scheduled starts exactly like manual ones.

Persistence: logs/schedules.json (durable across restarts).

Catch-up semantics: if the server was OFF when a run was due (laptop
asleep, app closed), the run is late by hours or days. Firing it once on
the next tick after startup is the useful behavior (a missed "daily at
08:00" should still run at 09:14); firing it N times for N missed periods
is not. So a late run fires exactly once, then next_run advances normally.
Set DISABLE_SCHEDULER=1 to keep the loop off entirely (tests, debugging).
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import uuid

import lazypcuser
from . import events

CADENCES = ("hourly", "daily", "weekly")
_DOW = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_TICK = 20  # seconds between scheduler wake-ups


def data_file():
    """Path resolved at call time so tests can redirect lazypcuser.DATA_DIR."""
    return lazypcuser.DATA_DIR / "schedules.json"


# ------------------------------------------------------------- cadence math
def parse_time(s: str) -> _dt.time:
    """'HH:MM' -> time. Raises ValueError with a readable message."""
    parts = (s or "").strip().split(":")
    if len(parts) != 2 or not all(p.isdigit() for p in parts):
        raise ValueError(f"time must be HH:MM, got {s!r}")
    hh, mm = int(parts[0]), int(parts[1])
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        raise ValueError(f"time out of range: {s!r}")
    return _dt.time(hh, mm)


def next_run(cadence: str, *, time_str: str = "", weekday: str = "",
             base: _dt.datetime | None = None) -> _dt.datetime:
    """The next fire time AFTER `base` (strictly in the future) for a cadence."""
    now = base or _dt.datetime.now()
    if cadence == "hourly":
        return now + _dt.timedelta(hours=1)
    t = parse_time(time_str)
    cand = now.replace(hour=t.hour, minute=t.minute, second=0, microsecond=0)
    if cand <= now:
        cand += _dt.timedelta(days=1)
    if cadence == "weekly":
        want = _DOW.index((weekday or "mon").lower()[:3])
        while cand.weekday() != want:
            cand += _dt.timedelta(days=1)
    return cand


def validate(task: str, cadence: str, time_str: str = "",
             weekday: str = "") -> None:
    """Raise ValueError on anything the API should reject."""
    if not (task or "").strip():
        raise ValueError("task text is required")
    if cadence not in CADENCES:
        raise ValueError(f"cadence must be one of {', '.join(CADENCES)}")
    if cadence in ("daily", "weekly"):
        parse_time(time_str)  # raises with a readable message
    if cadence == "weekly" and (weekday or "").lower()[:3] not in _DOW:
        raise ValueError(f"weekday must be one of {', '.join(_DOW)}")


# -------------------------------------------------------------------- store
class ScheduleStore:
    """In-memory list of schedules backed by schedules.json (whole-file write,
    same convention as queue.json - small files, low write rate)."""

    def __init__(self) -> None:
        self.schedules: list[dict] = []
        self._load()

    # -- persistence
    def _load(self) -> None:
        f = data_file()
        if f.exists():
            try:
                raw = json.loads(f.read_text(encoding="utf-8"))
                if isinstance(raw, list):
                    self.schedules = raw
            except Exception:
                self.schedules = []

    def _save(self) -> None:
        data_file().write_text(
            json.dumps(self.schedules, indent=2, ensure_ascii=False),
            encoding="utf-8")

    # -- CRUD (called from API endpoints)
    def list(self) -> list[dict]:
        return sorted(self.schedules, key=lambda s: (not s.get("enabled", True),
                                                     s.get("next_run") or "z"))

    def create(self, task: str, cadence: str, time_str: str = "",
               weekday: str = "", enabled: bool = True) -> dict:
        validate(task, cadence, time_str, weekday)
        now = _dt.datetime.now()
        sched = {
            "id": uuid.uuid4().hex[:10],
            "task": task.strip(),
            "cadence": cadence,
            "time": (time_str if cadence in ("daily", "weekly") else ""),
            "weekday": (weekday.lower()[:3] if cadence == "weekly" else ""),
            "enabled": bool(enabled),
            "created": now.isoformat(timespec="seconds"),
            "next_run": (next_run(cadence, time_str=time_str, weekday=weekday,
                                  base=now).isoformat(timespec="seconds")
                         if enabled else None),
            "last_run": None,
            "runs": 0,
        }
        self.schedules.append(sched)
        self._save()
        events.publish("schedule_changed", action="created", id=sched["id"])
        return sched

    def get(self, sid: str) -> dict | None:
        return next((s for s in self.schedules if s.get("id") == sid), None)

    def delete(self, sid: str) -> bool:
        before = len(self.schedules)
        self.schedules = [s for s in self.schedules if s.get("id") != sid]
        if len(self.schedules) == before:
            return False
        self._save()
        events.publish("schedule_changed", action="deleted", id=sid)
        return True

    def set_enabled(self, sid: str, enabled: bool) -> dict | None:
        sched = self.get(sid)
        if sched is None:
            return None
        sched["enabled"] = bool(enabled)
        sched["next_run"] = (
            next_run(sched["cadence"], time_str=sched.get("time", ""),
                     weekday=sched.get("weekday", "")).isoformat(
                         timespec="seconds")
            if enabled else None)
        self._save()
        events.publish("schedule_changed", action="enabled" if enabled
                       else "disabled", id=sid)
        return sched

    def run_now(self, sid: str, enqueue) -> dict | None:
        """Fire a schedule immediately (user click) without touching cadence."""
        sched = self.get(sid)
        if sched is None:
            return None
        item = enqueue(sched["task"])
        sched["last_run"] = _dt.datetime.now().isoformat(timespec="seconds")
        sched["runs"] = int(sched.get("runs", 0)) + 1
        self._save()
        events.publish("schedule_changed", action="run_now", id=sid)
        return {"schedule": sched, "item_id": item.id}

    # -- the tick (called from the async loop; also directly from tests)
    def tick(self, now: _dt.datetime | None = None,
             enqueue=None) -> list[str]:
        """Enqueue every due, enabled schedule exactly once and advance it.

        `enqueue` is TaskQueue.add (injectable for tests). Returns the ids
        of schedules that fired.
        """
        if enqueue is None:
            from .queue import queue as _queue  # late import avoids a cycle
            enqueue = _queue.add
        now = now or _dt.datetime.now()
        fired: list[str] = []
        for sched in self.schedules:
            if not sched.get("enabled", True):
                continue
            nr = sched.get("next_run")
            if not nr:
                continue
            try:
                due = _dt.datetime.fromisoformat(nr)
            except (ValueError, TypeError):
                sched["next_run"] = None  # unparseable: never loop on it
                continue
            if due > now:
                continue
            # Duplicate guard: if the same task text is already queued or
            # running (the last fire hasn't drained yet), skip this period.
            # An hourly "check grades" whose run takes 70 minutes must not
            # stack a second copy while the first is still going.
            owner = getattr(enqueue, "__self__", enqueue)
            # Only queued/running work blocks a fire: a finished item with the
            # same text must not stop the schedule from running again.
            pending = {getattr(i, "task", "") for i in getattr(owner, "items", ())
                       if getattr(i, "status", "") in ("queued", "running")}
            if sched["task"] in pending:
                continue
            try:
                enqueue(sched["task"])
            except Exception:
                continue  # queue refused (paused workers still accept; only
                          # hard failures land here); retry next tick
            sched["last_run"] = now.isoformat(timespec="seconds")
            sched["runs"] = int(sched.get("runs", 0)) + 1
            sched["next_run"] = next_run(
                sched["cadence"], time_str=sched.get("time", ""),
                weekday=sched.get("weekday", ""), base=now
            ).isoformat(timespec="seconds")
            fired.append(sched["id"])
        if fired:
            self._save()
            events.publish("schedule_changed", action="fired", fired=len(fired))
        return fired


store = ScheduleStore()


# --------------------------------------------------------------- async loop
async def _loop() -> None:
    import asyncio
    while True:
        try:
            store.tick()
        except Exception:
            import logging
            logging.getLogger(__name__).exception("scheduler tick failed")
        await asyncio.sleep(_TICK)


def start() -> "object":
    """Start the scheduler loop unless DISABLE_SCHEDULER=1. Returns the task
    (or None) so lifespan can cancel it on shutdown."""
    import asyncio
    if os.environ.get("DISABLE_SCHEDULER") == "1":
        return None
    return asyncio.create_task(_loop())


async def stop(task) -> None:
    import asyncio
    if task is None:
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
