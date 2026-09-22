"""Phase-6 queue power-feature tests: pause/resume, reorder, retry, batch.

Run:  .venv/Scripts/python scripts/test_queue_features.py

No Ollama, no browser: TaskQueue runs against a fake capacity fn and a
stubbed start_session (monkeypatched on lazypcuser.queue), and persistence
goes to a temp queue.json (bound before the queue singleton is touched).
"""
from __future__ import annotations

import asyncio
import json
import shutil
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import lazypcuser  # noqa: E402

_tmp = Path(tempfile.mkdtemp(prefix="lpu-queuefeat-"))
lazypcuser.DATA_DIR = _tmp
lazypcuser.LOG_DIR = _tmp / "runs"
lazypcuser.LOG_DIR.mkdir(parents=True, exist_ok=True)

import lazypcuser.queue as qmod  # noqa: E402

qmod._QUEUE_FILE = _tmp / "queue.json"

from lazypcuser.queue import TaskQueue  # noqa: E402

PASS = True
PROBLEMS: list[str] = []


def check(cond: bool, label: str) -> None:
    global PASS
    print(("  ok: " if cond else "  FAIL: ") + label)
    if not cond:
        PASS = False
        PROBLEMS.append(label)


class FakeSession:
    """What start_session returns: enough surface for _wait_session.

    task_ref is a REAL task that resolves itself after a tiny delay, so
    _wait_session's `await task_ref` completes and the item finalizes done."""

    def __init__(self, sid: str, status: str = "done", delay: float = 0.05):
        self.id = sid
        self.status = status
        self.result_text = f"{sid} finished"
        self.error = None

        async def _run() -> None:
            await asyncio.sleep(delay)
            self.status = "done"

        self.task_ref = asyncio.get_running_loop().create_task(_run())


def make_queue(capacity: int = 1, delay: float = 0.05):
    """A queue with controllable capacity and instant fake sessions."""
    q = TaskQueue(free_capacity_fn=lambda: capacity)
    started: list[str] = []

    def fake_start(task: str):
        sid = f"s{len(started):03d}"
        started.append(sid)
        return FakeSession(sid, delay=delay)

    qmod.start_session = fake_start
    return q, started


async def stop(q: TaskQueue) -> None:
    """Best-effort teardown so no worker/item tasks outlive the test."""
    if q._worker and not q._worker.done():
        q._worker.cancel()
    for t in list(q._tasks):
        t.cancel()
    await asyncio.sleep(0)


def reset_file() -> None:
    qmod._QUEUE_FILE.write_text("", encoding="utf-8")


async def run(q: TaskQueue, seconds: float = 0.5) -> None:
    """Let the worker + item tasks process for a moment."""
    q._kick()
    await asyncio.sleep(seconds)


