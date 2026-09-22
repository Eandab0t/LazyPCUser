"""LazyPCUser web server: REST + SSE API and the single-page UI."""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shutil
import subprocess
import time
import uuid
from pathlib import Path
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any, Callable

import httpx
import lazypcuser
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import events
from . import instructions
from . import scheduler as scheduler_mod
from .config import get_settings, invalidate_settings
from .queue import queue
from .runner import start_session
from .session import Session, _FINAL_STATUSES

_ACTIVE: dict[str, Session] = {}


def _prune_once() -> int:
    """Drop finished sessions from _ACTIVE (returns how many were dropped).

    A session that ran to completion used to sit in _ACTIVE forever unless the
    UI explicitly DELETEd it - a slow leak across a long-lived server (its
    event log stays in memory too). The durable copy is in History + the run
    log file, so pruning loses nothing."""
    doomed = [sid for sid, s in _ACTIVE.items()
              if s.status in _FINAL_STATUSES]
    for sid in doomed:
        _ACTIVE.pop(sid, None)
    return len(doomed)


async def _prune_finished_sessions() -> None:
    """Prune on a small timer; 30s grace so the UI can still open a
    just-finished session's snapshot before it leaves _ACTIVE."""
    while True:
        await asyncio.sleep(30)
        _prune_once()


# ------------------------------------------------- close on last UI tab
_UI_DISCONNECTED_AT: float | None = None  # monotonic; None = a UI tab is open


def install_shutdown_hook(hook: Callable[[], None]) -> None:
    """Launchers call this to become shutdown-aware (and thus close-on-last-tab
    aware). The watcher only arms when a hook exists: the feature needs a
    process-level exit path, which bare ASGI contexts (tests, `uvicorn
    lazypcuser.main:app`) must never trigger."""
    global request_server_shutdown
    request_server_shutdown = hook

def _ui_busy() -> str | None:
    """Reason the process must stay up, or None if idle from the UI's view.

    Finished sessions don't count (done runs are history, not work); a
    queue worker mid-task or with items waiting does - closing the tab must
    never strand a durable queue."""
    for session in _ACTIVE.values():
        if session.status not in _FINAL_STATUSES:
            return f"session {session.id} is {session.status}"
    if queue.has_work():
        return "queue worker is active"
    return None


async def _maybe_shutdown_when_ui_closes() -> None:
    """Opt-in close-on-last-tab: exit when the last open UI tab stays gone.

    The global SSE stream /api/events is the UI's lifeline, so the count of
    live streams is exactly 'how many tabs are open'. After the last one
    disconnects we wait a grace period (reloads, accidental closes, and
    browser-driven reconnect churn all land inside it); the shutdown is
    cancelled if any tab reconnects in time. Refuses while anything is
    actually busy - an unfinished run or an active queue worker keeps the
    process alive, whatever the tab count does.

    Armed only when a launcher installed a shutdown hook (install_shutdown_hook):
    there is no safe process-exit otherwise, and in-process test servers must
    never have their host killed out from under them."""
    global _UI_DISCONNECTED_AT
    while True:
        await asyncio.sleep(0.5)
        if request_server_shutdown is None or _UI_DISCONNECTED_AT is None:
            continue
        settings = get_settings()
        if not settings.shutdown_when_ui_closes:
            continue
        grace = max(1, settings.ui_idle_shutdown_seconds)
        elapsed = time.monotonic() - _UI_DISCONNECTED_AT
        if elapsed < grace:
            continue
        busy = _ui_busy()
        if busy is not None:
            # Keep _UI_DISCONNECTED_AT armed: if the user closes the tab during
            # a run and never comes back, the shutdown must fire the moment the
            # work ends. Reconnecting tabs rearm the timestamp themselves.
            continue
        print(f"[shutdown] last UI tab closed {elapsed:.1f}s ago - shutting down")
        await _teardown_and_exit()


# Graceful-exit hook installed by the launchers (main.py console run,
# tray_app.py hosted thread). Also the arming switch for close-on-last-tab:
# None (tests, `uvicorn lazypcuser.main:app`) keeps the watcher disarmed.
request_server_shutdown: Callable[[], None] | None = None


async def _teardown_and_exit() -> None:
    """Shut the process down after the last UI tab stayed gone too long.

    With a launcher-installed hook: hand control back so uvicorn unwinds and
    the lifespan finally-block closes the pool (the agent browser window),
    stops the scheduler and flushes everything properly - the tray icon is
    taken down by tray_app.py's thread watcher. Without a hook there is no
    graceful path that works in every launch mode (signal handlers cannot be
    installed from the tray's non-main thread), so do the critical teardown
    inline and hard-exit; os._exit ends BOTH console and tray modes."""
    events.publish("server_shutdown", reason="ui_closed")
    for session in list(_ACTIVE.values()):
        session.status = "stopped"
        session.stop_requested = True
    hook = request_server_shutdown
    if hook is not None:
        await asyncio.sleep(0.2)  # let the SSE server_shutdown event flush out
        hook()
        return
    with contextlib.suppress(Exception):
        from .browserpool import pool
        await pool.shutdown()
    await asyncio.sleep(0.3)  # let the SSE server_shutdown event flush out
    os._exit(0)


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    """Startup/shutdown as a lifespan context (on_event is deprecated)."""
    # The shared agent window is owned by the pool: one window for the whole
    # app, one tab per task (see browserpool.py).
    from .runner import run_orphan_sweep, setup_pool
    setup_pool()
    run_orphan_sweep()  # kill leftover automation browsers from a crashed run
    # External-close watchdog: if the agent window is closed by hand while
    # idle, quietly bring it back before the next task needs it. Stopped by
    # pool.shutdown() on app shutdown.
    from .browserpool import pool
    pool.start_watchdog()
    # Queue sessions register themselves in _ACTIVE so the UI can watch them.
    queue.session_sink = lambda session: _ACTIVE.setdefault(session.id, session)
    pruner = asyncio.create_task(_prune_finished_sessions())
    queue._kick()  # resume any persisted queue after a restart
    # Cowork-style scheduled tasks: due schedules enqueue into the durable
    # queue on a small tick loop. DISABLE_SCHEDULER=1 keeps it off (tests).
    from .scheduler import start as sched_start, stop as sched_stop
    sched_task = sched_start()
    # Opt-in close-on-last-tab (SHUTDOWN_WHEN_UI_CLOSES): when the last UI tab
    # disconnects its SSE stream and nothing is running, exit the process so
    # closing the browser tab closes the local AI with it.
    watcher = asyncio.create_task(_maybe_shutdown_when_ui_closes())
    try:
        yield
    finally:
        watcher.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await watcher
        await sched_stop(sched_task)
        pruner.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await pruner
        # Close the shared browser window with the app; also end any live SSE
        # streams so browser tabs of the UI do not hang on a dead server.
        for session in list(_ACTIVE.values()):
            session.status = "stopped"
            session.stop_requested = True
        with contextlib.suppress(Exception):
            await pool.shutdown()


app = FastAPI(title="LazyPCUser", version=lazypcuser.__version__,
              lifespan=_lifespan)


# --------------------------------------------------------------------- models
class StartBody(BaseModel):
    task: str = Field(min_length=3, max_length=4000)


class ChipBody(BaseModel):
    label: str = Field(default="", max_length=40)  # empty -> derived from text
    text: str = Field(min_length=3, max_length=4000)


