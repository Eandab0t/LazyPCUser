"""LazyPCUser — a local, human-supervised browser agent you can actually watch.

A FastAPI web UI drives a `browser-use` agent powered by any Ollama model via
its OpenAI-compatible endpoint. Every mutating browser action (click, type,
submit, form fill, tab/window management, upload, …) is held at an approval
gate in the web UI before it executes; read-only actions run freely.

Run with `start.bat` (Windows) or `./start.sh`, then open http://127.0.0.1:8765
"""
from __future__ import annotations

import json
import os
from importlib import metadata
from pathlib import Path

from dotenv import load_dotenv

# Load .env from the project root (package lives one level down) before
# anything else imports settings.
load_dotenv(Path(__file__).resolve().parent.parent / ".env", override=False)

# Human-supervised runs: approval gates and ask_user block INSIDE a tool
# action while waiting for the human, sometimes far past browser-use's global
# per-action guard (default 180s). That guard kills the gate mid-wait ("hit
# the per-action timeout"), errors the action, and sends the agent into a
# re-ask loop that burned whole runs. Cap it at 24h so a gate waits as long
# as the human takes; real CDP hangs are still bounded, and the pool watchdog
# handles browser loss. Set BEFORE browser_use is first imported (it reads
# this env var at import time).
os.environ.setdefault("BROWSER_USE_ACTION_TIMEOUT_S", "86400")

try:
    __version__ = metadata.version("lazypcuser")
except Exception:  # pragma: no cover - not installed as a package
    __version__ = "0.1.0"

_APP_DIR = Path(__file__).resolve().parent.parent  # project root (package lives one level down)
STATIC_DIR = _APP_DIR / "static"
# Opt-in sandbox root for spawned test processes (LAZYPCTest_DATA_DIR): points
# DATA_DIR/LOG_DIR at a temp dir so behavioral tests of main.py can run the
# REAL launcher without touching the real logs/ directory.
_DATA_ROOT = Path(os.environ.get("LAZYPCTest_DATA_DIR") or _APP_DIR)
DATA_DIR = _DATA_ROOT / "logs"

HISTORY_FILE = DATA_DIR / "session_history.json"
LOG_DIR = DATA_DIR / "runs"
DOWNLOADS_DIR = _APP_DIR / "Downloads"  # agent-written files land here (spreadsheets, etc.)

DATA_DIR.mkdir(parents=True, exist_ok=True)
LOG_DIR.mkdir(parents=True, exist_ok=True)
DOWNLOADS_DIR.mkdir(parents=True, exist_ok=True)


_history_cache: dict = {}  # {(mtime_ns, size): parsed list} - reparsed only when the file changes


def read_history() -> list[dict]:
    """Load the cross-restart session history index (list of session summaries).

    Cached by (mtime, size): /api/sessions and the history browse filters hit
    this several times per request, and reparsing the whole JSON index for
    every caller is wasted work. Size rides along because Windows timestamps
    quantize (~15 ms) - a same-quantum write would otherwise read stale.
    append_history refreshes the cache directly after its write, so internal
    updates are always consistent regardless of timer resolution. Returns a
    SHALLOW COPY of the cached list, so callers that mutate (append_history
    upserts in place) never corrupt the cache; the copy is one list-attach,
    far cheaper than a reparse."""
    try:
        st = HISTORY_FILE.stat()
        key = (st.st_mtime_ns, st.st_size)
    except OSError:
        _history_cache.clear()
        return []
    if _history_cache.get("k") == key:
        return list(_history_cache["d"])
    try:
        data = json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    _history_cache["k"] = key
    _history_cache["d"] = data
    return list(data)


def append_history(entry: dict) -> None:
    """Record a session summary in the history index, newest first.

    Upsert by session id: a retried task re-archives the SAME id with its
    final outcome, so the index holds one entry per task - the retry's
    result/error and merged pool provenance replace the failed attempt.
    """
    try:
        entries = read_history()
        entries[:] = [e for e in entries if e.get("id") != entry.get("id")]
        entries.insert(0, entry)
        text = json.dumps(entries, indent=2)
        HISTORY_FILE.write_text(text, encoding="utf-8")
        # Refresh the cache directly: a same-timer-quantum write would
        # otherwise look unchanged to the (mtime, size) key.
        st = HISTORY_FILE.stat()
        _history_cache["k"] = (st.st_mtime_ns, st.st_size)
        _history_cache["d"] = entries
    except OSError:
        pass
