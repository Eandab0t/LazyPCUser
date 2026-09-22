"""Live test of the desktop-control module through the real gated registry.

No LLM involved: registers the desktop actions exactly like build_tools() does,
wraps the registry with the app's _GatedRegistry, and resolves the approval
gate programmatically. Run:
    .venv/Scripts/python scripts/test_desktop_gate.py
"""
from __future__ import annotations

import asyncio
import os
import sys

os.environ.setdefault("DESKTOP_CONTROL", "true")
os.environ.setdefault("HEADLESS", "true")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from lazypcuser.desktop import register_desktop_actions  # noqa: E402
from lazypcuser.gate import Risk  # noqa: E402
from lazypcuser.runner import _GatedRegistry  # noqa: E402
from lazypcuser.session import Session  # noqa: E402


async def main() -> int:
    problems: list[str] = []

    session = Session(session_id="desktop-test", task="desktop gate test")
    from browser_use import Tools

    tools = Tools()
    register_desktop_actions(tools, session)
    names = set(tools.registry.registry.actions.keys())
    expected = {"desktop_screen_info", "desktop_list_windows", "desktop_focus_window",
                "desktop_click", "desktop_type", "desktop_press", "desktop_scroll",
                "desktop_close_window"}
    missing = expected - names
    if missing:
        problems.append(f"actions not registered: {missing}")
    print(f"registered desktop actions: {sorted(n for n in names if n.startswith('desktop_'))}")

    # Wrap exactly like build_tools() does, so desktop actions hit the gate.
    _gated = _GatedRegistry(tools.registry.execute_action, session).execute_action

    # browser-use's timing decorator reads browser_session.logger on slow calls;
    # a stub avoids a timing-dependent AttributeError the real app never hits.
    import logging

    class _StubSession:
        logger = logging.getLogger("gate-test")
        cdp_client = None

    async def gated(name: str, params: dict):
        return await _gated(name, params, browser_session=_StubSession())

    # 1. Read-only probe runs without any gate.
    result = await gated("desktop_screen_info", {})
    text = result[-1].extracted_content if isinstance(result, list) else result.extracted_content
    print(f"screen_info (ungated): {text}")
    if "screen=" not in str(text):
        problems.append("desktop_screen_info returned no screen size")

    # 2. Mutating action gates, approve -> executes for real (scroll amount 0 = no-op).
    task = asyncio.create_task(gated("desktop_scroll", {"amount": 0}))
    for _ in range(200):
        if session.approval is not None:
            break
        await asyncio.sleep(0.05)
    req = session.approval
    if req is None:
        return fail(problems, "desktop_scroll never reached the gate")
    print(f"gated: {req.action} risk={req.decision.risk.label} reasons={req.decision.reasons}")
    if req.action != "desktop_scroll" or req.decision.risk is not Risk.MEDIUM:
        problems.append("desktop_scroll was not gated as MEDIUM")
    assert session.resolve_approval(req.id, {"action": "approve"})
    result = await asyncio.wait_for(task, timeout=30)
    text = result[-1].extracted_content if isinstance(result, list) else result.extracted_content
    print(f"approved + executed: {text}")
    if "scrolled" not in str(text):
        problems.append("desktop_scroll did not execute after approval")

    # 3. Deny returns a denial result the agent can read (no exception).
    task = asyncio.create_task(gated("desktop_type", {"text": "should never run"}))
    for _ in range(200):
        if session.approval is not None:
            break
        await asyncio.sleep(0.05)
    req = session.approval
    if req is None:
        return fail(problems, "desktop_type never reached the gate")
    assert session.resolve_approval(req.id, {"action": "deny", "comment": "no typing in test"})
    result = await asyncio.wait_for(task, timeout=30)
    text = result[-1].extracted_content if isinstance(result, list) else result.extracted_content
    print(f"denied -> agent-visible result: {text}")
    if "no typing in test" not in str(text):
        problems.append("deny did not surface the comment to the agent")

    kinds = [e["kind"] for e in session.events]
    for want in ("approval_request", "approval_result", "action_result"):
        if want not in kinds:
            problems.append(f"missing {want} event")
    print(f"events: {kinds}")

    print("\n" + ("DESKTOP GATE PASS" if not problems else f"DESKTOP GATE FAIL: {problems}"))
    return 0 if not problems else 1


def fail(problems: list[str], message: str) -> int:
    problems.append(message)
    print(f"DESKTOP GATE FAIL: {problems}")
    return 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
