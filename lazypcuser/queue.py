"""FIFO task queue: line up tasks, the agent works through them.

Default: one agent session at a time (browsers are heavy and the
persistent-profile mode requires exclusivity anyway). Opt-in parallel mode
(PARALLEL_TABS=2..3, no BROWSER_PROFILE_DIR): up to N tasks run at once, each
in its own tab of the shared window - the pool decides how much capacity is
free, so the queue and the browser can never disagree. Each queued task is
started through the same `start_session` path as a normal run, so every
approval gate (per task), log, history entry, and tray toast works identically.

The queue survives server restarts: it is persisted to logs/queue.json after
every change; a task that was mid-run when the server died is marked as
interrupted.
"""
from __future__ import annotations

import asyncio
import json
import time
import uuid
from dataclasses import dataclass
from dataclasses import fields as fields_of
from typing import Any, Callable

import lazypcuser
from . import events
from .runner import start_session

_QUEUE_FILE = lazypcuser.DATA_DIR / "queue.json"
_KEEP_RECENT_FINISHED = 5  # clear-finished keeps the N most recent for reference

_STATUS_MAP = {  # session.status -> queue item status
    "done": "done",
    "error": "failed",
    "stopped": "cancelled",
    "cancelled": "cancelled",
}


@dataclass
class QueueItem:
    id: str
    task: str
    added: float
    status: str = "queued"  # queued|running|done|failed|cancelled
    session_id: str | None = None
    result_text: str | None = None
    error: str | None = None
    finished: float | None = None

    def as_dict(self) -> dict:
        return {
            "id": self.id, "task": self.task, "added": self.added,
            "status": self.status, "session_id": self.session_id,
            "result_text": self.result_text, "error": self.error,
            "finished": self.finished,
        }


