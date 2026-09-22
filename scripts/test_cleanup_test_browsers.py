"""Kill leftover LazyPCUser TEST automation browsers after live test runs.

Only touches Chromium-family processes actually running on the test profile
dirs defined below (the same matching rule as the runner's orphan janitor).
Run:  .venv/Scripts/python scripts/test_cleanup_test_browsers.py
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

TEST_PROFILE_MARKERS = (
    "title_test_profile",
    "queue_test_profile",
    "test_profile",
)

# Reuse the janitor's precise flag-value matching, with test markers added.
from lazypcuser.runner import _is_automation_browser  # noqa: E402


def _is_test_browser(cmdline: list[str]) -> bool:
    for arg in cmdline:
        if arg.startswith("--user-data-dir="):
            value = arg[len("--user-data-dir="):]
            return any(marker in value for marker in TEST_PROFILE_MARKERS)
    return False


def main() -> int:
    try:
        import psutil
    except ImportError:
        print("psutil unavailable; nothing to do")
        return 0
    killed = 0
    me = os.getpid()
    for proc in psutil.process_iter(["pid", "name", "cmdline"]):
        try:
            if proc.info["pid"] == me:
                continue
            name = (proc.info.get("name") or "").lower()
            if not any(k in name for k in ("chrome", "msedge", "chromium", "brave")):
                continue
            cmdline = proc.info.get("cmdline") or []
            if _is_automation_browser(cmdline) or _is_test_browser(cmdline):
                print(f"killing leftover test browser pid={proc.info['pid']}")
                proc.kill()
                killed += 1
        except Exception:
            continue
    print(f"cleanup done: {killed} browser(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
