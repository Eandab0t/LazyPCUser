"""Safe .env editing for the Settings page.

The server never edits its own runtime behavior mid-run; the Settings page
edits the *file* and shows a "restart required" banner. Safety rules here:

- the file is parsed into its exact lines (comments, blanks, inline comments
  and key order are preserved) and rewritten with ONLY the requested keys
  changed,
- a timestamped backup (.env.bak.<stamp>) is written before every save,
- unknown keys are rejected (no silent junk accumulating in .env),
- values are validated against per-key rules before anything touches disk,
- the rewrite is atomic: write temp file, then os.replace.

Dependency-free on purpose (no python-dotenv needed): the format supported is
the one .env / .env.example actually use - KEY=VALUE lines, '#' comments,
optional quotes stripped on read, 'export ' prefix tolerated.
"""
from __future__ import annotations

import os
import re
import shutil
from datetime import datetime
from pathlib import Path

from .config import Settings  # noqa: F401  (re-exported for tests / docs)


def env_path() -> Path:
    """The project's .env (package root is one level below the project)."""
    return Path(__file__).resolve().parent.parent / ".env"


# ----------------------------------------------------------------- registry
# Every key the Settings page may edit, grouped for the UI, with the metadata
# needed to validate and describe it. Field names mirror config.Settings.
_GROUPS: list[dict] = [
    {
        "id": "model",
        "label": "Model (Ollama)",
        "keys": [
            {"key": "OLLAMA_BASE_URL", "kind": "url", "default": "http://localhost:11434/v1",
             "help": "OpenAI-compatible endpoint of your local Ollama."},
            {"key": "OLLAMA_MODEL", "kind": "text", "default": "qwen2.5:14b",
             "help": "Model tag to drive the agent (must be pulled in Ollama)."},
            {"key": "OLLAMA_API_KEY", "kind": "secret", "default": "ollama",
             "help": "Local Ollama ignores this; kept for compatible endpoints."},
        ],
    },
    {
        "id": "server",
        "label": "Server",
        "keys": [
            {"key": "HOST", "kind": "text", "default": "127.0.0.1",
             "help": "Interface the web UI binds to. Keep 127.0.0.1 unless you understand the risk."},
            {"key": "PORT", "kind": "int", "min": 1, "max": 65535, "default": 8765,
             "help": "Web UI port (default 8765)."},
            {"key": "SHUTDOWN_WHEN_UI_CLOSES", "kind": "bool", "default": False,
             "help": "Shut the server down when the last open UI tab closes (10s reconnect grace). Never fires while a run is unfinished or the queue worker is active."},
            {"key": "UI_IDLE_SHUTDOWN_SECONDS", "kind": "int", "min": 3, "max": 600, "default": 10,
             "help": "Reconnect grace in seconds before close-on-last-tab shuts down."},
        ],
    },
    {
        "id": "agent",
        "label": "Agent behavior",
        "keys": [
            {"key": "MAX_STEPS", "kind": "int", "min": 1, "max": 500, "default": 40,
             "help": "Hard cap on agent steps per task."},
            {"key": "STEP_TIMEOUT", "kind": "int", "min": 0, "max": 3600, "default": 0,
             "help": "Per-step timeout in seconds; 0 disables. Leave 0 - the approval gate waits inside a step."},            {"key": "GATE_MODE", "kind": "enum", "choices": ["supervised", "auto"], "default": "supervised",
             "help": "supervised: every mutating action asks. auto: routine actions run free - HIGH risk, passwords/cards, desktop, done, and untrusted sites still always ask."},
            {"key": "RESULT_VALIDATION", "kind": "bool", "default": True,
             "help": "After the agent claims done, a second LLM call grades the claim against the task before the card reaches you."},
            {"key": "USE_VISION", "kind": "bool", "default": False,
             "help": "Send page screenshots to the model (needs a vision-capable model)."},
            {"key": "DONT_FORCE_STRUCTURED_OUTPUT", "kind": "bool", "default": False,
             "help": "Set true only if your endpoint rejects json-schema response_format."},
        ],
    },
    {
        "id": "browser",
        "label": "Browser",
        "keys": [
            {"key": "HEADLESS", "kind": "bool", "default": False,
             "help": "Hide the browser window. Leave false: watching is part of the safety model."},
            {"key": "BROWSER_EXECUTABLE", "kind": "path", "default": "",
             "help": "Optional explicit Chrome/Edge/Chromium path. Empty = auto-detect."},
            {"key": "BROWSER_PROFILE_DIR", "kind": "path", "default": "", "risky": True,
             "help": "Persistent profile: logins/cookies survive restarts. Read the README security note first."},
            {"key": "PARALLEL_TABS", "kind": "int", "min": 1, "max": 3, "default": 1, "risky": True,
             "help": "Run 2-3 queued tasks at once in separate tabs. Forced to 1 when a profile dir is set."},
        ],
    },
    {
        "id": "desktop",
        "label": "Desktop control",
        "keys": [
            {"key": "DESKTOP_CONTROL", "kind": "bool", "default": False, "risky": True,
             "help": "Let the agent drive your real mouse/keyboard/windows. Every action still gates."},
            {"key": "DESKTOP_VISION_MODEL", "kind": "text", "default": "",
             "help": "Optional Ollama vision model (e.g. moondream) that describes screenshots."},
        ],
    },
    {
        "id": "safety",
        "label": "Safety",
        "keys": [
            {"key": "TRUSTED_DOMAINS", "kind": "domains", "default": "",
             "help": "Comma-separated domains where actions skip per-action approval (localhost is always trusted)."},
        ],
    },
]

