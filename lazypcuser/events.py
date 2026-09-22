"""Global event bus: one broadcast channel for the whole UI.

Sessions already stream their own rich feed over the per-session SSE endpoint;
this module is the server-wide complement - a tiny pub/sub that fans out
lifecycle facts (sessions created/finished, queue changed, pool recovered,
history updated, config changed) to any subscriber. The web UI opens ONE
EventSource against /api/events and routes these to panels, instead of every
open tab hammering the server with setInterval polling.

Bounded history (EVENTS ring) with a monotonic seq lets a reconnecting client
pass ?since_seq=<n> and replay exactly what it missed - no missed events, no
duplicates, no full refetch.

Deliberately dependency-free (imports nothing from this package): any module
can `from . import events` without import cycles.
"""
from __future__ import annotations

import asyncio
import time
from collections import deque
from typing import Any

# How many events a reconnecting client may replay. Bounded so a long-lived
# server can't grow memory forever; clients offline longer than this resync
# via the regular endpoints (the bus only ever carries cheap lifecycle facts).
_MAX_EVENTS = 2000
_MAX_SEQ = 1 << 53  # unreachable in practice; keeps json numbers sane

_seq = 0
EVENTS: deque[dict] = deque(maxlen=_MAX_EVENTS)
_subs: set[asyncio.Queue] = set()


def _next_seq() -> int:
    global _seq
    _seq = (_seq + 1) % _MAX_SEQ
    return _seq


def publish(kind: str, **data: Any) -> dict | None:
    """Append an event to the bus and fan it out to every subscriber.

    Safe to call from anywhere - sync or async context, with or without a
    running loop, with or without subscribers - and never raises: the bus
    must not be able to break a run, a queue worker, or the pool watchdog.
    Returns the published event (or None if the payload was unserializable
    into the ring - only possible for exotic objects).
    """
    try:
        # seq/ts/kind are stamped LAST so a caller passing its own `seq` or
        # `kind`-shaped payload can never clobber the bus's monotonic cursor
        # (that collision made session events invisible to since_seq replay).
        event = {**data, "kind": kind, "ts": time.time(), "seq": _next_seq()}
        EVENTS.append(event)
    except Exception:
        return None
    for q in tuple(_subs):
        try:
            q.put_nowait(event)
        except asyncio.QueueFull:
            pass  # slow subscriber: it resyncs via since_seq on reconnect
        except Exception:
            _subs.discard(q)
    return event


def snapshot(since_seq: int = 0) -> list[dict]:
    """Bus events with seq > since_seq, oldest first (for SSE replay)."""
    if since_seq <= 0:
        return list(EVENTS)
    return [e for e in EVENTS if e["seq"] > since_seq]


def current_seq() -> int:
    """Highest seq published so far (0 = nothing published yet)."""
    return _seq


def register_sub(max_queue: int = 1000) -> asyncio.Queue:
    """Register a live-event subscriber queue (call inside a running loop)."""
    q: asyncio.Queue = asyncio.Queue(maxsize=max_queue)
    _subs.add(q)
    return q


def drop_sub(q: asyncio.Queue) -> None:
    _subs.discard(q)


def subscriber_count() -> int:
    """How many live global-stream subscribers exist right now.

    The web UI opens exactly one /api/events stream per tab, so this is
    'how many UI tabs are open' - used by close-on-last-tab in main.py."""
    return len(_subs)