async def drain(q: TaskQueue, timeout: float = 5.0) -> None:
    """Wait until every item is out of queued/running (or timeout)."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        q._fan_out()
        if q._tasks:
            await asyncio.wait(set(q._tasks), timeout=0.2)
        if not any(i.status in ("queued", "running") for i in q.items):
            return
        await asyncio.sleep(0.05)


def persisted() -> dict:
    return json.loads(qmod._QUEUE_FILE.read_text(encoding="utf-8"))


async def test_batch_and_pause() -> None:
    print("1. batch paste + pause/resume")
    reset_file()
    q, started = make_queue()
    items = q.add_many(["task one", "task two", "task three"])
    check(len(items) == 3 and len(q.items) == 3, "add_many queues 3 items")
    check(all(i.status == "queued" for i in q.items), "batch items start queued")

    # Pausing before any start: nothing runs.
    q.set_paused(True)
    check(q.paused is True, "set_paused(True) flags the worker")
    await run(q, 0.4)
    check(not started, "paused worker starts nothing")
    check(all(i.status == "queued" for i in q.items), "items stay queued while paused")
    d = persisted()
    check(d.get("paused") is True, "pause persists to queue.json")

    # Items added while paused must wait too.
    q.add("added while paused")
    await run(q, 0.4)
    check(not started, "items added while paused do not start")
    check(len(q.items) == 4, "queued-while-paused item is kept")

    # Resume: everything drains, in order.
    q.set_paused(False)
    await drain(q)
    check(len(started) == 4, "resume drains the queue")
    check([i.status for i in q.items] == ["done"] * 4, "all items finish done")
    check([i.task for i in q.items] == ["task one", "task two", "task three",
                                        "added while paused"],
          "FIFO order preserved")
    d = persisted()
    check(d.get("paused") is False, "resume persists")
    await stop(q)


async def test_reorder() -> None:
    print("2. drag reorder")
    reset_file()
    # Long fake delay: A must still be RUNNING when we reorder (the point of
    # the test is that queued rows move while the running row keeps its slot).
    q, started = make_queue(delay=5.0)
    a, b, c = q.add_many(["A", "B", "C"])
    await run(q, 0.2)  # A starts (capacity 1)
    check(q.items[0].status == "running" and q.items[0].id == a.id,
          "A runs first (capacity 1)")

    moved = q.reorder([c.id, b.id])  # want C before B (A is running)
    check(moved == 2, "reorder reports the queued rows moved")
    check([i.id for i in q.items] == [a.id, c.id, b.id],
          "queued rows reorder; the running row keeps its slot")
    d = persisted()
    d_ids = [i["id"] for i in d["items"]]
    check(d_ids == [a.id, c.id, b.id], "reorder persists")

    # Unknown ids go last in payload order; B (known) ranks before them.
    reset_file()  # a fresh TaskQueue _load()s the file: don't inherit q's items
    q2, _ = make_queue()
    x, y = q2.add_many(["X", "Y"])
    q2.reorder([x.id, "nope", "nada"])
    check([i.id for i in q2.items] == [x.id, y.id],
          "unknown reorder ids are ignored")
    # Pause so the reorder test's items never start, then reset file for 3.
    q.set_paused(True)
    await stop(q)
    await stop(q2)


async def test_retry() -> None:
    print("3. retry failed")
    reset_file()
    q, started = make_queue()
    a, b, c = q.add_many(["A", "B", "C"])
    await drain(q)
    check(all(i.status == "done" for i in q.items), "baseline: all done")

    # Force two failures, then retry one of them.
    for it, err in ((a, "boom-a"), (b, "boom-b")):
        it.status = "failed"
        it.error = err
        it.finished = time.time()
    q._save()

    out = q.retry_failed(a.id)
    check(len(out) == 1 and out[0].id == a.id, "single retry requeues just that item")
    check(a.status == "queued" and a.error is None and a.finished is None
          and a.session_id is None, "retry resets the item's state")
    d = persisted()
    st = {i["id"]: i["status"] for i in d["items"]}
    check(st[a.id] == "queued" and st[b.id] == "failed",
          "single retry persists; the other failure stays failed")

    await drain(q)
    check(a.status == "done", "retried item runs through the fake start path")

    out = q.retry_failed()
    check({i.id for i in out} == {b.id}, "retry-all requeues every failed item")
    await drain(q)
    check(all(i.status == "done" for i in q.items), "retried-all items finish")

    none = q.retry_failed("does-not-exist")
    check(none == [], "retrying an unknown id is a no-op")
    q.set_paused(True)
    await stop(q)


async def test_restart_resume() -> None:
    print("4. persistence round-trip (paused flag + items)")
    reset_file()
    q, _ = make_queue()
    q.add("first")
    q.add("second")
    q.set_paused(True)
    # Simulate a restart: a fresh TaskQueue loads the same file.
    q2 = TaskQueue(free_capacity_fn=lambda: 1)
    check(q2.paused is True, "paused flag survives the restart")
    check([i.task for i in q2.items] == ["first", "second"],
          "items survive the restart")
    # v1 format (bare list) still loads.
    qmod._QUEUE_FILE.write_text(json.dumps(
        [{"id": "v1item", "task": "legacy", "added": 0.0}]), encoding="utf-8")
    q3 = TaskQueue(free_capacity_fn=lambda: 1)
    check(len(q3.items) == 1 and q3.items[0].id == "v1item" and q3.paused is False,
          "v1 queue.json (bare list) still loads, unpause default")
    await stop(q)
    await stop(q2)
    await stop(q3)


async def test_update_edit() -> None:
    print("5. inline edit of queued task text")
    reset_file()
    q, started = make_queue(delay=0.5)
    a = q.add("Original task A")
    b = q.add("Original task B")
    await run(q, 0.2)  # a starts running, b stays queued

    # running items refuse to be edited
    try:
        q.update_task(a.id, "nope")
        check(False, "editing a running item raises ValueError")
    except ValueError:
        check(True, "editing a running item raises ValueError")

    # unknown ids raise KeyError
    try:
        q.update_task("deadbeef", "nope")
        check(False, "editing an unknown id raises KeyError")
    except KeyError:
        check(True, "editing an unknown id raises KeyError")

    # queued items update, persist, and emit an edited event
    seq0 = qmod.events.current_seq()
    edited = q.update_task(b.id, "Edited task text")
    check(edited.task == "Edited task text", "queued item text updated in memory")
    check([i["task"] for i in q.snapshot() if i["id"] == b.id] == ["Edited task text"],
          "snapshot reflects the edit")
    check(any(i["task"] == "Edited task text" for i in persisted()["items"]),
          "edit persisted to queue.json")
    got = [e for e in qmod.events.snapshot(seq0) if e["kind"] == "queue_changed"]
    check(bool(got) and got[-1].get("status") == "edited"
          and got[-1].get("task") == "Edited task text",
          "queue_changed event carries status=edited + new text")

    # the worker starts the item with the edited text
    sent: list[str] = []
    real_fake = qmod.start_session

    def spy(task: str):
        sent.append(task)
        return real_fake(task)

    qmod.start_session = spy
    await drain(q)
    check(b.status == "done" and sent[-1] == "Edited task text",
          f"worker runs the item with the edited text (sent={sent})")
    await stop(q)


async def main_async() -> None:
    await test_batch_and_pause()
    await test_reorder()
    await test_retry()
    await test_restart_resume()
    await test_update_edit()


def main() -> int:
    asyncio.run(main_async())
    print()
    print("QUEUE FEATURES PASS" if PASS else f"QUEUE FEATURES FAIL: {PROBLEMS}")
    return 0 if PASS else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    finally:
        shutil.rmtree(_tmp, ignore_errors=True)