class ApprovalBody(BaseModel):
    approval_id: str
    action: str  # approve | deny | cancel | reply
    params: dict[str, Any] | None = None
    comment: str | None = None
    reply: str | None = None


# ------------------------------------------------------------------ helpers
def _get_session(session_id: str) -> Session:
    session = _ACTIVE.get(session_id)
    if not session:
        raise HTTPException(404, "No such active session (finished sessions stay in History).")
    return session


def _ollama_root() -> str:
    base = get_settings().base_url
    return base[:-3] if base.endswith("/v1") else base


# ---------------------------------------------------------------------- api

# ------------------------------------------------------------- settings/env
@app.get("/api/env")
async def api_env_get():
    """The .env file as the Settings page renders it: grouped keys with
    current values, defaults for absent ones, and any keys present in the
    file that this form can't edit (surfaced, never hidden)."""
    from . import envfile
    return envfile.read_env()


class EnvUpdateBody(BaseModel):
    updates: dict[str, str]


class OllamaPickBody(BaseModel):
    model: str = Field(min_length=1, max_length=120)


class OllamaPullBody(BaseModel):
    model: str = Field(min_length=1, max_length=120)


class OllamaVisionBody(BaseModel):
    model: str = Field(min_length=1, max_length=120)
    role: str = Field(pattern="^(agent|desktop)$")
    enabled: bool = True


class ProfileBody(BaseModel):
    path: str = Field(min_length=1, max_length=400)


@app.post("/api/env")
async def api_env_update(body: EnvUpdateBody):
    """Validate + apply .env changes with a timestamped backup, then broadcast
    config_changed. All-or-nothing: one bad value means nothing is written.
    The RUNNING process is not touched - the UI shows a restart banner."""
    from . import envfile
    try:
        result = envfile.update_env(body.updates)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    events.publish("config_changed", changed=result["changed"],
                   backup=result["backup"], restart_required=True)
    return result


@app.get("/api/env/diff")
async def api_env_diff():
    """Keys where the running process disagrees with .env (restart pending)."""
    from . import envfile
    return {"diffs": envfile.describe_effective_vs_env()}


@app.get("/api/env/groups")
async def api_env_groups():
    """Key registry (metadata: kinds/defaults/help/risky flags) - no values."""
    from . import envfile
    return {"groups": envfile.groups()}


@app.get("/api/config")
async def api_config():
    s = get_settings()
    return {
        "model": s.model,
        "base_url": s.base_url,
        "host": s.host,
        "port": s.port,
        "max_steps": s.max_steps,
        "step_timeout": s.step_timeout,
        "gate_mode": s.gate_mode,
        "use_vision": s.use_vision,
        "result_validation": bool(s.result_validation),
        "headless": s.headless,
        "trusted_domains": sorted(s.extra_trusted_domains | {"localhost", "127.0.0.1"}),
        "persistent_profile": bool(s.browser_profile_dir),
        "parallel_tabs": 1 if s.browser_profile_dir else max(1, min(s.parallel_tabs, 3)),
        "desktop_control": bool(s.desktop_control),
        "desktop_vision_model": s.desktop_vision_model,
    }


@app.get("/api/ollama/status")
async def api_ollama_status():
    """Report whether the LLM backend answers, which models are pulled, and
    which of them look vision-capable (with the current vision settings so the
    UI can offer one-click assignment)."""
    settings = get_settings()
    try:
        async with httpx.AsyncClient(timeout=3) as client:
            resp = await client.get(f"{_ollama_root()}/api/tags")
        resp.raise_for_status()
        models = [m.get("name", "?") for m in resp.json().get("models", [])]
        return {
            "ok": True,
            "models": models,
            "active": settings.model,
            "vision_models": [m for m in models if _is_vision_model(m)],
            "use_vision": settings.use_vision,
            "desktop_vision_model": settings.desktop_vision_model,
        }
    except Exception as exc:
        return {"ok": False, "models": [], "error": f"{type(exc).__name__}: {exc}",
                "root": _ollama_root(), "active": settings.model,
                "vision_models": [], "use_vision": settings.use_vision,
                "desktop_vision_model": settings.desktop_vision_model}


_MODEL_RE = re.compile(r"[A-Za-z0-9._\-/]+(:[A-Za-z0-9._\-]+)?")
_pull_running = False  # one pull at a time (Ollama serializes downloads anyway)
_PULL_TASKS: set = set()  # strong refs so a running puller can't be GC'd


def _valid_model_name(name: str) -> bool:
    # '/' is legitimate (hf.co/org/model style), '..' never is.
    return bool(_MODEL_RE.fullmatch(name)) and ".." not in name


# Name fragments that reliably indicate a vision-capable model. Kept
# deliberately narrow - a false "vision" badge only wastes a click, but the
# assignments themselves are gated on the model actually being pulled.
_VISION_FRAGMENTS = (
    "vision", "vl", "llava", "bakllava", "moondream", "minicpm-v",
    "minicpmv", "cogvlm", "qwen2-vl", "qwen2.5-vl", "qvq",
)


def _is_vision_model(name: str) -> bool:
    """Cheap heuristic on the model's name: does it look vision-capable?"""
    n = name.lower()
    base = n.split(":")[0]  # 'vl' is judged on the name, not the tag
    for frag in _VISION_FRAGMENTS:
        if frag in n:
            # 'vl' only counts with boundaries: separators, digits, or string
            # edges (qwen2-vl, qwen2.5vl) - not inside a word ("travel") or
            # spliced onto a tag (evil:vl-hunter).
            if frag == "vl" and not re.search(r"(^|[.\-_0-9])vl([.\-_0-9]|$)", base):
                continue
            return True
    return False


def _set_vision_env(updates: dict) -> dict:
    """Persist vision settings via the safe envfile writer and live-apply
    them (settings are re-read per session start, so no restart needed)."""
    from . import envfile
    result = envfile.update_env(updates)
    for key, val in updates.items():
        os.environ[key] = str(val)
    from .config import invalidate_settings
    invalidate_settings()
    return result


@app.post("/api/ollama/pick")
async def api_ollama_pick(body: OllamaPickBody):
    """Make a model the active one: persisted to .env via the safe envfile
    writer (backup first) AND applied to the running process immediately -
    build_llm() reads settings at every session start, so the next task uses
    it with no restart. 409 unless the model is actually in Ollama's list."""
    from . import envfile, events as _events
    name = body.model.strip()
    if not _valid_model_name(name):
        raise HTTPException(422, f"not a plausible model name: {name!r}")
    try:
        async with httpx.AsyncClient(timeout=3) as client:
            resp = await client.get(f"{_ollama_root()}/api/tags")
        models = [m.get("name", "") for m in resp.json().get("models", [])]
    except Exception:
        raise HTTPException(503, f"LLM backend not reachable at {_ollama_root()}")
    if name not in models:
        raise HTTPException(409, f"model {name!r} is not pulled in Ollama - pull it first")
    try:
        result = envfile.update_env({"OLLAMA_MODEL": name})
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    os.environ["OLLAMA_MODEL"] = name
    from .config import invalidate_settings
    invalidate_settings()
    _events.publish("ollama_changed", action="picked", model=name,
                    restart_required=False)
    _events.publish("config_changed", changed=["OLLAMA_MODEL"],
                    backup=result.get("backup"), restart_required=False)
    return {"ok": True, "model": name, "backup": result.get("backup"),
            "applied_live": True}


