"""Live tests for desktop vision: OCR text+coords, VL describe, gated call.

Run:  .venv/Scripts/python scripts/test_desktop_vision.py
"""
from __future__ import annotations

import asyncio
import os
import sys

os.environ.setdefault("DESKTOP_CONTROL", "true")
os.environ.setdefault("DESKTOP_VISION_MODEL", "moondream")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from lazypcuser.desktop import (  # noqa: E402
    _capture_screen,
    _format_ocr,
    _ps_ocr,
    _vl_describe,
)
from lazypcuser.runner import build_tools  # noqa: E402
from lazypcuser.session import Session  # noqa: E402


def main() -> int:
    failures: list[str] = []

    # 1. capture works and is a non-empty PNG
    png, ox, oy = _capture_screen()
    if not png.startswith(b"\x89PNG") or len(png) < 10_000:
        failures.append(f"capture: suspicious PNG ({len(png)} bytes)")
    else:
        print(f"capture OK: {len(png) // 1024} KB, origin=({ox},{oy})")

    # 2. OCR via PowerShell returns parseable JSON
    import tempfile
    from pathlib import Path

    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as fh:
        fh.write(png)
        path = fh.name
    try:
        ocr = _ps_ocr(path)
    finally:
        Path(path).unlink()
    if "error" in ocr:
        failures.append(f"OCR error: {ocr['error']}")
    else:
        n_lines = len(ocr.get("lines") or [])
        print(f"OCR OK: {n_lines} lines")
        if n_lines == 0:
            failures.append("OCR returned zero lines (screen was expected to have text)")

    # 3. formatting: every line has a click() pair with integer coords
    text = _format_ocr(ocr, ox, oy)
    click_rows = [ln for ln in text.splitlines() if "click(" in ln]
    if not click_rows:
        failures.append("format: no click() rows produced")
    else:
        print(f"format OK: {len(click_rows)} click rows; first:\n  {click_rows[0][:110]}")
        if not all(r.split("click(")[1].split(",")[0].lstrip("-").isdigit() for r in click_rows):
            failures.append("format: non-integer coordinate in output")

    # 4. VL describe via Ollama (moondream)
    desc = _vl_describe(png, "One sentence: what is on this screen?")
    print(f"VL describe: {desc[:150]}")
    if not desc or desc.startswith("(vision describe failed"):
        failures.append(f"VL describe failed: {desc[:120]}")

    # 5. end-to-end through the gated wrapper: desktop_screenshot is
    #    registered, runs free (LOW risk), and returns OCR output
    async def gated_check():
        import logging

        session = Session("vision-test", "vision smoke test")
        tools = build_tools(session)
        registry = tools.registry  # outer gate wrapper exposes execute_action
        if "desktop_screenshot" not in registry.registry.actions:
            return "registry: desktop_screenshot NOT registered"

        # browser-use's executor touches browser_session.logger and
        # .cdp_client for its own plumbing; our desktop actions never use
        # them, so a stub with both is enough.
        class _StubSession:
            logger = logging.getLogger("vision-test")
            cdp_client = None

        result = await registry.execute_action(
            action_name="desktop_screenshot", params={},
            browser_session=_StubSession(), page_extraction_llm=None,
            file_system=None, sensitive_data=None, available_file_paths=None)
        content = getattr(result, "extracted_content", "") or ""
        if "OCR unavailable" in content or not content:
            return f"registry call failed: {content[:200]}"
        return content

    out = asyncio.run(gated_check())
    if out.startswith("registry:"):
        failures.append(out)
    else:
        first = out.splitlines()[0] if out else "(empty)"
        print(f"gated registry OK; first line: {first[:110]}")

    print()
    if failures:
        print("FAILURES:")
        for f in failures:
            print(" -", f)
        return 1
    print("ALL DESKTOP VISION TESTS PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