_GROUPS_BY_KEY: dict[str, dict] = {
    k["key"]: {**k, "group": g["id"]} for g in _GROUPS for k in g["keys"]
}

_BOOL_TRUE = {"1", "true", "yes", "on"}
_URL_RE = re.compile(r"^https?://[^\s/:]+(:\d+)?(/[^\s]*)?$")


def groups() -> list[dict]:
    """Key registry (metadata only, no values) for the UI and tests."""
    return _GROUPS


def known_keys() -> set[str]:
    return set(_GROUPS_BY_KEY)


# ------------------------------------------------------------------- parse
def parse(text: str) -> tuple[dict[str, str], list[str]]:
    """Parse .env text -> ({key: raw_value}, ordered key list).

    Comments/quotes follow dotenv conventions loosely: 'export ' prefix is
    ignored, surrounding quotes are stripped, inline ' # comment' is cut.
    Duplicate keys keep the FIRST occurrence (python-dotenv's behavior).
    """
    values: dict[str, str] = {}
    order: list[str] = []
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("export "):
            s = s[7:].lstrip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        key, _, raw = s.partition("=")
        key = key.strip()
        raw = raw.strip()
        if raw[:1] in ("'", '"'):
            # Quoted value: take verbatim between the quotes; anything after
            # the closing quote (e.g. " # note") is ignored.
            close = raw.find(raw[0], 1)
            raw = raw[1:close] if close != -1 else raw[1:]
        else:
            hash_pos = raw.find(" #")
            if hash_pos != -1:
                raw = raw[:hash_pos].rstrip()  # unquoted: cut inline comment
        if key and key not in values:
            values[key] = raw
            order.append(key)
    return values, order


def _validate(key: str, value: str) -> str | None:
    """Return an error message for an invalid value, or None if valid."""
    meta = _GROUPS_BY_KEY.get(key)
    if meta is None:
        return f"unknown key: {key}"
    kind = meta["kind"]
    v = value.strip()
    if kind == "bool":
        if v.lower() not in _BOOL_TRUE | {"0", "false", "no", "off", ""}:
            return f"{key}: use true/false (got {v!r})"
    elif kind == "int":
        try:
            n = int(v)
        except ValueError:
            return f"{key}: must be a whole number (got {v!r})"
        lo, hi = meta.get("min"), meta.get("max")
        if (lo is not None and n < lo) or (hi is not None and n > hi):
            return f"{key}: must be between {lo} and {hi}"
    elif kind == "float":
        try:
            float(v)
        except ValueError:
            return f"{key}: must be a number (got {v!r})"
        lo, hi = meta.get("min"), meta.get("max")
        if lo is not None and float(v) < lo or hi is not None and float(v) > hi:
            return f"{key}: must be between {lo} and {hi}"
    elif kind == "enum":
        if v.lower() not in {c.lower() for c in meta.get("choices", [])}:
            return f"{key}: must be one of {', '.join(meta.get('choices', []))} (got {v!r})"
    elif kind == "url":
        if v and not _URL_RE.match(v):
            return f"{key}: must be an http(s) URL (got {v!r})"
    elif kind == "path":
        if v and ("\x00" in v or v.strip().startswith("-")):
            return f"{key}: not a plausible path (got {v!r})"
    elif kind == "domains":
        for d in [p.strip() for p in v.split(",") if p.strip()]:
            if not re.fullmatch(r"[a-z0-9.-]+\.[a-z]{2,}|localhost|127\.0\.0\.1", d.lower()):
                return f"{key}: {d!r} does not look like a domain name"
    return None


