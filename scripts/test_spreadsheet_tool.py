"""Tests for the gated create_spreadsheet tool.

Run:  .venv/Scripts/python scripts/test_spreadsheet_tool.py

Covers:
  1. gate.classify: "spreadsheet" actions are HIGH risk (always gated).
  2. sanitize_filename: traversal/odd-character rejection and coercion.
  3. Registration + round-trip through the REAL _GatedRegistry:
     - approve -> file lands in DOWNLOADS_DIR, .xlsx opens with openpyxl,
       .csv round-trips, same name twice auto-suffixes (-2) without overwrite
  4. Deny -> agent-readable denial, no file written.
  5. Bad filename / bad rows rejected WITHOUT touching the gate.
"""
from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

os.environ.setdefault("HEADLESS", "true")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from lazypcuser import DOWNLOADS_DIR  # noqa: E402
from lazypcuser.gate import Risk, classify  # noqa: E402
from lazypcuser.runner import _GatedRegistry  # noqa: E402
from lazypcuser.session import Session  # noqa: E402
from lazypcuser.spreadsheet import sanitize_filename  # noqa: E402

PROBLEMS: list[str] = []
COUNT = 0


def check(cond: bool, label: str) -> None:
    global COUNT
    COUNT += 1
    if cond:
        print(f"  ok  {label}")
    else:
        PROBLEMS.append(label)
        print(f"  FAIL {label}")


def _extracted(result) -> str:
    item = result[-1] if isinstance(result, list) and result else result
    return str(getattr(item, "extracted_content", "") or "")


async def _gated_call(gated, session, name: str, params: dict) -> str:
    """Run one gated action; auto-approve or auto-deny via verdict."""
    verdict = params.pop("_verdict", {"action": "approve"})
    task = asyncio.create_task(gated(name, params))
    for _ in range(200):
        if session.approval is not None:
            break
        await asyncio.sleep(0.05)
    req = session.approval
    if req is None:
        await task
        return "<NO GATE>"
    session.resolve_approval(req.id, verdict)
    result = await asyncio.wait_for(task, timeout=30)
    return _extracted(result)