@app.post("/api/ollama/vision")
async def api_ollama_vision(body: OllamaVisionBody):
    """One-click vision assignment from the model manager.

    role="agent": set/clear USE_VISION - page screenshots go to the ACTIVE
    agent model (409 unless it is vision-capable; the model does not change).
    role="desktop": set/clear DESKTOP_VISION_MODEL to this model - the small
    vision model that describes desktop screenshots. Both live-apply (settings
    are re-read per session start) and persist to .env with a backup."""
    from . import envfile, events as _events
    name = body.model.strip()
    if not _valid_model_name(name):
        raise HTTPException(422, f"not a plausible model name: {name!r}")
    try:
        async with httpx.AsyncClient(timeout=3) as client:
            resp = await client.get(f"{_ollama_root()}/api/tags")
        models = [m.get("name", "") for m in resp.json().get("models", [])]
    except Exception:
        raise HTTPException(503, f"LLM backend not reachable at {_ollama_root()}")
    if name not in models:
        raise HTTPException(409, f"model {name!r} is not pulled in Ollama - pull it first")
    settings = get_settings()
    if body.role == "agent":
        if body.enabled and not _is_vision_model(name):
            raise HTTPException(
                409, f"model {name!r} does not look vision-capable - "
                     "USE_VISION would send screenshots it cannot read")
        if not body.enabled and not settings.use_vision:
            return {"ok": True, "role": "agent", "enabled": False,
                    "applied_live": True, "already": True}
        updates = {"USE_VISION": "true" if body.enabled else "false"}
        changed = ["USE_VISION"]
        applied = body.enabled
    else:  # desktop
        if not body.enabled and not settings.desktop_vision_model:
            return {"ok": True, "role": "desktop", "enabled": False,
                    "applied_live": True, "already": True}
        if not body.enabled and settings.desktop_vision_model != name:
            raise HTTPException(
                409, f"DESKTOP_VISION_MODEL is {settings.desktop_vision_model!r}, "
                     f"not {name!r} - nothing to clear")
        updates = {"DESKTOP_VISION_MODEL": name if body.enabled else ""}
        changed = ["DESKTOP_VISION_MODEL"]
        applied = body.enabled
    try:
        result = _set_vision_env(updates)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    _events.publish("ollama_changed", action="vision", role=body.role,
                    model=name, enabled=body.enabled, restart_required=False)
    _events.publish("config_changed", changed=changed,
                    backup=result.get("backup"), restart_required=False)
    return {"ok": True, "role": body.role, "model": name,
            "enabled": body.enabled, "backup": result.get("backup"),
            "applied_live": applied}


@app.post("/api/ollama/pull")
async def api_ollama_pull(body: OllamaPullBody):
    """Pull a model from Ollama's registry, streaming progress over the global
    SSE bus (ollama_changed events: pulling/{pct}/{status} → success/error).
    One pull at a time; the request returns as soon as the background puller
    is started."""
    global _pull_running
    name = body.model.strip()
    if not _valid_model_name(name):
        raise HTTPException(422, f"not a plausible model name: {name!r}")
    if _pull_running:
        raise HTTPException(409, "a model pull is already running")
    try:
        async with httpx.AsyncClient(timeout=3) as client:
            await client.get(f"{_ollama_root()}/api/tags")
    except Exception:
        raise HTTPException(503, f"LLM backend not reachable at {_ollama_root()}")
    _pull_running = True

    async def _puller() -> None:
        global _pull_running
        last_pct = -1
        try:
            events.publish("ollama_changed", action="pulling", model=name, pct=0)
            timeout = httpx.Timeout(10.0, read=600.0)  # pulls stream quietly
            async with httpx.AsyncClient(timeout=timeout) as client:
                async with client.stream(
                        "POST", f"{_ollama_root()}/api/pull",
                        json={"name": name, "stream": True}) as resp:
                    if resp.status_code != 200:
                        detail = (await resp.aread()).decode("utf-8", "replace")[:200]
                        events.publish("ollama_changed", action="error", model=name,
                                       error=f"ollama: {resp.status_code} {detail}")
                        return
                    async for line in resp.aiter_lines():
                        if not line.strip():
                            continue
                        try:
                            chunk = json.loads(line)
                        except ValueError:
                            continue
                        if chunk.get("error"):
                            events.publish("ollama_changed", action="error", model=name,
                                           error=str(chunk["error"])[:300])
                            return
                        status = chunk.get("status") or ""
                        total, done = chunk.get("total"), chunk.get("completed")
                        pct = int(done * 100 / total) if total and done is not None else None
                        if pct is not None and pct == last_pct and not status:
                            continue  # don't spam the bus with identical percents
                        if pct is not None:
                            last_pct = pct
                        events.publish("ollama_changed", action="pulling", model=name,
                                       pct=pct, status=status or None)
            events.publish("ollama_changed", action="success", model=name)
        except Exception as exc:
            events.publish("ollama_changed", action="error", model=name,
                           error=f"{type(exc).__name__}: {exc}")
        finally:
            _pull_running = False

    task = asyncio.get_running_loop().create_task(_puller())
    _PULL_TASKS.add(task)
    task.add_done_callback(_PULL_TASKS.discard)
    return {"ok": True, "model": name, "streaming": "ollama_changed on /api/events"}


# ------------------------------------------------------------ profile manager
def _valid_profile_path(raw: str) -> bool:
    """Plausible profile FOLDER: no control chars, not a machine share (the
    README warns never to put a profile on one), not a filesystem or drive
    root (C:\\, C:, /, \\)."""
    if not raw or any(ord(c) < 32 for c in raw):
        return False
    raw = raw.strip()
    if not raw:
        return False
    if re.fullmatch(r"[A-Za-z]:[\\/]?|[\\/]+", raw):
        return False
    p = Path(raw).expanduser()
    if str(p).startswith("\\\\"):  # UNC \\server\share
        return False
    if p.parent == p:  # drive root (C:\, /)
        return False
    return True


def _profile_env_value() -> str:
    """BROWSER_PROFILE_DIR as the .env file says it, so the card reflects what
    a restart will apply. Fall back to the process env ONLY when the key is
    absent from .env - an explicit empty value means wiped, and must not be
    resurrected from a stale process env."""
    from . import envfile
    path = envfile.env_path()
    values, _ = envfile.parse(
        path.read_text(encoding="utf-8") if path.exists() else "")
    if "BROWSER_PROFILE_DIR" in values:
        return values["BROWSER_PROFILE_DIR"].strip()
    return os.getenv("BROWSER_PROFILE_DIR", "").strip()


@app.get("/api/profile")
async def api_profile_status():
    """Persistent-profile status for the Settings card. Only facts - the
    folder's contents are never listed."""
    from .browserpool import pool
    raw = _profile_env_value()
    p = Path(raw).expanduser() if raw else None
    return {
        "env_value": raw,
        "configured": bool(raw),
        "exists": bool(p and p.exists()),
        "pool_running": pool.is_running,
        "pool_busy": pool.busy,
    }


