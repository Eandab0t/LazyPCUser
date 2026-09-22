"""Tests for the persistent-profile manager: /api/profile/{,create,open,stop,wipe}.

Run:  .venv/Scripts/python scripts/test_profile_manager.py

Sandboxed: .env points at a temp file; the pool singleton is stubbed so no
real browser ever launches; "Explorer" is never actually opened.
"""
from __future__ import annotations

import sys
import tempfile
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

_CHECKS = 0


def check(cond: bool, what: str) -> None:
    global _CHECKS
    _CHECKS += 1
    if not cond:
        print(f"FAIL: {what}")
        raise SystemExit(1)


def wait_for_bus(kind: str, pred, timeout: float = 10.0):
    from lazypcuser import events
    deadline = time.time() + timeout
    seen: list[dict] = []
    while time.time() < deadline:
        seen = [e for e in events.snapshot(0) if e["kind"] == kind]
        if pred(seen):
            return seen
        time.sleep(0.05)
    return seen


def main() -> int:
    import lazypcuser
    tmp = Path(tempfile.mkdtemp(prefix="lpu-pf-test-"))
    lazypcuser.DATA_DIR = tmp
    lazypcuser.LOG_DIR = tmp / "runs"
    lazypcuser.LOG_DIR.mkdir(parents=True, exist_ok=True)

    from lazypcuser import envfile
    envp = tmp / ".env"
    envp.write_text("", encoding="utf-8")
    real_env_path = envfile.env_path
    envfile.env_path = lambda: envp

    # Sandbox the queue singleton BEFORE anything imports main (its __init__
    # loads the real queue.json; the lifespan kicks a real worker otherwise).
    import lazypcuser.queue as qmod
    qmod._QUEUE_FILE = tmp / "queue.json"
    qmod._QUEUE_FILE.write_text("", encoding="utf-8")
    qmod.queue.items = []
    qmod.queue.paused = False
    # Decouple the worker from the pool entirely: nothing is queued in this
    # suite, so capacity 0 keeps the loop idle (real _free_capacity would
    # poke FakePool internals it does not have and spin the worker).
    qmod.queue._free_capacity_fn = lambda: 0

    # ---- stub the pool: controllable state, no browser -------------------
    # (endpoints import the singleton function-locally, so stub its home module)
    import lazypcuser.browserpool as bpmod

    class FakePool:
        def __init__(self):
            self.is_running = False
            self.busy = False
            self.shutdowns = 0
            self.parallel_tabs = 1
            self.persistent_profile = False
            self._kwargs_factory = lambda: {}

        def configure_parallel(self, n):
            self.parallel_tabs = n

        def start_watchdog(self):
            pass

        async def shutdown(self):
            self.shutdowns += 1
            self.is_running = False

    fake = FakePool()
    real_pool = bpmod.pool
    bpmod.pool = fake

    opened: list[str] = []

    import subprocess as _subprocess_mod

    class _PO:
        def Popen(self, argv, **kw):
            opened.append(argv[1] if len(argv) > 1 else "")

    real_popen = _subprocess_mod.Popen
    _subprocess_mod.Popen = _PO().Popen  # never open a real Explorer

    from fastapi.testclient import TestClient
    from lazypcuser.main import app

    try:
        with TestClient(app) as client:
            profile_dir = tmp / "profile"

            # ---- status: unconfigured ------------------------------
            r = client.get("/api/profile")
            check(r.status_code == 200, "status 200")
            d = r.json()
            check(d["configured"] is False and d["env_value"] == "",
                  "status: unconfigured when .env is empty")
            check(d["exists"] is False and d["pool_running"] is False,
                  "status: exists/pool flags false")

            # ---- open/wipe refuse without a configured profile ------
            r = client.post("/api/profile/open")
            check(r.status_code == 409, "open: 409 with nothing configured")
            r = client.post("/api/profile/wipe")
            check(r.status_code == 409, "wipe: 409 with nothing configured")

            # ---- create: validation + happy path --------------------
            r = client.post("/api/profile/create",
                            json={"path": "  \n\t "})
            check(r.status_code == 422, "create: blank path rejected")
            r = client.post("/api/profile/create", json={"path": "\\\\/server/share"})
            check(r.status_code == 422, "create: UNC share path rejected")
            r = client.post("/api/profile/create", json={"path": "C:\\"})
            check(r.status_code == 422,
                  "create: drive-root path rejected")
            p_file = tmp / "afile.txt"
            p_file.write_text("x", encoding="utf-8")
            r = client.post("/api/profile/create", json={"path": str(p_file)})
            check(r.status_code == 400, "create: existing file rejected")
            r = client.post("/api/profile/create", json={"path": "x:y"})
            check(r.status_code >= 400,
                  "create: bad shape rejected (422 shape / 400 create)")
            r = client.post("/api/profile/create", json={"path": ""})
            check(r.status_code == 422, "create: empty rejected (422)")

            r = client.post("/api/profile/create", json={"path": str(profile_dir)})
            check(r.status_code == 200 and r.json()["ok"] is True,
                  "create: 200 happy path")
            check(profile_dir.is_dir(), "create: folder created")
            check("BROWSER_PROFILE_DIR=" in envp.read_text(encoding="utf-8"),
                  "create: persisted to .env")
            check(r.json()["restart_required"] is True,
                  "create: restart_required reported")
            evs = wait_for_bus("profile_changed",
                               lambda e: any(x.get("action") == "enabled" for x in e))
            check(any(x.get("action") == "enabled" for x in evs),
                  "create: profile_changed(enabled) on the bus")
            from lazypcuser import events as _ev
            check(any(e["kind"] == "config_changed"
                      and "BROWSER_PROFILE_DIR" in e.get("changed", [])
                      for e in _ev.snapshot(0)),
                  "create: config_changed broadcast too")

            # ---- status: configured + exists ------------------------
            r = client.get("/api/profile")
            d = r.json()
            check(d["configured"] is True and d["exists"] is True,
                  "status: configured + exists after create")
            check(d["env_value"] == str(profile_dir),
                  "status: env_value mirrors .env")

            # ---- create twice: idempotent, no error -----------------
            r = client.post("/api/profile/create", json={"path": str(profile_dir)})
            check(r.status_code == 200, "create: re-create is idempotent")

            # ---- open: pool states ----------------------------------
            r = client.post("/api/profile/open")
            check(r.status_code == 200 and r.json()["pool_stopped"] is False,
                  "open: 200 when browser is down")
            check(len(opened) == 1 and opened[0] == str(profile_dir),
                  "open: explorer invoked with the profile path")
            fake.is_running = True
            r = client.post("/api/profile/open")
            check(r.status_code == 200 and r.json()["pool_stopped"] is True
                  and fake.shutdowns == 1,
                  "open: stops an idle browser first, reports it")
            check(len(opened) == 2, "open: still opened after stopping")
            fake.is_running = True
            fake.busy = True
            r = client.post("/api/profile/open")
            check(r.status_code == 409 and "running" in r.json()["detail"],
                  "open: 409 while a task is running")
            fake.busy = False

            # ---- stop ------------------------------------------------
            fake.is_running = False
            r = client.post("/api/profile/stop")
            check(r.status_code == 200 and r.json()["stopped"] is False,
                  "stop: no-op when browser is down")
            fake.is_running = True
            r = client.post("/api/profile/stop")
            check(r.status_code == 200 and r.json()["stopped"] is True,
                  "stop: shuts down an idle browser")
            check(fake.shutdowns == 2, "stop: shutdown called once")
            fake.is_running = True
            fake.busy = True
            r = client.post("/api/profile/stop")
            check(r.status_code == 409, "stop: 409 while a task is running")
            fake.busy = False

            # ---- wipe guards -----------------------------------------
            fake.is_running = True
            r = client.post("/api/profile/wipe")
            check(r.status_code == 409 and "close it first" in r.json()["detail"],
                  "wipe: 409 while the browser is up")
            fake.is_running = False

            # point the profile at the project's own folder: must refuse
            project = Path(lazypcuser.__file__).resolve().parent.parent
            r = client.post("/api/profile/create", json={"path": str(project)})
            check(r.status_code == 200, "create: project path itself accepted")
            r = client.post("/api/profile/wipe")
            check(r.status_code == 400 and "installation" in r.json()["detail"],
                  "wipe: refuses the install folder")
            check(project.exists(), "wipe: install folder untouched")
            # repair .env back to the normal profile dir
            r = client.post("/api/profile/create", json={"path": str(profile_dir)})

            # home-folder guard
            r = client.post("/api/profile/create", json={"path": str(Path.home())})
            check(r.status_code == 200, "create: home path accepted (it is a dir)")
            r = client.post("/api/profile/wipe")
            check(r.status_code == 400 and "home" in r.json()["detail"],
                  "wipe: refuses the home folder")
            check(Path.home().exists(), "wipe: home folder untouched")
            # repair .env back to the real profile dir after the home guard
            r = client.post("/api/profile/create", json={"path": str(profile_dir)})
            check(r.status_code == 200, "create: re-point after home guard")

            # ---- wipe: happy path ------------------------------------
            r = client.post("/api/profile/wipe")
            check(r.status_code == 200 and r.json()["deleted"] == str(profile_dir),
                  "wipe: deletes the folder and reports it")
            check(not profile_dir.exists(), "wipe: folder really gone")
            envtxt = envp.read_text(encoding="utf-8")
            check(envtxt.count("BROWSER_PROFILE_DIR=") == 1
                  and "BROWSER_PROFILE_DIR= \n" not in envtxt
                  and "BROWSER_PROFILE_DIR=\n" in envtxt,
                  "wipe: .env key unset (empty), exactly once")
            check(r.json()["restart_required"] is True,
                  "wipe: restart_required reported")
            evs = wait_for_bus("profile_changed",
                               lambda e: any(x.get("action") == "wiped" for x in e))
            check(any(x.get("action") == "wiped" for x in evs),
                  "wipe: profile_changed(wiped) on the bus")

            # ---- wipe when already gone -------------------------------
            r = client.post("/api/profile/create", json={"path": str(profile_dir)})
            shutil.rmtree(profile_dir)  # folder present in .env but gone on disk
            r = client.post("/api/profile/wipe")
            check(r.status_code == 200 and r.json()["deleted"] is None,
                  "wipe: tolerates an already-missing folder")

            # ---- backup was made somewhere along the line -------------
            baks = list(tmp.glob(".env.bak.*"))
            check(len(baks) >= 1, "at least one timestamped .env backup exists")

        print(f"PROFILE MANAGER PASS - {_CHECKS} checks")
        return 0
    finally:
        _subprocess_mod.Popen = real_popen
        bpmod.pool = real_pool
        envfile.env_path = real_env_path


import shutil  # noqa: E402  (used inside main; import after sys.path fix)

if __name__ == "__main__":
    raise SystemExit(main())