class TaskQueue:
    def __init__(self, free_capacity_fn: Callable[[], int] | None = None) -> None:
        self.items: list[QueueItem] = []
        self.session_sink: Callable[[Any], None] | None = None  # registers live sessions
        self._worker: asyncio.Task | None = None
        # Live waits for running items (parallel mode keeps several at once).
        # The set holds strong references so tasks can't be garbage-collected.
        self._tasks: set[asyncio.Task] = set()
        # Capacity source (injectable for tests; default: the shared pool).
        self._free_capacity_fn = free_capacity_fn or _pool_free_capacity
        # Worker gate: while paused, _fan_out starts nothing - queued items
        # wait (even ones added while paused). Persisted across restarts.
        self.paused = False
        self._load()

    # ------------------------------------------------------------ persistence
    def _load(self) -> None:
        try:
            raw = json.loads(_QUEUE_FILE.read_text(encoding="utf-8"))
            # v2 format: {"items": [...], "paused": bool}; v1 was a bare list
            # of items (paused did not exist) - read both.
            if isinstance(raw, dict):
                items_raw = raw.get("items", [])
                self.paused = bool(raw.get("paused", False))
            else:
                items_raw = raw
            fields = {f.name for f in fields_of(QueueItem)}
            for d in items_raw:
                if not isinstance(d, dict):
                    continue
                # Ignore unknown/extra fields from newer or older versions
                # instead of failing the whole load and losing the queue.
                item = QueueItem(**{k: v for k, v in d.items() if k in fields})
                if item.status == "running":
                    item.status = "cancelled"
                    item.error = "interrupted by server restart"
                self.items.append(item)
        except (OSError, ValueError, TypeError):
            self.items = []

    def _save(self) -> None:
        try:
            _QUEUE_FILE.write_text(
                json.dumps({"items": [i.as_dict() for i in self.items],
                            "paused": self.paused}, indent=1),
                encoding="utf-8")
        except OSError:
            pass

    # ---------------------------------------------------------------- public
    def add(self, task_text: str) -> QueueItem:
        item = QueueItem(id=uuid.uuid4().hex[:10], task=task_text, added=time.time())
        self.items.append(item)
        self._save()
        events.publish("queue_changed", item_id=item.id, status="queued",
                       task=task_text[:200])
        self._kick()
        return item

    def add_many(self, tasks: list[str]) -> list[QueueItem]:
        """Batch paste: one save, one event, one worker kick for the lot."""
        now = time.time()
        items = [QueueItem(id=uuid.uuid4().hex[:10], task=t, added=now + n * 1e-6)
                 for n, t in enumerate(tasks)]
        self.items.extend(items)
        self._save()
        if items:
            events.publish("queue_changed", item_id=items[0].id, status="queued",
                           count=len(items))
        self._kick()
        return items

    def remove(self, item_id: str) -> bool:
        for i, item in enumerate(self.items):
            if item.id == item_id and item.status == "queued":
                self.items.pop(i)
                self._save()
                return True
        return False

    def clear(self) -> int:
        """Drop all queued (not running/finished) items. Returns how many."""
        before = len(self.items)
        self.items = [i for i in self.items if i.status != "queued"]
        removed = before - len(self.items)
        self._save()
        if removed:
            events.publish("queue_changed", action="cleared", removed=removed)
        return removed

    def clear_finished(self, keep: int | None = None) -> dict:
        """Drop every FINISHED item (done/failed/cancelled), keep queued and
        running ones. The queue list is a working view, not an archive - the
        durable record of finished tasks lives in History (session_history
        + run logs), so pruning loses nothing.

        `keep` preserves the N most recent finished items (default:
        _KEEP_RECENT_FINISHED, 0 keeps none). Returns {removed, kept} for
        the UI toast.
        """
        n = _KEEP_RECENT_FINISHED if keep is None else max(0, keep)
        before = len(self.items)
        finished = [i for i in self.items
                    if i.status in ("done", "failed", "cancelled")]
        kept_ids: set = set()
        # guard: finished[-0:] would be the WHOLE list, not the last zero
        for item in (finished[-n:] if n else []):
            kept_ids.add(item.id)
        self.items = [i for i in self.items
                      if i.status not in ("done", "failed", "cancelled")
                      or i.id in kept_ids]
        removed = before - len(self.items)
        self._save()
        if removed:
            events.publish("queue_changed", action="pruned",
                           removed=removed, kept=len(kept_ids))
        return {"removed": removed, "kept": len(kept_ids)}

    # ----------------------------------------------------- power features
    def set_paused(self, paused: bool) -> None:
        """Pause/resume the worker: paused, _fan_out starts nothing, so queued
        items wait (running items keep running to their natural end)."""
        if self.paused == paused:
            return
        self.paused = paused
        self._save()
        events.publish("queue_changed", worker="paused" if paused else "resumed")

    def reorder(self, ordered_ids: list[str]) -> int:
        """Reorder the queued items to match `ordered_ids` (drag & drop).

        Only queued items participate; unknown ids go last in payload order;
        running/finished items keep their positions. Returns how many queued
        items were reordered."""
        rank = {aid: n for n, aid in enumerate(ordered_ids)}
        queued = [i for i in self.items if i.status == "queued"]
        if not queued:
            return 0
        known = sorted((i for i in queued if i.id in rank),
                       key=lambda i: rank[i.id])
        unknown = [i for i in queued if i.id not in rank]
        new_order = known + unknown  # deque for the position-preserving rebuild
        from collections import deque
        order = deque(new_order)
        out = []
        for it in self.items:
            out.append(order.popleft() if it.status == "queued" else it)
        self.items = out
        self._save()
        events.publish("queue_changed", item_id=ordered_ids[0] if ordered_ids else None,
                       status="reordered", count=len(new_order))
        return len(new_order)

    def retry_failed(self, item_id: str | None = None) -> list[QueueItem]:
        """Re-queue failed items (all of them, or just `item_id`), resetting
        their attempt state. Runs go through the normal start path again."""
        out = []
        for item in self.items:
            if item.status != "failed":
                continue
            if item_id is not None and item.id != item_id:
                continue
            item.status = "queued"
            item.session_id = None
            item.result_text = None
            item.error = None
            item.finished = None
            out.append(item)
        if out:
            self._save()
            events.publish("queue_changed", item_id=out[0].id, status="requeued",
                           count=len(out))
            self._kick()
        return out

    def update_task(self, item_id: str, task_text: str) -> QueueItem:
        """Edit a queued item's task text (inline editing in the UI).

        Only not-yet-started items may change: a running item's text is what
        the agent is already executing. Raises KeyError for unknown ids and
        ValueError for non-queued items.
        """
        for item in self.items:
            if item.id == item_id:
                if item.status != "queued":
                    raise ValueError(
                        f"only queued items can be edited (this one is {item.status})")
                old = item.task
                item.task = task_text
                self._save()
                events.publish("queue_changed", item_id=item_id, status="edited",
                               task=task_text[:200], previous=old[:200])
                return item
        raise KeyError(item_id)

    def snapshot(self) -> list[dict]:
        return [i.as_dict() for i in self.items]

    def has_work(self) -> bool:
        return any(i.status in ("queued", "running") for i in self.items)

    # ---------------------------------------------------------------- worker
    def _kick(self) -> None:
        if self._worker is None or self._worker.done():
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                return  # imported outside a loop (e.g. tests); first add() re-kicks
            self._worker = loop.create_task(self._run_loop())

    async def _run_loop(self) -> None:
        """Start queued items while the pool has free capacity, then replace
        each finishing item with the next queued one.

        Serial mode: identical to the old behavior - exactly one item runs at
        a time. Parallel mode (PARALLEL_TABS>=2): up to N items run at once,
        each in its own tab of the shared window.
        """
        while True:
            item = None
            try:
                self._fan_out()
                queued = [i for i in self.items if i.status == "queued"]
                if not self._tasks:
                    if not queued:
                        return  # nothing running, nothing startable: worker exits
                    # Queued items exist but the browser is held elsewhere
                    # (direct task, profile lock): poll until capacity frees.
                    await asyncio.sleep(1.0)
                    continue
                done, _ = await asyncio.wait(
                    self._tasks, return_when=asyncio.FIRST_COMPLETED)
                for t in done:
                    self._tasks.discard(t)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # The worker must survive ANY per-item crash: an unhandled
                # exception here kills the whole queue loop, so every later
                # task silently sits in 'queued' forever.
                import logging
                logging.getLogger(__name__).error(
                    "queue worker: item crashed, continuing (%s)", exc)
                try:
                    if item is not None and item.status == "running":
                        item.status = "failed"
                        item.error = f"{type(exc).__name__}: {exc}"
                        item.finished = time.time()
                        self._save()
                except Exception:
                    pass

    # ------------------------------------------------------- parallel worker
    def _running_count(self) -> int:
        return sum(1 for i in self.items if i.status == "running")

    def _free_capacity(self) -> int:
        """How many more queue items may start right now (pool is the truth)."""
        cap = self._free_capacity_fn() - self._running_count()
        return max(0, cap)

    def _fan_out(self) -> int:
        """Start as many queued items as there is free capacity.

        The pause gate lives here: paused means no NEW items start, while
        running ones run to their natural end."""
        if self.paused:
            return 0
        started = 0
        while self._free_capacity() > 0:
            item = next((i for i in self.items if i.status == "queued"), None)
            if item is None:
                break
            item.status = "running"
            self._save()
            events.publish("queue_changed", item_id=item.id, status="running",
                           task=item.task[:200])
            session = self._start_item(item)
            if session is None:
                events.publish("queue_changed", item_id=item.id, status="failed")
                continue  # start failed (already marked failed); try the next
            task = asyncio.create_task(self._wait_session(session, item))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
            started += 1
        return started

    def _start_item(self, item: "QueueItem"):
        try:
            session = start_session(item.task)
        except Exception as exc:
            item.status = "failed"
            item.error = f"could not start: {type(exc).__name__}: {exc}"
            item.finished = time.time()
            self._save()
            return None
        item.session_id = session.id
        events.publish("queue_changed", item_id=item.id, status="running",
                       session_id=session.id, task=item.task[:200])
        if self.session_sink is not None:
            self.session_sink(session)
        return session

    async def _wait_session(self, session, item: "QueueItem") -> None:
        """Await one session task and finalize its queue item."""
        task_ref = session.task_ref
        try:
            await task_ref
        except asyncio.CancelledError:
            pass  # stop requested inside the session; status already final
        except Exception as exc:  # task crashed without setting status
            item.status = "failed"
            item.error = f"{type(exc).__name__}: {exc}"

        if item.status in ("running", "queued"):
            # 'waiting' is a legal session status too (agent paused at the
            # approval gate when a stop landed): the old _STATUS_MAP lookup
            # raised KeyError here and killed the whole queue worker. Unknown
            # statuses now fail THAT item instead of the whole queue.
            item.status = _STATUS_MAP.get(session.status, "failed")
            item.result_text = session.result_text
            item.error = session.error
        item.finished = time.time()
        self._save()
        events.publish("queue_changed", item_id=item.id, status=item.status,
                       session_id=item.session_id or None)
        events.publish("history_changed", session_id=item.session_id or None,
                       reason="queue_item_finished")


def _pool_free_capacity() -> int:
    """Free parallel slots in the shared browser pool (the single source of
    truth for how many tasks may run at once; 1 in serial mode)."""
    from .browserpool import pool
    slots = pool._parallel_slots()
    if slots <= 1:
        # Serial: one at a time, and never while a direct task holds the
        # browser (the pool lock is the serialized resource).
        return 0 if pool._lock.locked() else 1
    return max(0, slots - pool.active_slots)


queue = TaskQueue()