@app.post("/api/profile/create")
async def api_profile_create(body: ProfileBody):
    """Point BROWSER_PROFILE_DIR at a (new) folder and persist it with a
    backup. The folder is created if missing; the running pool is NOT
    reconfigured - the restart banner covers that."""
    from . import envfile
    raw = body.path.strip().strip('"')
    if not _valid_profile_path(raw):
        raise HTTPException(422, f"not a plausible profile folder path: {raw!r}")
    p = Path(raw).expanduser()
    if p.exists() and not p.is_dir():
        raise HTTPException(400, "that path exists and is a file, not a folder")
    try:
        p.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise HTTPException(400, f"could not create the folder: {exc}")
    try:
        result = envfile.update_env({"BROWSER_PROFILE_DIR": str(p)})
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    events.publish("profile_changed", action="enabled", path=str(p),
                   restart_required=True)
    events.publish("config_changed", changed=["BROWSER_PROFILE_DIR"],
                   backup=result.get("backup"), restart_required=True)
    return {"ok": True, "path": str(p), "backup": result.get("backup"),
            "restart_required": True}


@app.post("/api/profile/open")
async def api_profile_open():
    """Open the persistent-profile folder in the file explorer. If the shared
    browser is up (it holds the profile), it is closed first - a running task
    blocks this rather than being killed mid-run."""
    from .browserpool import pool
    raw = _profile_env_value()
    if not raw:
        raise HTTPException(409, "no persistent profile is configured")
    p = Path(raw).expanduser()
    if not p.exists():
        raise HTTPException(404, "the profile folder does not exist")
    stopped = False
    if pool.is_running:
        if pool.busy:
            raise HTTPException(
                409, "a task is running - stop it or wait for it to finish")
        with contextlib.suppress(Exception):
            await asyncio.wait_for(pool.shutdown(), timeout=30)
        stopped = True
    subprocess.Popen(["explorer", str(p)])
    events.publish("profile_changed", action="revealed", path=str(p))
    return {"ok": True, "path": str(p), "pool_stopped": stopped}


@app.post("/api/profile/stop")
async def api_profile_stop():
    """Close the shared browser window so the profile folder is free. A
    running task blocks this (stop the task first from its approval card)."""
    from .browserpool import pool
    if not pool.is_running:
        return {"ok": True, "stopped": False}
    if pool.busy:
        raise HTTPException(
            409, "a task is running - stop it or wait for it to finish")
    with contextlib.suppress(Exception):
        await asyncio.wait_for(pool.shutdown(), timeout=30)
    events.publish("profile_changed", action="browser_stopped")
    return {"ok": True, "stopped": True}


@app.post("/api/profile/wipe")
async def api_profile_wipe():
    """Delete the persistent profile folder - every login, cookie, and saved
    session in it - and stop pointing .env at it. The shared browser must be
    closed first (it holds the folder). Hard guards refuse to delete a
    filesystem root, the user's home (or its ancestors), or anything containing
    the LazyPCUser installation."""
    from .browserpool import pool
    from . import envfile
    raw = _profile_env_value()
    if not raw:
        raise HTTPException(409, "no persistent profile is configured")
    if pool.is_running:
        raise HTTPException(
            409, "the shared browser is still up - close it first (Stop browser)")
    p = Path(raw).expanduser()
    if not p.exists():
        # already gone: just unset .env
        result = envfile.update_env({"BROWSER_PROFILE_DIR": ""})
        events.publish("profile_changed", action="wiped", path=str(p),
                       restart_required=True)
        return {"ok": True, "deleted": None, "backup": result.get("backup"),
                "restart_required": True}
    home = Path.home().resolve()
    project = Path(lazypcuser.__file__).resolve().parent.parent
    p_res = p.resolve()
    if p_res == p_res.parent:
        raise HTTPException(400, "refusing to delete a filesystem root")
    if p_res == home or p_res in home.parents:
        raise HTTPException(400, "refusing to delete the home folder (or an ancestor of it)")
    if p_res == project or p_res in project.parents:
        raise HTTPException(400, "refusing to delete a folder that contains the LazyPCUser installation")
    if str(p_res).startswith("\\\\"):
        raise HTTPException(400, "refusing to delete a machine-share path")
    try:
        shutil.rmtree(p_res)
    except OSError as exc:
        raise HTTPException(500, f"could not delete the folder: {exc}")
    result = envfile.update_env({"BROWSER_PROFILE_DIR": ""})
    events.publish("profile_changed", action="wiped", path=str(p),
                   restart_required=True)
    events.publish("config_changed", changed=["BROWSER_PROFILE_DIR"],
                   backup=result.get("backup"), restart_required=True)
    return {"ok": True, "deleted": str(p), "backup": result.get("backup"),
            "restart_required": True}


@app.post("/api/sessions")
async def api_start(body: StartBody):
    await _require_ollama()
    session = start_session(body.task.strip())
    _ACTIVE[session.id] = session
    events.publish("session_created", session_id=session.id,
                   task=body.task.strip()[:200], status=session.status)
    return session.snapshot()


async def _require_ollama() -> None:
    try:
        async with httpx.AsyncClient(timeout=3) as client:
            await client.get(f"{_ollama_root()}/api/tags")
    except Exception:
        raise HTTPException(
            503, f"LLM backend not reachable at {_ollama_root()} - is Ollama running? (`ollama serve`)")


class BatchBody(BaseModel):
    tasks: list[str] = Field(min_length=1)


class PauseBody(BaseModel):
    paused: bool


class ReorderBody(BaseModel):
    order: list[str] = Field(min_length=1)


class RetryBody(BaseModel):
    item_id: str | None = None


class QueueUpdateBody(BaseModel):
    task: str = Field(min_length=3, max_length=4000)


class FileNameBody(BaseModel):
    name: str = Field(min_length=1, max_length=200)


# ------------------------------------------------------------- downloads API
@app.get("/api/downloads")
async def api_downloads():
    """Agent-written files in the project's Downloads folder, newest first.

    This folder is the ONLY place agent file-writes land (create_spreadsheet
    sanitizes names into it), so the card cannot become a general file
    browser - by design. Symlinks/dirs are skipped.
    """
    items: list[dict] = []
    for p in lazypcuser.DOWNLOADS_DIR.iterdir():
        try:
            if not p.is_file() or p.is_symlink():
                continue
            st = p.stat()
        except OSError:
            continue  # a file vanishing mid-walk is fine
        items.append({
            "name": p.name,
            "size": st.st_size,
            "mtime": st.st_mtime,
        })
    items.sort(key=lambda i: i["mtime"], reverse=True)
    return {"dir": str(lazypcuser.DOWNLOADS_DIR), "items": items}


@app.post("/api/downloads/open")
async def api_downloads_open(body: FileNameBody):
    """Open one agent-written file with its default Windows application.

    Guards: the name must sanitize to a single safe component inside
    DOWNLOADS_DIR (reuse of the spreadsheet tool's sanitizer - one rule, one
    place), must exist, and must be a real file.
    """
    from .spreadsheet import sanitize_filename

    # Strict for a human-facing endpoint: unlike the LLM tool (which may
    # sanely strip traversal from its own output), an open/reveal request
    # must name a plain filename. Anything that NEEDS sanitizing is refused
    # so ../style surprises never silently resolve to a different file.
    name, err = sanitize_filename(body.name)
    if err or name != body.name.strip():
        raise HTTPException(422, err or "name must be a plain filename")
    p = lazypcuser.DOWNLOADS_DIR / name
    if not p.exists() or not p.is_file():
        raise HTTPException(404, f"no such file in Downloads: {name}")
    subprocess.Popen(["explorer", str(p)])
    events.publish("downloads_changed", action="opened", file=p.name)
    return {"ok": True, "file": p.name}


