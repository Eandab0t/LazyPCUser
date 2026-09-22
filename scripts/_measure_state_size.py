"""Measure what browser-use actually sends to the LLM per step.

Loads real pages headlessly, calls get_browser_state_summary(), and prints the
serialized element-tree size (chars, ~tokens/4). No LLM involved.

Run: .venv/Scripts/python scripts/_measure_state_size.py
"""
import asyncio
import sys

sys.path.insert(0, ".")

from browser_use import BrowserSession  # noqa: E402

PAGES = [
    ("example.com (simple)", "https://example.com"),
    ("wikipedia article (medium)", "https://en.wikipedia.org/wiki/Mouse_(computing)"),
    ("duckduckgo results (medium)", "https://duckduckgo.com/?q=best+wireless+mouse+under+30"),
]


async def main() -> None:
    session = BrowserSession(headless=True, user_data_dir=None)
    await session.start()
    try:
        for label, url in PAGES:
            try:
                page = await session.get_current_page()
                await page.goto(url)
                await asyncio.sleep(2)
                summary = await session.get_browser_state_summary()
                text = summary.dom_state.llm_representation()
                print(f"{label:32s} elements={len(summary.dom_state.selector_map):4d}  state_chars={len(text):6d}  ~tokens={len(text)//4}")
            except Exception as exc:  # noqa: BLE001
                print(f"{label:32s} FAILED: {exc}")
    finally:
        await session.stop()


if __name__ == "__main__":
    asyncio.run(main())
