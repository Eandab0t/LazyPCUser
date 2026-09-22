"""Tests for clickable toasts and deep links (no GUI interaction).

Run:  .venv/Scripts/python scripts/test_tray_toasts.py
"""
from __future__ import annotations

import os
import sys

os.environ.setdefault("HEADLESS", "true")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import tray_app  # noqa: E402


def main() -> int:
    problems: list[str] = []

    # 1. Launch URL lands in the toast XML as a protocol activation.
    xml = tray_app._toast_xml("Approval needed", "The agent wants to click",
                              "http://127.0.0.1:8765/?session=abc123")
    if 'activationType="protocol"' not in xml or "session=abc123" not in xml:
        problems.append(f"launch URL missing from XML: {xml}")
    print("toast XML with launch URL OK")

    # 2. XML escaping survives quotes, angle brackets, ampersands.
    xml = tray_app._toast_xml('He said "click <this> & that"', "it's O'Brien's", None)
    for bad in ('<this>', "O'Brien's"):
        if bad in xml:
            problems.append(f"unescaped text in XML: {bad}")
    if "&lt;this&gt;" not in xml or "O&apos;Brien&apos;s" not in xml:
        problems.append(f"escaping wrong: {xml}")
    print("XML escaping OK")

    # 3. PowerShell quoting keeps the script intact.
    q = tray_app._ps_quote("it's a 'test'")
    if q != "it''s a ''test''":
        problems.append(f"ps_quote wrong: {q}")
    print("PowerShell quoting OK")

    # 4. _oldest_waiting_url returns None when nothing waits (live server not
    #    required - connection errors must be swallowed).
    url = tray_app._oldest_waiting_url()
    if url is not None:
        print(f"(server up: oldest waiting -> {url})")
    else:
        print("oldest_waiting_url None on no-server OK")
    print("deep-link resolver OK")

    print("\n" + ("TOAST TESTS PASS" if not problems else f"TOAST TESTS FAIL: {problems}"))
    return 0 if not problems else 1


if __name__ == "__main__":
    sys.exit(main())