@app.post("/api/downloads/reveal")
async def api_downloads_reveal(body: FileNameBody):
    """Reveal one agent-written file in Explorer with it selected."""
    from .spreadsheet import sanitize_filename

    name, err = sanitize_filename(body.name)
    if err or name != body.name.strip():
        raise HTTPException(422, err or "name must be a plain filename")
    p = lazypcuser.DOWNLOADS_DIR / name
    if not p.exists() or not p.is_file():
        raise HTTPException(404, f"no such file in Downloads: {name}")
    # /select with a comma keeps names with spaces intact.
    subprocess.Popen(["explorer", "/select,", str(p)])
    events.publish("downloads_changed", action="revealed", file=p.name)
    return {"ok": True, "file": p.name}


# ----------------------------------------------------------------- queue API
@app.get("/api/queue")
async def api_queue():
    return {"items": queue.snapshot(), "paused": queue.paused}


@app.get("/api/gate_mode")
async def api_gate_mode_get():
    """The live approval-gate mode: supervised (every mutating action asks)
    or auto (MEDIUM-risk actions run free; the safety floor still asks)."""
    return {"gate_mode": get_settings().gate_mode}


class GateModeBody(BaseModel):
    mode: str


@app.post("/api/gate_mode")
async def api_gate_mode_set(body: GateModeBody):
    """Toggle the gate mode at runtime.

    Written through to .env (with the usual backup) so the choice survives a
    restart, invalidated so every gate decision reads the new value, and
    broadcast so all open tabs flip their pill immediately."""
    mode = (body.mode or "").strip().lower()
    if mode not in ("supervised", "auto"):
        raise HTTPException(status_code=422,
                            detail="mode must be 'supervised' or 'auto'")
    try:
        from . import envfile
        envfile.update_env({"GATE_MODE": mode})
    except Exception as exc:
        raise HTTPException(status_code=500,
                            detail=f"could not persist GATE_MODE: {exc}") from exc
    # Live-apply: invalidate_settings() re-reads os.environ, so the new value
    # must land there too (same pattern as _set_vision_env) - writing the file
    # alone would leave the running process on the old mode.
    os.environ["GATE_MODE"] = mode
    invalidate_settings()
    events.publish("gate_changed", gate_mode=mode)
    return {"gate_mode": mode}


# ----------------------------------------------------------- quick settings
def _quick_settings_payload(s) -> dict:
    return {
        "result_validation": bool(s.result_validation),
        "use_vision": bool(s.use_vision),
        "desktop_control": bool(s.desktop_control),
        "max_steps": int(s.max_steps),
    }


@app.get("/api/quick_settings")
async def api_quick_settings_get():
    """The one-click settings (header Quick settings popover)."""
    return _quick_settings_payload(get_settings())


class QuickSettingsBody(BaseModel):
    """All fields optional; omitted ones are left untouched."""
    result_validation: bool | None = None
    use_vision: bool | None = None
    desktop_control: bool | None = None
    max_steps: int | None = None


@app.post("/api/quick_settings")
async def api_quick_settings_set(body: QuickSettingsBody):
    """Change the common settings without editing .env or restarting.

    Same mechanics as the gate-mode pill: persisted to .env (backup first) so
    the choice survives restarts, mirrored into os.environ + settings cache
    invalidated so the running process sees the new values, then broadcast as
    config_changed so every open tab re-renders. RESULT_VALIDATION is read
    live per done; USE_VISION / DESKTOP_CONTROL / MAX_STEPS are read at task
    start, so a running task finishes with the values it started with."""
    from . import envfile, events as _events
    s = get_settings()
    updates: dict[str, str] = {}
    if body.result_validation is not None and body.result_validation != bool(s.result_validation):
        updates["RESULT_VALIDATION"] = "true" if body.result_validation else "false"
    if body.desktop_control is not None and body.desktop_control != bool(s.desktop_control):
        updates["DESKTOP_CONTROL"] = "true" if body.desktop_control else "false"
    if body.use_vision is not None and body.use_vision != bool(s.use_vision):
        if body.use_vision:
            # Same guard rail as the model manager: never send page
            # screenshots to a model that cannot read them.
            try:
                async with httpx.AsyncClient(timeout=3) as client:
                    resp = await client.get(f"{_ollama_root()}/api/tags")
                models = [m.get("name", "") for m in resp.json().get("models", [])]
            except Exception:
                raise HTTPException(503,
                                    f"LLM backend not reachable at {_ollama_root()}")
            if s.model not in models:
                raise HTTPException(409,
                                    f"active model {s.model!r} is not pulled in Ollama")
            if not _is_vision_model(s.model):
                raise HTTPException(409,
                                    f"active model {s.model!r} does not look "
                                    "vision-capable - pick a vision model in Models first")
        updates["USE_VISION"] = "true" if body.use_vision else "false"
    if body.max_steps is not None and body.max_steps != int(s.max_steps):
        if not (1 <= body.max_steps <= 500):
            raise HTTPException(422, "MAX_STEPS must be between 1 and 500")
        updates["MAX_STEPS"] = str(body.max_steps)
    if not updates:
        return {"ok": True, "changed": [], **_quick_settings_payload(s)}
    try:
        result = envfile.update_env(updates)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    os.environ.update(updates)
    invalidate_settings()
    _events.publish("config_changed", changed=sorted(updates),
                    backup=result.get("backup"), restart_required=False)
    return {"ok": True, "changed": sorted(updates),
            "backup": result.get("backup"),
            **_quick_settings_payload(get_settings())}


@app.post("/api/queue")
async def api_queue_add(body: StartBody):
    await _require_ollama()
    item = queue.add(body.task.strip())
    return item.as_dict()


@app.post("/api/queue/{item_id}/update")
async def api_queue_update(item_id: str, body: QueueUpdateBody):
    """Edit a queued item's task text (inline editing). Only not-yet-started
    items can change - a running item's text is what the agent is executing."""
    try:
        item = queue.update_task(item_id, body.task.strip())
    except KeyError:
        raise HTTPException(404, "No queue item with that id.")
    except ValueError as exc:
        raise HTTPException(409, str(exc))
    return item.as_dict()


@app.delete("/api/queue/{item_id}")
async def api_queue_remove(item_id: str):
    if not queue.remove(item_id):
        raise HTTPException(409, "Only queued (not yet started) items can be removed.")
    return {"ok": True}


@app.post("/api/queue/clear")
async def api_queue_clear():
    return {"removed": queue.clear()}


# ------------------------------------------------- scheduled tasks (Cowork)
@app.get("/api/schedules")
async def api_schedules_list():
    """All schedules, sorted: enabled first, soonest next_run first."""
    return {"schedules": scheduler_mod.store.list()}


class ScheduleBody(BaseModel):
    task: str
    cadence: str
    time: str = ""
    weekday: str = ""
    enabled: bool = True


@app.post("/api/schedules")
async def api_schedules_create(body: ScheduleBody):
    """Create a schedule. The task text runs through the normal queue
    pipeline at fire time (gate, approvals, watchdog - nothing bypassed)."""
    try:
        sched = scheduler_mod.store.create(body.task, body.cadence,
                                       time_str=body.time,
                                       weekday=body.weekday,
                                       enabled=body.enabled)
    except ValueError as e:
        raise HTTPException(422, str(e))
    return sched


class ScheduleEnabledBody(BaseModel):
    enabled: bool


@app.post("/api/schedules/{sid}/enabled")
async def api_schedules_enabled(sid: str, body: ScheduleEnabledBody):
    sched = scheduler_mod.store.set_enabled(sid, body.enabled)
    if sched is None:
        raise HTTPException(404, "No such schedule")
    return sched