# -------------------------------------------------------------------- read
def read_env() -> dict:
    """Current .env content, structured for the Settings page.

    Returns {path, exists, groups, unknown_keys} where each group carries its
    keys with {value, in_file, default, kind, risky, help}. Missing keys show
    their default with in_file=False so the UI can render them honestly.
    """
    path = env_path()
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    values, _order = parse(text)
    out_groups = []
    unknown = [k for k in values if k not in _GROUPS_BY_KEY]
    for g in _GROUPS:
        keys_out = []
        for k in g["keys"]:
            in_file = k["key"] in values
            keys_out.append({
                "key": k["key"],
                "value": values.get(k["key"], k["default"]),
                "in_file": in_file,
                "default": k["default"],
                "kind": k["kind"],
                "min": k.get("min"),
                "max": k.get("max"),
                "risky": bool(k.get("risky")),
                "help": k["help"],
            })
        out_groups.append({"id": g["id"], "label": g["label"], "keys": keys_out})
    return {"path": str(path), "exists": path.exists(),
            "groups": out_groups, "unknown_keys": unknown}


# ------------------------------------------------------------------- write
def backup_env() -> Path | None:
    """Copy .env to .env.bak.<timestamp>; returns the backup path (or None
    if there is nothing to back up)."""
    path = env_path()
    if not path.exists():
        return None
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    dest = path.with_name(f".env.bak.{stamp}")
    shutil.copy2(path, dest)
    return dest


def update_env(updates: dict[str, str], *, backup: bool = True) -> dict:
    """Apply {key: value} changes to .env, preserving everything else.

    Validates FIRST (all-or-nothing: one bad value means nothing is written),
    backs the file up, then rewrites atomically. Returns
    {changed: [...], backup: path|None} or raises ValueError with the first
    validation problem.
    """
    if not updates:
        return {"changed": [], "backup": None}
    unknown = [k for k in updates if k not in _GROUPS_BY_KEY]
    if unknown:
        raise ValueError(f"unknown key(s): {', '.join(sorted(unknown))}")
    for key, val in updates.items():
        err = _validate(key, str(val))
        if err:
            raise ValueError(err)

    path = env_path()
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    lines = text.splitlines()
    pending = {k: str(v) for k, v in updates.items()}
    seen: set[str] = set()

    # Pass 1: replace values of keys already present (first occurrence wins;
    # later duplicates of the same key get commented out so the file stays
    # unambiguous).
    for i, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("export "):
            # parse() tolerates an 'export ' prefix; the write pass must too,
            # or the key looks new and the appended copy is ignored on read.
            stripped = stripped[7:].lstrip()
        if stripped.startswith("#") or "=" not in stripped:
            continue
        key = stripped.partition("=")[0].strip()
        if key in pending and key not in seen:
            lines[i] = f"{key}={pending[key]}"
            seen.add(key)
        elif key in seen and key in pending:
            lines[i] = f"# duplicate removed by Settings page: {line.strip()}"

    # Pass 2: keys not in the file yet are appended under a dated marker, so a
    # hand-edited file keeps its shape and diffs stay readable.
    missing = [k for k in pending if k not in seen]
    if missing:
        if lines and lines[-1].strip():
            lines.append("")
        lines.append("# added via Settings page")
        for k in missing:
            lines.append(f"{k}={pending[k]}")

    bak = backup_env() if backup else None
    tmp = path.with_name(".env.tmp-lpu")
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return {"changed": sorted(pending), "backup": str(bak) if bak else None}


def describe_effective_vs_env() -> list[dict]:
    """Keys where the RUNNING process differs from what .env now says.

    The Settings page shows this as a plain "restart to apply" hint - no
    diffing JSON, just the facts."""
    from .config import get_settings

    s = get_settings()
    values, _ = parse(env_path().read_text(encoding="utf-8")
                      if env_path().exists() else "")
    live = {
        "OLLAMA_BASE_URL": s.base_url,
        "OLLAMA_MODEL": s.model,
        "HOST": s.host,
        "PORT": str(s.port),
        "MAX_STEPS": str(s.max_steps),
        "STEP_TIMEOUT": str(s.step_timeout),
        "GATE_MODE": s.gate_mode,
        "RESULT_VALIDATION": "true" if s.result_validation else "false",
        "USE_VISION": "true" if s.use_vision else "false",
        "HEADLESS": "true" if s.headless else "false",
        "BROWSER_PROFILE_DIR": s.browser_profile_dir,
        "PARALLEL_TABS": str(s.parallel_tabs),
        "DESKTOP_CONTROL": "true" if s.desktop_control else "false",
        "DESKTOP_VISION_MODEL": s.desktop_vision_model,
        "TRUSTED_DOMAINS": ",".join(sorted(s.extra_trusted_domains)),
        "SHUTDOWN_WHEN_UI_CLOSES": "true" if s.shutdown_when_ui_closes else "false",
        "UI_IDLE_SHUTDOWN_SECONDS": str(s.ui_idle_shutdown_seconds),
    }
    return [{"key": k, "running": live[k], "in_env": values.get(k, "")}
            for k in sorted(live)
            if values.get(k, "") != live[k]]