async def main() -> int:
    # -- 1. gate classification ------------------------------------------------
    d = classify("create_spreadsheet", {"filename": "x.xlsx"})
    check(d.risk is Risk.HIGH, "create_spreadsheet classifies HIGH (always gated)")

    # -- 2. sanitize_filename --------------------------------------------------
    for raw, want in [
        ("report.xlsx", "report.xlsx"),
        ("report", "report.xlsx"),                       # extension forced
        ("../evil.xlsx", "evil.xlsx"),                   # traversal stripped
        ("..\\..\\evil.csv", "evil.csv"),
        ("C:/temp/thing.xlsx", "thing.xlsx"),
        ("bad|name?.xlsx", "badname.xlsx"),              # odd chars stripped
    ]:
        name, err = sanitize_filename(raw)
        check(err is None and name == want, f"sanitize {raw!r} -> {name!r}")
    name, err = sanitize_filename("   ")
    check(err is not None, "empty filename rejected")
    name, err = sanitize_filename("///")
    check(err is not None, "path-only filename rejected")

    # -- 3. registration + gated round-trip ------------------------------------
    from browser_use import Tools

    session = Session(session_id="ss-test", task="spreadsheet test")
    tools = Tools()
    from lazypcuser.spreadsheet import register_spreadsheet_actions
    register_spreadsheet_actions(tools, session)
    check("create_spreadsheet" in tools.registry.registry.actions,
          "create_spreadsheet registered")

    _gated = _GatedRegistry(tools.registry.execute_action, session).execute_action

    import logging

    class _StubSession:
        logger = logging.getLogger("ss-test")
        cdp_client = None

    async def gated(name: str, params: dict):
        return await _gated(name, params, browser_session=_StubSession())

    before = {p.name for p in DOWNLOADS_DIR.glob("*")}
    text = await _gated_call(gated, session, "create_spreadsheet", {
        "filename": "ss-test-roundtrip.xlsx",
        "rows": [["item", "price"], ["mouse", 25.5], ["keyboard", "49"]],
    })
    check("Saved spreadsheet" in text, f"approved -> saved ({text[-60:]})")
    path = DOWNLOADS_DIR / "ss-test-roundtrip.xlsx"
    check(path.exists(), "xlsx exists in Downloads")

    from openpyxl import load_workbook
    wb = load_workbook(path)
    ws = wb.active
    check(ws["A1"].value == "item" and ws["B2"].value == 25.5,
          "xlsx content round-trips (headers + numeric cell)")

    text = await _gated_call(gated, session, "create_spreadsheet", {
        "filename": "ss-test-roundtrip.csv",
        "rows": [["a", "b"], ["1", "2"]],
    })
    csv_path = DOWNLOADS_DIR / "ss-test-roundtrip.csv"
    check(csv_path.exists() and "b" in csv_path.read_text(encoding="utf-8"),
          "csv round-trips")

    text = await _gated_call(gated, session, "create_spreadsheet", {
        "filename": "ss-test-roundtrip.xlsx",
        "rows": [["again"], [1]],
    })
    check(DOWNLOADS_DIR / "ss-test-roundtrip-2.xlsx" in list(DOWNLOADS_DIR.glob("*")),
          "second save with same name auto-suffixes (-2), no overwrite")

    # -- 3b. dict rows (LLMs pass these constantly) ---------------------------
    text = await _gated_call(gated, session, "create_spreadsheet", {
        "filename": "ss-test-dictrows.xlsx",
        "rows": [
            {"Model": "WisFox", "Price": "$9.99", "Rating": "4.4"},
            {"Model": "Acer", "Price": "$11.99", "Rating": "4.3"},
        ],
    })
    check("Saved spreadsheet" in text, f"dict rows approved -> saved")
    dict_path = DOWNLOADS_DIR / "ss-test-dictrows.xlsx"
    ws = load_workbook(dict_path).active
    vals = [tuple(r) for r in ws.iter_rows(values_only=True)]
    check(vals == [
        ("Model", "Price", "Rating"),
        ("WisFox", "$9.99", "4.4"),
        ("Acer", "$11.99", "4.3"),
    ], f"dict rows -> header + projected cells ({vals!r})")
    check(ws.dimensions != f"A1:A{len(vals)}", "dict rows are multi-column, not one cell")

    # dict mixed into list-form rows: rendered as key: value cells, not str(dict)
    text = await _gated_call(gated, session, "create_spreadsheet", {
        "filename": "ss-test-mixed.csv",
        "rows": [["a", "b"], {"a": 1, "b": 2}],
    })
    mixed_path = DOWNLOADS_DIR / "ss-test-mixed.csv"
    check(mixed_path.exists() and "a: 1,b: 2" in mixed_path.read_text(encoding="utf-8"),
          "dict in list rows -> key: value cells, no str(dict) blob")

    # dict rows into CSV keep the same header semantics
    text = await _gated_call(gated, session, "create_spreadsheet", {
        "filename": "ss-test-dictrows.csv",
        "rows": [{"x": 1, "y": 2}],
    })
    csv_text = (DOWNLOADS_DIR / "ss-test-dictrows.csv").read_text(encoding="utf-8")
    check("x,y" in csv_text.splitlines()[0] and "1,2" in csv_text.splitlines()[1],
          "dict rows -> csv header + cells")

    # -- 4. deny ----------------------------------------------------------------
    before_deny = {p.name for p in DOWNLOADS_DIR.glob("*")}
    text = await _gated_call(gated, session, "create_spreadsheet", {
        "filename": "ss-test-denied.xlsx",
        "rows": [["no"]],
        "_verdict": {"action": "deny", "comment": "not this one"},
    })
    check("not this one" in text, "deny surfaces the comment to the agent")
    check({p.name for p in DOWNLOADS_DIR.glob("*")} == before_deny,
          "deny writes no file")

    # -- 5. rejects without touching the gate -----------------------------------
    text = await _gated_call(gated, session, "create_spreadsheet", {
        "filename": "   ",
        "rows": [["x"]],
    })
    check("rejected" in text and session.approval is None,
          "bad filename rejected before the gate")

    text = await _gated_call(gated, session, "create_spreadsheet", {
        "filename": "ss-test-bad.xlsx",
        "rows": [],
    })
    check("rejected" in text and session.approval is None,
          "empty rows rejected before the gate")

    check(not any(p.name.startswith("ss-test-bad") for p in DOWNLOADS_DIR.glob("*")),
          "no file from rejected calls")

    # cleanup: remove only files this test created
    for p in DOWNLOADS_DIR.glob("ss-test-*"):
        p.unlink(missing_ok=True)
    _ = before  # set only used for readability above

    print("\n" + (f"SPREADSHEET TOOL PASS ({COUNT} checks)"
                  if not PROBLEMS else f"SPREADSHEET TOOL FAIL: {PROBLEMS}"))
    return 0 if not PROBLEMS else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