@app.post("/api/schedules/{sid}/run-now")
async def api_schedules_run_now(sid: str):
    """Fire a schedule immediately without touching its cadence."""
    try:
        out = scheduler_mod.store.run_now(sid, queue.add)
    except Exception as e:
        raise HTTPException(503, f"Could not enqueue: {e}")
    if out is None:
        raise HTTPException(404, "No such schedule")
    return out


@app.delete("/api/schedules/{sid}")
async def api_schedules_delete(sid: str):
    if not scheduler_mod.store.delete(sid):
        raise HTTPException(404, "No such schedule")
    return {"ok": True}


# ---------------------------------------------- standing instructions (Cowork)
# The store lives in instructions.py (runner imports it; main can't be
# imported from runner without a cycle). The endpoints stay here.


@app.get("/api/instructions")
async def api_instructions_get():
    return {"text": instructions.read()}


class InstructionsBody(BaseModel):
    text: str


@app.put("/api/instructions")
async def api_instructions_put(body: InstructionsBody):
    if len(body.text) > 8000:
        raise HTTPException(422, "Instructions are capped at 8000 characters")
    instructions.write(body.text)
    return {"ok": True}



class ClearFinishedBody(BaseModel):
    keep: int | None = None


@app.post("/api/queue/clear-finished")
async def api_queue_clear_finished(body: ClearFinishedBody | None = None):
    """One-click prune: drop every finished (done/failed/cancelled) item,
    keeping the few most recent for reference. Running and queued items are
    never touched; History keeps the durable record. Send {"keep": 0} to
    remove all finished items."""
    return queue.clear_finished(keep=body.keep if body else None)


@app.post("/api/queue/batch")
async def api_queue_batch(body: BatchBody):
    """Batch paste: queue one task per line in a single call."""
    tasks = [t.strip() for t in body.tasks if t and t.strip()]
    if not tasks:
        raise HTTPException(422, "No non-empty tasks to queue.")
    items = queue.add_many(tasks)
    return {"added": len(items), "items": [i.as_dict() for i in items]}


@app.post("/api/queue/pause")
async def api_queue_pause(body: PauseBody):
    """Pause/resume the queue worker: paused, no NEW items start; running
    ones run to their natural end. The flag persists across restarts."""
    queue.set_paused(body.paused)
    return {"paused": queue.paused}


@app.post("/api/queue/reorder")
async def api_queue_reorder(body: ReorderBody):
    """Reorder queued items (drag & drop): `order` lists item ids in the
    desired sequence; unlisted queued items keep their relative order after
    the listed ones."""
    moved = queue.reorder(body.order)
    return {"reordered": moved, "items": queue.snapshot()}


@app.post("/api/queue/retry")
async def api_queue_retry(body: RetryBody):
    """Re-queue failed items (all, or one via item_id). They run through the
    normal start path - same gates, same provenance."""
    retried = queue.retry_failed(body.item_id)
    if body.item_id and not retried:
        raise HTTPException(409, "No failed item with that id.")
    return {"retried": len(retried), "items": queue.snapshot()}


# ----------------------------------------------------------------- chips API
# User-saved example-task chips, persisted to logs/custom_chips.json.
_CHIPS_FILE = lazypcuser.DATA_DIR / "custom_chips.json"
_MAX_CUSTOM_CHIPS = 24


def _read_chips() -> list[dict]:
    try:
        data = json.loads(_CHIPS_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def _write_chips(chips: list[dict]) -> None:
    lazypcuser.DATA_DIR.mkdir(parents=True, exist_ok=True)
    _CHIPS_FILE.write_text(json.dumps(chips, indent=2), encoding="utf-8")


@app.get("/api/chips")
async def api_chips_list():
    return {"chips": _read_chips()}


@app.post("/api/chips")
async def api_chips_add(body: ChipBody):
    chips = _read_chips()
    if len(chips) >= _MAX_CUSTOM_CHIPS:
        raise HTTPException(409, f"Chip limit reached ({_MAX_CUSTOM_CHIPS}). Delete one first.")
    label = body.label.strip() or (body.text.strip()[:24] + ("…" if len(body.text.strip()) > 24 else ""))
    chip = {"id": uuid.uuid4().hex[:12], "label": label, "text": body.text.strip()}
    chips.append(chip)
    _write_chips(chips)
    return chip


@app.delete("/api/chips/{chip_id}")
async def api_chips_delete(chip_id: str):
    chips = _read_chips()
    remaining = [c for c in chips if c.get("id") != chip_id]
    if len(remaining) == len(chips):
        raise HTTPException(404, "No such chip.")
    _write_chips(remaining)
    return {"ok": True}


# -------------------------------------------------------------- sessions API
@app.get("/api/sessions")
async def api_sessions(history_limit: int = 0):
    """Active sessions plus the history index.

    history_limit trims the (growing) history index for callers that only
    need recent rows - the UI asks for the newest few hundred. 0 = full list
    (unchanged shape for existing callers)."""
    history = lazypcuser.read_history()
    if history_limit and history_limit > 0:
        history = history[:history_limit]
    return {
        "active": [s.summary() for s in _ACTIVE.values()],
        "history": history,
    }


# Collection-level session routes MUST be registered before the dynamic
# /api/sessions/{session_id} route below (Starlette matches in order).
@app.get("/api/sessions/browse")
async def api_sessions_browse(status: str = "", q: str = "", site: str = "",
                              since: float = 0, until: float = 0,
                              limit: int = 50, offset: int = 0):
    """History index with search + filters + a page window.

    The unfiltered /api/sessions keeps its original shape for existing
    callers; the History view uses this: search q matches task, result text
    and visited domains; status is a comma list; site matches domains the
    run actually visited (from its run log). offset/limit page newest-first.
    """
    from . import historyapi
    history = historyapi.filter_history(
        lazypcuser.read_history(), status=status, q=q, site=site,
        since=since or None, until=until or None)
    # Running/waiting sessions aren't in the history index yet (it upserts at
    # archive time), so the view merges them in: same filters, newest first.
    active = [s.summary() for s in _ACTIVE.values()]
    active = historyapi.filter_history(active, status=status, q=q, site=site)
    active.sort(key=lambda s: s.get("created") or 0, reverse=True)
    total = len(history)
    limit = max(1, min(limit, 500))
    page = history[max(0, offset):max(0, offset) + limit]
    return {"active": active, "history": page, "total": total + len(active),
            "offset": max(0, offset), "limit": limit,
            "has_more": max(0, offset) + len(page) < total}


@app.get("/api/sessions/export")
async def api_sessions_export(format: str = "csv", status: str = "", q: str = "",
                              site: str = "", since: float = 0, until: float = 0):
    """Export the (optionally filtered) history as CSV or JSON."""
    from . import historyapi
    history = historyapi.filter_history(
        lazypcuser.read_history(), status=status, q=q, site=site,
        since=since or None, until=until or None)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    if format == "json":
        return PlainTextResponse(
            json.dumps(history, ensure_ascii=False, indent=1),
            media_type="application/json",
            headers={"Content-Disposition":
                     f'attachment; filename="lazypcuser-history-{stamp}.json"'})
    return PlainTextResponse(
        historyapi.export_csv(history), media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition":
                 f'attachment; filename="lazypcuser-history-{stamp}.csv"'})


