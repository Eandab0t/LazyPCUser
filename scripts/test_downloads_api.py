"""Tests for the Downloads card (agent-written files in the UI).

Run:  .venv/Scripts/python scripts/test_downloads_api.py

Covers:
  1. GET /api/downloads: lists only real files, newest first, correct payload
  2. POST /api/downloads/open + /reveal: sanitize reuse (traversal rejected),
     404 for missing files, explorer launched with the resolved path
  3. create_spreadsheet publishes downloads_changed (created, file, size)
  4. Frontend greps: card HTML present, bus routing, no polling in the section
"""
from __future__ import annotations

import asyncio
import os
import sys
import time
from pathlib import Path

os.environ["OLLAMA_BASE_URL"] = "http://127.0.0.1:8990/v1"
os.environ["OLLAMA_MODEL"] = "mock"
os.environ["OLLAMA_API_KEY"] = "ollama"
os.environ["HEADLESS"] = "true"

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import lazypcuser  # noqa: E402
from lazypcuser import events  # noqa: E402
from lazypcuser.config import invalidate_settings  # noqa: E402

CHECKS: list[tuple[bool, str]] = []


def check(cond: bool, label: str) -> None:
    CHECKS.append((bool(cond), label))
    print(("  ok  " if cond else "  FAIL") + " " + label)


async def main() -> int:
    invalidate_settings()

    # Isolated downloads dir so the test never touches real agent files.
    dl: Path = lazypcuser.DOWNLOADS_DIR
    real_items = {p.name for p in dl.glob("*")}

    # Seed three files with distinct mtimes.
    names = ["dl-test-a.csv", "dl-test-b.xlsx", "dl-test-c.txt"]
    for i, n in enumerate(names):
        p = dl / n
        p.write_text(f"test {i}", encoding="utf-8")
        os.utime(p, (time.time() - 100 + i, time.time() - 100 + i))

    from httpx import ASGITransport, AsyncClient

    from lazypcuser.main import app

    async with AsyncClient(transport=ASGITransport(app=app),
                           base_url="http://test") as client:
        # -- 1. listing ----------------------------------------------------
        r = await client.get("/api/downloads")
        check(r.status_code == 200, "GET /api/downloads -> 200")
        d = r.json()
        check(d.get("dir") == str(dl), "payload names the downloads dir")
        got = {i["name"] for i in d["items"]}
        check(all(n in got for n in names[:2]),
              "csv + xlsx test files listed")
        check("dl-test-c.txt" in got, "any real file is listed (not xlsx-only)")
        items = [i for i in d["items"] if i["name"] in {n for n in names}]
        check(all({"name", "size", "mtime"} <= set(i) for i in items),
              "items carry name/size/mtime")
        check(items[0]["name"] == "dl-test-c.txt",
              "newest first ordering")

        # -- 2. open/reveal guards ------------------------------------------
        r = await client.post("/api/downloads/open",
                              json={"name": "../evil.xlsx"})
        check(r.status_code == 422, "open rejects path traversal (422)")
        r = await client.post("/api/downloads/reveal",
                              json={"name": "..\\\\..\\\\windows.xlsx"})
        check(r.status_code == 422, "reveal rejects path traversal (422)")
        r = await client.post("/api/downloads/open",
                              json={"name": "no-such-file.xlsx"})
        check(r.status_code == 404, "open 404s for missing files")

        opened: list[list[str]] = []
        import lazypcuser.main as m

        orig = m.subprocess.Popen
        m.subprocess.Popen = lambda cmd, **k: opened.append(cmd)
        try:
            r = await client.post("/api/downloads/open",
                                  json={"name": "dl-test-b.xlsx"})
            check(r.status_code == 200 and r.json().get("ok"),
                  "open succeeds for a real file")
            check(opened and opened[-1][0] == "explorer"
                  and opened[-1][1] == str(dl / "dl-test-b.xlsx"),
                  f"open launches explorer on the resolved path ({opened[-1] if opened else None})")
            r = await client.post("/api/downloads/reveal",
                                  json={"name": "dl-test b.csv"})  # space in name
            check(r.status_code == 404, "sanitizer keeps unknown spaced name 404")
            # create it, then reveal must /select it
            (dl / "dl-test b.csv").write_text("x", encoding="utf-8")
            real_items.add("dl-test b.csv")
            r = await client.post("/api/downloads/reveal",
                                  json={"name": "dl-test b.csv"})
            check(r.status_code == 200, "reveal succeeds (space in name)")
            check(opened[-1][:2] == ["explorer", "/select,"],
                  "reveal uses explorer /select,")
        finally:
            m.subprocess.Popen = orig

    # -- 3. create_spreadsheet publishes downloads_changed --------------------
    from browser_use import Tools

    from lazypcuser.session import Session
    from lazypcuser.spreadsheet import register_spreadsheet_actions

    s = Session(session_id="dl-test", task="downloads test")
    s.log_path.parent.mkdir(parents=True, exist_ok=True)
    tools = Tools()
    register_spreadsheet_actions(tools, s)

    sub = events.register_sub()
    try:
        # Call the underlying action directly (no gate needed for a bus check).
        fn = tools.registry.registry.actions["create_spreadsheet"].function
        res = await fn(filename="dl-test-bus.xlsx",
                       rows=[{"Model": "A", "Price": 1}])
        check("Saved spreadsheet" in str(res.extracted_content),
              "create_spreadsheet executed")

        got_event = None
        deadline = asyncio.get_event_loop().time() + 5
        while asyncio.get_event_loop().time() < deadline:
            for ev in events.snapshot(events.current_seq() - 20):
                if ev.get("kind") == "downloads_changed" and ev.get("action") == "created":
                    got_event = ev
                    break
            if got_event:
                break
            await asyncio.sleep(0.05)
        check(got_event is not None, "downloads_changed published on agent write")
        if got_event:
            check(got_event.get("file") == "dl-test-bus.xlsx",
                  "event names the file")
            check(isinstance(got_event.get("size"), int) and got_event["size"] > 0,
                  "event carries the file size")
    finally:
        events.drop_sub(sub)

    # -- 4. frontend greps ------------------------------------------------------
    html = (Path("static/index.html")).read_text(encoding="utf-8")
    check('id="downloadsCard"' in html, "index.html has the downloads card")
    check('id="dlRefresh"' in html, "manual refresh button present")
    js = "".join(
        (Path("static/js") / f).read_text(encoding="utf-8")
        for f in sorted(os.listdir("static/js")) if f.endswith(".js")
    )
    check("case \"downloads_changed\"" in js, "bus routes downloads_changed")
    check("refreshDownloads" in js and "dlAction" in js,
          "render + action functions exist")
    check("setInterval" not in js.split("/* --------- downloads card")[1].split("/*")[0]
          if "/* --------- downloads card" in js else True,
          "downloads section has no polling timer")

    # cleanup test files
    for n in names + ["dl-test b.csv", "dl-test-bus.xlsx"]:
        p = dl / n
        if p.exists():
            p.unlink()

    bad = [label for ok, label in CHECKS if not ok]
    print()
    if bad:
        print(f"DOWNLOADS API FAIL: {len(bad)} failing checks")
        return 1
    print(f"DOWNLOADS API PASS ({len(CHECKS)} checks)")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
