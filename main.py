"""Single-command entry point: `python main.py` → web UI at http://127.0.0.1:8765"""
from __future__ import annotations

import uvicorn

import lazypcuser.main as app_main
from lazypcuser.config import get_settings


def main() -> None:
    s = get_settings()
    print(f"""
  LazyPCUser - supervised browser agent
  ----------------------------------------------
  Web UI   : http://{s.host}:{s.port}
  LLM      : {s.model} @ {s.base_url}
  Steps    : max {s.max_steps}, per-step timeout {s.step_timeout or 'none'}
  Headless : {s.headless}  (keep False so you can watch and take over)
""")

    try:
        import browser_use  # noqa: F401
    except ImportError:
        raise SystemExit(
            "browser-use is not installed in this environment.\n"
            "Run start.bat (Windows) or ./start.sh - or:\n"
            "  pip install -r requirements.txt && python -m playwright install chromium"
        )

    # Explicit Server (not uvicorn.run) so close-on-last-tab can ask us to
    # wind down gracefully: the hook flips should_exit, uvicorn runs the
    # lifespan shutdown (closing the agent browser window), and the process
    # exits cleanly - with SHUTDOWN_WHEN_UI_CLOSES, closing the last browser
    # tab closes the server.
    config = uvicorn.Config("lazypcuser.main:app", host=s.host, port=s.port,
                            log_level="info")
    server = uvicorn.Server(config)
    app_main.install_shutdown_hook(lambda: setattr(server, "should_exit", True))
    server.run()


if __name__ == "__main__":
    main()