@app.get("/api/stats")
async def api_stats(window_days: int = 30, top: int = 12):
    """Success-rate aggregates over finished runs: per-site x per-status.

    The instrumentation endpoint from the capability review - tells you
    WHERE the agent actually struggles (e.g. ebay 3/7 done) instead of a
    single overall number. Derived from history + run logs; no new state.
    """
    from . import historyapi
    return historyapi.build_stats(
        lazypcuser.read_history(),
        window_days=max(1, min(window_days, 365)),
        top=max(1, min(top, 50)))


@app.get("/api/sessions/{session_id}")
async def api_session(session_id: str, limit: int = 0, before: int = 0):
    """Session snapshot. limit/before slice the event log so opening a
    thousands-of-steps session doesn't ship the whole thing:
      limit=N, before=0  -> the LAST N events (has_more: are older ones hidden?)
      limit=N, before=M  -> events with seq < M, last N of them (older pages)
    """
    snap = _get_session(session_id).snapshot()
    evs = snap.pop("events")
    if before and before > 0:
        evs = [e for e in evs if e["seq"] < before]
    if limit and limit > 0 and len(evs) > limit:
        evs = evs[-limit:]
    first_seq = evs[0]["seq"] if evs else 0
    snap["events"] = evs
    snap["has_more"] = bool(first_seq > 0)
    snap["first_seq"] = first_seq
    return snap


# ------------------------------------------------------------ history / audit
@app.get("/api/sessions/{session_id}/replay")
async def api_session_replay(session_id: str, cap: int = 400):
    """Condensed timeline for a finished session: one entry per meaningful
    step, with gates folded to a single entry (request + decision together)."""
    from . import historyapi
    try:
        return historyapi.read_replay(session_id, cap=max(50, min(cap, 2000)))
    except FileNotFoundError:
        raise HTTPException(404, "No log file for that session.")


@app.get("/api/sessions/{session_id}/export")
async def api_session_export(session_id: str, format: str = "jsonl"):
    """Raw run log as JSONL (default) or a CSV of the gate decisions."""
    from . import historyapi
    if format == "csv":
        try:
            replay = historyapi.read_replay(session_id)
        except FileNotFoundError:
            raise HTTPException(404, "No log file for that session.")
        gates = [s for s in replay["steps"]
                 if s["kind"] in ("gate", "question", "denied")]
        cols = ["seq", "ts", "kind", "action", "decision", "risk", "url",
                "comment"]
        import csv as _csv
        import io as _io
        buf = _io.StringIO()
        w = _csv.writer(buf, lineterminator="\n")
        w.writerow(cols)
        for g in gates:
            w.writerow([g.get("seq", ""), g.get("ts", ""), g.get("kind", ""),
                        g.get("action", ""), g.get("decision", "") or "",
                        g.get("risk", ""), g.get("url", ""),
                        g.get("comment", "")])
        return PlainTextResponse(
            buf.getvalue(), media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition":
                     f'attachment; filename="{session_id}-gates.csv"'})
    rows = list(historyapi.export_jsonl_rows(session_id))
    if not rows:
        raise HTTPException(404, "No log file for that session.")
    return PlainTextResponse(
        "\n".join(rows) + "\n", media_type="application/jsonl",
        headers={"Content-Disposition":
                 f'attachment; filename="{session_id}.jsonl"'})


@app.get("/api/audit")
async def api_audit(kinds: str = "", q: str = "", limit: int = 50,
                    cursor: int = 0):
    """Approvals / denials / questions across all sessions (the audit trail).

    kinds is a comma list of approve|deny|cancel|reply|comment|pending; q
    searches task text, action names, urls, comments, questions, reasons."""
    from . import historyapi
    wanted = {k.strip() for k in kinds.split(",") if k.strip()} or None
    return historyapi.build_audit(kinds=wanted, q=q,
                                  limit=max(1, min(limit, 500)),
                                  cursor=max(0, cursor))


@app.get("/api/audit/export")
async def api_audit_export(kinds: str = "", q: str = ""):
    """The audit trail as CSV (all pages, same filters as /api/audit)."""
    from . import historyapi
    wanted = {k.strip() for k in kinds.split(",") if k.strip()} or None
    audit = historyapi.build_audit(kinds=wanted, q=q, limit=100000)
    cols = ["ts", "kind", "session_id", "task", "action", "risk", "url",
            "comment", "edited"]
    import csv as _csv
    import io as _io
    buf = _io.StringIO()
    w = _csv.writer(buf, lineterminator="\n")
    w.writerow(cols)
    for r in audit["entries"]:
        w.writerow([r.get("ts", ""), r.get("kind", ""), r.get("session_id", ""),
                    r.get("task", ""), r.get("action", ""), r.get("risk", ""),
                    r.get("url", ""), r.get("comment", ""),
                    "yes" if r.get("edited") else "no"])
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    return PlainTextResponse(
        buf.getvalue(), media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition":
                 f'attachment; filename="lazypcuser-audit-{stamp}.csv"'})


@app.get("/api/pool/events")
async def api_pool_events(limit: int = 100):
    """Recent pool lifecycle events (newest first): window opened/relaunched,
    launch retries, session discards, per-task claim/release/incidents."""
    from .browserpool import recent_pool_events
    return {"events": recent_pool_events(limit)}


@app.get("/api/pool/health")
async def api_pool_health():
    """One-glance pool health for the header strip: window up/down, active
    slots vs max, and how long since the last recovery event."""
    from .browserpool import pool
    return pool.health_snapshot()


@app.get("/api/sessions/{session_id}/log")
async def api_session_log(session_id: str, seq: int = -1, context: int = 0):
    path = lazypcuser.LOG_DIR / f"{session_id}.jsonl"
    if not path.exists():
        raise HTTPException(404, "No log file for that session.")
    if not path.resolve().parent.samefile(lazypcuser.LOG_DIR):
        raise HTTPException(404, "No log file for that session.")
    # Replay-scrubber mode: return the raw events around one step's seq as a
    # small JSON payload (bounded window - default multi-MB streaming is
    # untouched when no seq is given).
    if seq >= 0:
        context = max(0, min(context, 50))
        wanted = set(range(seq - context, seq + context + 1))
        out: list[dict] = []
        with path.open("r", encoding="utf-8") as fh:
            for line in fh:
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if ev.get("seq") in wanted:
                    out.append(ev)
        return {"session_id": session_id, "seq": seq, "events": out}
    # Streamed straight from disk (FileResponse): a multi-megabyte run log is
    # no longer read fully into memory on every request.
    return FileResponse(path, media_type="application/jsonl")


