"""Behavioral test for close-on-last-tab (SHUTDOWN_WHEN_UI_CLOSES).

Spawns the real launcher (`python main.py`) as a SUBPROCESS against a
sandboxed data dir, then proves the full lifecycle:

  1. SSE connect (UI tab open)  -> server stays up
  2. SSE disconnect (tab closed)-> server exits within grace + margin
  3. quick reconnect            -> exit is cancelled
  4. queued work present        -> exit is vetoed, and lands the moment
                                   the work is cleared
  5. rearm                      -> a second tab-close also shuts down

It never touches the real logs/ directory or the real .env: the sandbox is
passed via LAZYPCTest data-dir env override + OLLAMA_BASE_URL pointing at a
dead port (no LLM is ever needed for this lifecycle), and the project .env
keys are overridden in the subprocess env (load_dotenv uses override=False,
so inherited process env wins).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent
PORT = 8791
BASE = f"http://127.0.0.1:{PORT}"
GRACE = 3  # short grace so the whole test stays under ~40s

_results: list[tuple[bool, str]] = []


def check(cond: bool, msg: str) -> None:
    _results.append((bool(cond), msg))
    print(("PASS " if cond else "FAIL ") + msg, flush=True)


def _up(timeout: float = 2.0) -> bool:
    try:
        with urllib.request.urlopen(f"{BASE}/api/config", timeout=timeout) as r:
            return r.status == 200
    except OSError:
        return False


def _spawn(data_dir: Path) -> subprocess.Popen:
    env = dict(os.environ)
    env.update({
        "LAZYPCTest_DATA_DIR": str(data_dir),      # sandbox data dir
        "HOST": "127.0.0.1",
        "PORT": str(PORT),
        "SHUTDOWN_WHEN_UI_CLOSES": "1",
        "UI_IDLE_SHUTDOWN_SECONDS": str(GRACE),
        "OLLAMA_BASE_URL": "http://127.0.0.1:9/v1",  # dead port: no LLM
        "DISABLE_SCHEDULER": "1",
    })
    return subprocess.Popen(
        [sys.executable, "main.py"],
        cwd=str(APP_DIR), env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace",
    )


def _open_sse() -> urllib.request.urlopen:
    # One stream = one open UI tab, exactly what /api/events counts.
    return urllib.request.urlopen(f"{BASE}/api/events?limit=1", timeout=30)


def _wait_up(p: subprocess.Popen, seconds: float) -> bool:
    deadline = time.time() + seconds
    while time.time() < deadline:
        if p.poll() is not None:
            return False
        if _up(1.0):
            return True
        time.sleep(0.3)
    return False


def _wait_exit(p: subprocess.Popen, seconds: float) -> bool:
    try:
        p.wait(timeout=seconds)
        return True
    except subprocess.TimeoutExpired:
        return False


def _read_output(p: subprocess.Popen) -> str:
    try:
        out, _ = p.communicate(timeout=5)
        return out or ""
    except subprocess.TimeoutExpired:
        return "(output read timed out)"


def scenario_close_exits(p: subprocess.Popen) -> None:
    check(_wait_up(p, 30), "server comes up under the launcher subprocess")
    stream = _open_sse()
    try:
        time.sleep(1.5)  # register_sub lands; grace timer is cleared
        check(not _wait_exit(p, 3), "SSE open (tab open): server stays up")
    finally:
        stream.close()  # "close the tab"
    t0 = time.monotonic()
    exited = _wait_exit(p, GRACE + 12)
    dt = time.monotonic() - t0
    check(exited, "SSE closed (tab closed): server exits within grace+margin")
    check(dt >= GRACE * 0.7, f"exit respected the grace window ({dt:.1f}s >= {GRACE}s)")


def scenario_reconnect_cancels(p: subprocess.Popen) -> None:
    check(_wait_up(p, 30), "server comes back up for the reconnect scenario")
    stream = _open_sse()
    try:
        time.sleep(1.5)
    finally:
        stream.close()  # grace window starts
    time.sleep(GRACE * 0.5)
    stream2 = _open_sse()  # "reopen the tab" inside the grace window
    try:
        check(not _wait_exit(p, GRACE + 6),
              "reconnect inside grace cancels the pending shutdown")
    finally:
        stream2.close()
    check(_wait_exit(p, GRACE + 12),
          "closing again after the reconnect still shuts the server down")


def scenario_queue_veto(data_dir: Path) -> None:
    # Seed a durable, PAUSED queue (paused so the worker never calls the dead
    # LLM port): the veto must hold indefinitely, then the shutdown lands the
    # moment the work is removed. DELETE /api/queue/{id} needs no LLM.
    (data_dir / "logs").mkdir(parents=True, exist_ok=True)
    (data_dir / "logs" / "queue.json").write_text(json.dumps({
        "items": [{"id": "veto-1", "task": "buy a paperclip",
                   "added": time.time(), "status": "queued"}],
        "paused": True,
    }, indent=1), encoding="utf-8")
    p = _spawn(data_dir)
    try:
        check(_wait_up(p, 30), "server comes up for the queue-veto scenario")
        stream = _open_sse()
        try:
            time.sleep(1.5)
        finally:
            stream.close()
        time.sleep(GRACE * 0.5)
        check(not _wait_exit(p, GRACE + 10),
              "queued work vetoes the shutdown while it waits")
        check(not _wait_exit(p, GRACE * 4),
              "veto holds indefinitely (no time-based escape)")
        with urllib.request.urlopen(f"{BASE}/api/queue", timeout=10) as r:
            items = json.load(r).get("items", [])
        item_id = items[0]["id"] if items else "veto-1"
        req = urllib.request.Request(f"{BASE}/api/queue/{item_id}", method="DELETE")
        urllib.request.urlopen(req, timeout=10)
        check(_wait_exit(p, GRACE + 12),
              "shutdown lands the moment the queue work is gone")
    finally:
        if p.poll() is None:
            p.kill()
        print(_read_output(p))


def main() -> int:
    print("=== close-on-last-tab: tab close exits ===", flush=True)
    _results.clear()
    data_dir = Path(tempfile.mkdtemp(prefix="lpu-close-tab-"))
    p = _spawn(data_dir)
    try:
        scenario_close_exits(p)
    finally:
        if p.poll() is None:
            p.kill()
        print(_read_output(p))
    if not all(ok for ok, _ in _results):
        return 1

    print("\n=== close-on-last-tab: reconnect cancels ===", flush=True)
    _results.clear()
    data_dir = Path(tempfile.mkdtemp(prefix="lpu-close-tab-"))
    p = _spawn(data_dir)
    try:
        scenario_reconnect_cancels(p)
    finally:
        if p.poll() is None:
            p.kill()
        print(_read_output(p))
    if not all(ok for ok, _ in _results):
        return 1

    print("\n=== close-on-last-tab: queued work vetoes ===", flush=True)
    _results.clear()
    scenario_queue_veto(Path(tempfile.mkdtemp(prefix="lpu-close-tab-")))

    failed = [m for ok, m in _results if not ok]
    print(f"\n{'CLOSE-TAB PASS' if not failed else 'CLOSE-TAB FAIL: ' + '; '.join(failed)}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
