"""Minimal browser-use probe: launch like the app does, navigate twice.

Verifies the local browser control path (Edge auto-detect, headed) before
blaming the agent layer for a failure. Run:
    .venv/Scripts/python scripts/browser_probe.py
"""
from __future__ import annotations

import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


async def main() -> None:
    from browser_use import Agent, BrowserProfile, BrowserSession, ChatOpenAI, Tools

    profile = BrowserProfile(headless=False, keep_alive=False)
    session = BrowserSession(browser_profile=profile)
    llm = ChatOpenAI(model="lazypc-brain", base_url="http://localhost:11434/v1", api_key="ollama")
    tools = Tools()

    for url in ("https://example.com", "https://en.wikipedia.org/wiki/Nintendo_64"):
        agent = Agent(task=f"Navigate to {url} and tell me the page <title>.", llm=llm, tools=tools,
                      browser_session=session, max_steps=5, use_vision=False)
        result = await agent.run()
        print(f"== {url}: done={result.is_done}")
        print("   final:", (result.final_result() or "(no text)")[:200])
        if result.errors():
            print("   errors:", result.errors()[:2])

    await session.stop()


if __name__ == "__main__":
    asyncio.run(main())
