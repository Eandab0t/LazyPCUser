"""Runtime configuration, read lazily from environment (.env supported).

get_settings() caches a process-wide singleton: the Settings dataclass touches
~20 env vars via default factories, and it used to be rebuilt on every call -
several times per request and per agent step. Tests and the future Settings
page call invalidate_settings() to force a re-read after changing the env."""
from __future__ import annotations

import os
from dataclasses import dataclass, field


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, default))
    except (TypeError, ValueError):
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass
class Settings:
    base_url: str = field(default_factory=lambda: os.getenv(
        "OLLAMA_BASE_URL", "http://localhost:11434/v1").rstrip("/"))
    model: str = field(default_factory=lambda: os.getenv("OLLAMA_MODEL", "qwen2.5:14b"))
    api_key: str = field(default_factory=lambda: os.getenv("OLLAMA_API_KEY", "ollama"))

    host: str = field(default_factory=lambda: os.getenv("HOST", "127.0.0.1"))
    port: int = field(default_factory=lambda: _env_int("PORT", 8765))

    max_steps: int = field(default_factory=lambda: _env_int("MAX_STEPS", 40))
    # Approval-gate mode. "supervised" (the default) gates every mutating
    # action as always. "auto" frees MEDIUM-risk mutating actions (clicks,
    # typing, form fills) to run without a card while keeping the floor:
    # HIGH risk, sensitive-data fields, desktop mutations, and done still
    # always ask. Toggle live via POST /api/gate_mode or the header pill.
    gate_mode: str = field(default_factory=lambda: (lambda v: v if v in ("supervised", "auto") else "supervised")(os.getenv("GATE_MODE", "supervised").strip().lower()))
    # Per-step cap in seconds; 0 disables it. Disabled by default because the
    # approval gate waits INSIDE a step - a timeout there kills runs that are
    # legitimately paused for the human.
    step_timeout: int = field(default_factory=lambda: _env_int("STEP_TIMEOUT", 0))
    use_vision: bool = field(default_factory=lambda: _env_bool("USE_VISION", False))
    # Independent pre-done check: after the agent reports completion, a second
    # LLM call grades the claim against the task before the done card reaches
    # the human. Pass -> normal done card. Fail -> the agent sees the objection
    # and keeps working; the human sees what the validator flagged.
    result_validation: bool = field(
        default_factory=lambda: _env_bool("RESULT_VALIDATION", True)
    )
    dont_force_structured_output: bool = field(
        default_factory=lambda: _env_bool("DONT_FORCE_STRUCTURED_OUTPUT", False)
    )  # set true if your endpoint rejects json-schema response_format
    headless: bool = field(default_factory=lambda: _env_bool("HEADLESS", False))
    browser_executable: str = field(
        default_factory=lambda: os.getenv("BROWSER_EXECUTABLE", "").strip()
    )  # optional explicit Chrome/Edge/Chromium path
    browser_profile_dir: str = field(
        default_factory=lambda: os.getenv("BROWSER_PROFILE_DIR", "").strip()
    )  # optional persistent profile: logins/cookies survive restarts (see README)
    parallel_tabs: int = field(default_factory=lambda: _env_int("PARALLEL_TABS", 1))
    # Opt-in: run up to N (2-3) queued tasks at once, each in its own tab of the
    # shared window. Clamped to 1-3 at use time; force-reset to 1 when
    # BROWSER_PROFILE_DIR is set (a persistent profile must stay exclusive so
    # parallel tasks can't clobber each other's cookies).
    desktop_control: bool = field(
        default_factory=lambda: _env_bool("DESKTOP_CONTROL", False)
    )  # opt-in: agent may drive keyboard/mouse/windows under the same gate
    desktop_vision_model: str = field(
        default_factory=lambda: os.getenv("DESKTOP_VISION_MODEL", "").strip()
    )  # optional Ollama vision model (e.g. moondream) that describes screenshots

    # Stuck-run watchdog (see runner._StuckWatch): when the agent repeats the
    # exact same (action, params), the ladder is auto-denial-with-diagnosis
    # at STUCK_REPEAT_LIMIT, a human question card two repeats later, and a
    # clean stop at STUCK_STOP_AFTER. 0 disables the watchdog entirely.
    stuck_repeat_limit: int = field(default_factory=lambda: _env_int("STUCK_REPEAT_LIMIT", 3))
    stuck_stop_after: int = field(default_factory=lambda: _env_int("STUCK_STOP_AFTER", 6))

    # Domains where actions run without per-action confirmation (in addition to
    # built-in rules like localhost). Comma-separated env var TRUSTED_DOMAINS.
    extra_trusted_domains: set[str] = field(default_factory=lambda: {
        d.strip().lower() for d in os.getenv("TRUSTED_DOMAINS", "").split(",") if d.strip()
    })

    # Close-on-last-tab: when the last open UI tab disconnects its global SSE
    # stream, the server winds down and the process exits (tray icon included).
    # A reconnecting tab inside the grace window cancels the shutdown. Safe
    # with active work: any unfinished run or a resumed queue worker keeps the
    # process alive. 0 disables (the historical behavior).
    shutdown_when_ui_closes: bool = field(
        default_factory=lambda: _env_bool("SHUTDOWN_WHEN_UI_CLOSES", False)
    )
    ui_idle_shutdown_seconds: int = field(
        default_factory=lambda: _env_int("UI_IDLE_SHUTDOWN_SECONDS", 10)
    )


def get_settings() -> Settings:
    """Process-wide cached settings; call invalidate_settings() after env changes."""
    cached = getattr(get_settings, "__cached__", None)
    if cached is None:
        cached = Settings()
        setattr(get_settings, "__cached__", cached)
    return cached


def invalidate_settings() -> None:
    """Drop the cached Settings so the next get_settings() re-reads the env."""
    setattr(get_settings, "__cached__", None)
