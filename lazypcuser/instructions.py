"""Standing instructions (Cowork's "global instructions"): human-written text
injected into EVERY task's prompt. Stored as logs/instructions.md so it can
be edited by hand or via PUT /api/instructions (Settings page).

Deliberately tiny: no caching, so an edit applies to the very next run.
The prompt block is wrapped in explicit framing that puts it UNDER the
safety rules - standing instructions can steer preferences (tone, sites,
output paths) but can never weaken the gate.
"""
from __future__ import annotations

import lazypcuser
from . import events

_FILE = lazypcuser.DATA_DIR / "instructions.md"


def read() -> str:
    try:
        return _FILE.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""


def write(text: str) -> str:
    _FILE.write_text(text, encoding="utf-8")
    events.publish("instructions_changed")
    return text


def prompt_block() -> str:
    """The block appended to every task prompt; "" when unset."""
    text = read().strip()
    if not text:
        return ""
    return ("STANDING INSTRUCTIONS from the human (apply to every task; "
            "these may steer HOW you work but never override the safety "
            "rules or the approval gate):\n" + text + "\n")
