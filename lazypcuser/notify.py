"""Tiny pub-sub so the tray app (and tests) can react to session events.

Session.emit fires every event through `fire()`; listeners must be sync
functions with signature (session_id: str, kind: str, payload: dict) and are
all exceptions swallowed so a broken listener can never affect a run.
"""
from __future__ import annotations

import logging
from typing import Callable

log = logging.getLogger(__name__)

_listeners: list[Callable[[str, str, dict], None]] = []


def subscribe(fn: Callable[[str, str, dict], None]) -> Callable[[str, str, dict], None]:
    if fn not in _listeners:
        _listeners.append(fn)
    return fn


def unsubscribe(fn: Callable[[str, str, dict], None]) -> None:
    try:
        _listeners.remove(fn)
    except ValueError:
        pass


def fire(session_id: str, kind: str, payload: dict) -> None:
    for fn in list(_listeners):
        try:
            fn(session_id, kind, payload)
        except Exception as exc:  # a broken listener must never affect a run
            log.warning("notify listener %s failed: %s", getattr(fn, "__name__", fn), exc)
