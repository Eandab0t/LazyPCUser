"""List (or kill) leftover LazyPCUser TEST browsers by exact profile name.

Only profiles whose --user-data-dir basename is in TEST_PROFILES are ever
touched; anything else (the live app's real window) is reported and left.

Usage:
  .venv/Scripts/python scripts/kill_test_browsers.py          # dry run
  .venv/Scripts/python scripts/kill_test_browsers.py --kill   # actually kill
"""
from __future__ import annotations

import re
import subprocess
import sys

TEST_PROFILES = {
    "test_profile", "queue_test_profile", "ui_test_profile",
    "watchdog_test_profile", "wdog_profile", "retry_test_profile",
    "probe_profile", "ui_probe_profile", "parallel_test_profile",
}

PS = ("Get-CimInstance Win32_Process -Filter \"Name='msedge.exe' OR "
      "Name='chrome.exe' OR Name='chromium.exe'\" | "
      "Where-Object { $_.CommandLine -match 'LazyPCUser' } | "
      "ForEach-Object { \"$($_.ProcessId)|$($_.CommandLine)\" }")


def main() -> int:
    do_kill = "--kill" in sys.argv
    try:
        out = subprocess.check_output(
            ["powershell", "-NoProfile", "-Command", PS],
            text=True, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.CalledProcessError):
        out = ""
    udd_re = re.compile(r'--user-data-dir=("([^"]+)"|([^ ]+))')
    seen_test: dict[str, list[int]] = {}
    other: set[str] = set()
    for line in out.splitlines():
        line = line.strip()
        if "|" not in line:
            continue
        pid_s, _, cmdline = line.partition("|")
        m = udd_re.search(cmdline)
        profile = (m.group(2) or m.group(3)) if m else "(no profile dir)"
        profile = profile.strip('"')
        base = profile.replace("/", "\\").split("\\")[-1]
        if base in TEST_PROFILES:
            seen_test.setdefault(profile, []).append(int(pid_s))
        else:
            other.add(profile)
    for profile, pids in sorted(seen_test.items()):
        action = "KILL" if do_kill else "would kill"
        print(f"{action}: {len(pids):3d} procs  {profile}")
        if do_kill:
            for pid in pids:
                subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                               capture_output=True)
    for profile in sorted(other):
        print(f"leave:              {profile}")
    print(f"\n{len(seen_test)} test profile(s), {sum(len(v) for v in seen_test.values())} processes"
          f" {'killed' if do_kill else 'found (dry run; pass --kill)'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