# ------------------------------------------------------------ global stream
@app.get("/api/events")
async def api_events_global(since_seq: int = 0, limit: int = 200):
    """One SSE stream for the whole page.

    Lifecycle facts from every panel: session_created/session_status/
    session_event, queue_changed, pool_changed, history_changed. Reconnecting
    clients pass ?since_seq=<last seen> and replay exactly what they missed
    from the bounded bus history - no polling, no missed events.

    ?limit= caps the INITIAL replay (default 200, clamped 1..1000) so a
    first connect or a very stale since_seq cannot flood the client; the
    replay ends with a `has_more` SSE comment when older events were cut.
    """

    async def stream():
        global _UI_DISCONNECTED_AT
        q = events.register_sub()
        # A live global stream = an open UI tab (EventSource keeps it open;
        # page close kills the TCP connection and the generator unwinds).
        _UI_DISCONNECTED_AT = None
        try:
            yield "retry: 3000\n\n"
            last = max(0, since_seq)
            cap = max(1, min(int(limit), 1000))
            replay = list(events.snapshot(last))
            has_more = len(replay) > cap
            for event in replay[-cap:] if has_more else replay:
                last = max(last, event["seq"])
                yield f"data: {json.dumps(event, ensure_ascii=False, default=repr)}\n\n"
            if has_more:
                yield f": has_more older={len(replay) - cap}\n\n"
            while True:
                try:
                    event = await asyncio.wait_for(q.get(), timeout=15)
                except asyncio.TimeoutError:
                    yield ": ping\n\n"
                    continue
                if event.get("seq", 0) <= last:
                    continue  # already replayed from the snapshot
                last = event["seq"]
                yield f"data: {json.dumps(event, ensure_ascii=False, default=repr)}\n\n"
        finally:
            events.drop_sub(q)
            # Last tab gone: start (or restart) the grace window. When another
            # tab/stream is still live it already cleared the timestamp.
            if events.subscriber_count() == 0:
                _UI_DISCONNECTED_AT = time.monotonic()

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache",
                                      "X-Accel-Buffering": "no"})


@app.get("/api/health")
async def api_health():
    """Everything the UI needs for a cheap first paint, in one payload."""
    from .browserpool import pool
    try:
        pool_health = pool.health_snapshot()
    except Exception as exc:
        pool_health = {"health": "unknown", "window_state": "unknown",
                       "error": f"{type(exc).__name__}: {exc}"}
    ollama: dict[str, Any] = {"ok": False, "root": _ollama_root()}
    try:
        async with httpx.AsyncClient(timeout=3) as client:
            resp = await client.get(f"{_ollama_root()}/api/tags")
        resp.raise_for_status()
        ollama = {"ok": True,
                  "models": [m.get("name", "?") for m in resp.json().get("models", [])]}
    except Exception as exc:
        ollama["error"] = f"{type(exc).__name__}: {exc}"
    items = queue.snapshot()
    return {
        "version": lazypcuser.__version__,
        "pool": pool_health,
        "queue": {"total": len(items),
                  "queued": sum(1 for i in items if i.get("status") == "queued"),
                  "running": sum(1 for i in items if i.get("status") == "running")},
        "ollama": ollama,
        "active_sessions": len(_ACTIVE),
        "gate_mode": get_settings().gate_mode,
        "events_seq": events.current_seq(),
    }


@app.delete("/api/sessions/{session_id}")
async def api_session_delete(session_id: str):
    session = _get_session(session_id)
    if session.status not in _FINAL_STATUSES:
        raise HTTPException(409, "Stop the session before removing it.")
    _ACTIVE.pop(session_id, None)
    return {"ok": True}


@app.post("/api/sessions/{session_id}/stop")
async def api_session_stop(session_id: str):
    session = _get_session(session_id)
    if session.status in _FINAL_STATUSES:
        return session.snapshot()
    session.stop_requested = True
    req = session.approval
    if req is not None:
        # The agent is paused at the gate: resolving the card with cancel lets
        # request_approval() return, the runner raises, and the cancelled card
        # is cleared by the finally clause. Without this the card would stay.
        session.resolve_approval(req.id, {"action": "cancel", "comment": "Stopped by user"})
    task = getattr(session, "task_ref", None)
    if task is not None and not task.done():
        # Belt and braces: even when nothing is waiting at the gate (mid-LLM
        # call, mid-navigation), cancelling the task ends the run right now.
        # The gate check is what makes the run finish CLEANLY; the cancel is
        # what makes it finish at all.
        task.cancel()
    await session.emit("status", status="stopping")
    events.publish("session_status", session_id=session_id, status="stopping")
    return session.snapshot()


@app.post("/api/sessions/{session_id}/approval")
async def api_approval(session_id: str, body: ApprovalBody):
    session = _get_session(session_id)
    req = session.approval
    if req is None:
        raise HTTPException(409, "Nothing is waiting for approval right now.")
    if req.id != body.approval_id:
        raise HTTPException(409, "That approval request is stale - refresh the page.")

    choice = body.action
    if req.kind == "question":
        # The natural verbs map sensibly: "approve" means "go ahead" (reply)
        # and "deny" means "stop" (cancel), so raw API clients cannot
        # accidentally cancel by using the wrong word.
        if choice == "approve":
            choice = "reply"
        elif choice == "deny":
            choice = "cancel"
        elif choice not in {"reply", "cancel"}:
            choice = "reply" if body.reply else "cancel"
        verdict = {"action": choice, "reply": body.reply or body.comment or ""}
    else:
        if choice not in {"approve", "deny", "cancel"}:
            raise HTTPException(422, "action must be approve, deny, or cancel")
        verdict = {"action": choice, "params": body.params, "comment": body.comment or ""}
    if not session.resolve_approval(body.approval_id, verdict):
        raise HTTPException(409, "That approval request was already resolved.")
    events.publish("approval_resolved", session_id=session_id,
                   decision=verdict.get("action", "cancel"))
    return {"ok": True}


@app.get("/api/sessions/{session_id}/events")
async def api_events(session_id: str, after: int = 0):
    session = _get_session(session_id)

    async def stream():
        cursor = max(0, after)
        yield f"retry: 3000\n\n"
        while True:
            n = len(session.events)
            if n > cursor:
                for event in session.events[cursor:n]:
                    yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
                cursor = n
            elif session.status in _FINAL_STATUSES:
                yield f"event: end\ndata: {{\"status\": \"{session.status}\"}}\n\n"
                return
            else:
                yield ": ping\n\n"
            await session.wait_for_events(cursor)

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache",
                                      "X-Accel-Buffering": "no"})


# ------------------------------------------------------------------- static
# NOTE: the /static/app.js route MUST be declared BEFORE the StaticFiles
# mount - FastAPI matches in registration order, and the mount would swallow
# the path (then 404, since there is no real app.js file on disk anymore).


@app.get("/static/app.js")
async def app_js(request: Request):
    """Serve the frontend JS as a concatenation of static/js/*.js (sorted).

    The source lives in small, ordered section files (one scope - every file
    can see every other's top-level consts, same as the old single app.js);
    concatenation preserves that contract with no build step and no modules.
    File order = section order (00-header, 00-theme ... 25-stats); boot comes
    late by design, DOMContentLoaded fires after all files are evaluated.

    Served with an ETag + If-None-Match revalidation: an unchanged bundle
    answers 304 (empty body) so repeat page loads skip the transfer, while a
    source edit immediately changes the hash - no stale-cache window.
    """
    import hashlib

    jsdir = lazypcuser.STATIC_DIR / "js"
    parts: list[str] = []
    for path in sorted(jsdir.glob("*.js")):
        parts.append(path.read_text(encoding="utf-8"))
    body = "\n".join(parts)
    etag = '"' + hashlib.sha1(body.encode("utf-8")).hexdigest()[:20] + '"'
    headers = {"ETag": etag, "Cache-Control": "no-cache"}
    if request.headers.get("if-none-match") == etag:
        from fastapi.responses import Response
        return Response(status_code=304, headers=headers)
    from fastapi.responses import Response
    return Response(body, media_type="application/javascript", headers=headers)


app.mount("/static", StaticFiles(directory=lazypcuser.STATIC_DIR), name="static")


@app.get("/")
async def index():
    return FileResponse(lazypcuser.STATIC_DIR / "index.html")
