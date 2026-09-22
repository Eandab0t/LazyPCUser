# AI ORIENTATION — read this first

You are looking at **LazyPCUser**, a local-first, human-supervised browser/desktop
agent. A local LLM (Ollama, OpenAI-compatible endpoint) drives a real Chromium
browser and — opt-in — the real desktop. Every mutating action pauses at an
**approval gate** in a local web UI; read-only actions run freely. It
deliberately does NOT solve CAPTCHAs, bypass bot detection, automate 2FA, or
guess credentials — humans handle those.

This zip is source + docs + tests only: no `.venv/`, no runtime data, no
`.env` (only `.env.example`). It should run anywhere Python 3.12 +
`pip install -r requirements.txt` works after `copy .env.example .env`.

---

## The one thing you must not break

**The approval gate.** Everything in `gate.py` and its call sites is the
product's safety contract:

- HIGH-risk actions, sensitive data (password / card / CVV / OTP / SSN /
  CAPTCHA), desktop mutations, and `done` ALWAYS require explicit human
  approval. `gate.classify()` decides; `Risk` is LOW / MEDIUM / HIGH.
- The gate has two modes (`GATE_MODE`, toggled live via POST /api/gate_mode
  or the header pill): **supervised** gates every mutating action; **auto**
  frees the boring interactive MEDIUM actions (click, input, type_text,
  select_dropdown, scroll) but keeps a middle tier gated — `upload_file`,
  `write_file`/`replace_file`, `close` stay supervised in auto (MEDIUM is
  the classify() *default*, so an unknown action name is NOT auto-run) —
  and the floor above all of it — HIGH risk, sensitive data (any
  `key_type`), desktop mutations, `done` — still always asks. Auto-ran
  actions are audited: each emits an `action_auto` log event that surfaces
  as an "auto" row in the Audit view. Never widen the auto path beyond
  that floor.
- No shell execution, no credential guessing, no CAPTCHA/bot-detection work.
- The gate is enforced server-side, not in the UI. The web UI is a window
  onto state, never the enforcement point. Do not "simplify" by trusting it.
- Existing tests encode these guarantees. If you change gate behavior,
  `test_desktop_gate.py`, `e2e_test.py`, and `test_reliability.py` will tell you.

## Architecture in one paragraph

FastAPI server (`main.py`) serves a no-build vanilla JS/CSS UI (`static/`)
and a REST + SSE API on `http://127.0.0.1:8765`. `runner.py` turns a task
string into a `Session` (`session.py`) driven by browser-use over CDP, with
the LLM built per-run by `build_llm()` (config re-read each start → most
config changes apply live). `browserpool.py` manages ONE shared browser
window: tasks take an exclusive lock (serial) or 2–3 parallel tabs
(opt-in); a watchdog relaunches the window if closed externally. Every
task persists to `logs/runs/*.jsonl` (raw events, `seq`-numbered) and
`logs/session_history.json` (index). A global event bus (`events.py`,
max 2000 events) feeds ONE SSE stream `/api/events` — the UI has **zero
polling timers**. `queue.py` runs a durable worker (pause/reorder/edit/retry)
over `logs/queue.json`.

## Module map (lazypcuser/)

| File | Purpose |
|---|---|
| `main.py` | FastAPI app: all REST endpoints, global SSE, lifespan (pool setup, orphan sweep, watchdog) |
| `session.py` | `Session`: one agent run; emits seq-numbered events to `logs/runs/*.jsonl` |
| `gate.py` | Risk classification: `classify()`, `Decision`, sensitive-data detection, task policy |
| `runner.py` | `start_session()` / `build_llm()` / `setup_pool()`; browser-loss auto-retry (one attempt, marked in provenance); result VALIDATION before `done` — a second LLM pass grades the claimed result (tolerant grading: FAIL anywhere fails, unparseable fails OPEN with a reason; `validation_failed` events; suite `test_result_validation.py`) |
| `browserpool.py` | Shared-window pool: locking, parallel slots, tab title stamps, watchdog, recovery events |
| `queue.py` | Durable task queue + worker; drag-reorder, batch paste, inline edit, retry-failed, clear-finished (POST `/api/queue/clear-finished`, optional `{"keep": N}` body, default keeps the newest few finished items — `{"keep": 0}` wipes them all; running/queued never touched) |
| `config.py` | `Settings` dataclass from env; **cached** — call `invalidate_settings()` after changing env |
| `envfile.py` | Safe `.env` parser/writer (backups, comments preserved, validation registry) |
| `events.py` | In-process event bus; `publish()` / `snapshot(since_seq)`; feeds SSE |
| `historyapi.py` | Paginated/searchable history + condensed replay + audit log |
| `desktop.py` | Opt-in desktop control (Windows); vision descriptions via `DESKTOP_VISION_MODEL` |
| `notify.py` | Toasts (tray + UI) for approvals/questions |
| `scheduler.py` | Cowork-style scheduled tasks: cadence math (hourly/daily/weekly), `logs/schedules.json` store, 20s tick enqueues due tasks into the normal queue (catch-up fires once; identical task already queued/running -> skipped). API: `GET/POST /api/schedules`, `POST /api/schedules/{id}/enabled`, `POST /api/schedules/{id}/run-now`, `DELETE /api/schedules/{id}`. `DISABLE_SCHEDULER=1` turns the loop off |
| `instructions.py` | Cowork-style standing instructions: human text injected into EVERY task prompt (`logs/instructions.md`, `GET/PUT /api/instructions` key `text`). Template order is `{task}{standing}{SYSTEM_RULES_PROMPT}` — standing text sits BEFORE the safety rules, so rules win any conflict; it steers preferences only, never gate overrides. NOTE: the file can hold personal details (emails, paths) — treat it as sensitive, it lives in gitignored `logs/` and never leaves the machine |
| `poolreport.py` | Weekly flakiness report from `pool_events.jsonl` |

Frontend: `static/index.html` (markup only — CSS lives in `static/style.css`)
+ `static/js/*.js`: **the JS is split into ~26 ordered section files**
(`00-header`, `00-theme` … `25-stats`, `99-assert-contract`) sharing ONE scope — the server concatenates them at
`GET /static/app.js` in sorted order (see `main.py`), so each file can see
every other's top-level consts exactly like the old single 2800-line
`app.js` did. **Known limitation, deliberate:** one shared scope, no ES modules,
no build step — `node --check` on a single section won't catch cross-file
errors; check the concatenation (`cat static/js/*.js | node --check`), and
`99-assert-contract.js` type-checks the ~15 cross-section functions at page
load (extend its list when adding one). The bundle is served with an ETag
+ If-None-Match revalidation, so repeat loads answer 304 and edits are
picked up immediately.

History instrumentation: `GET /api/stats` (`historyapi.build_stats`)
aggregates finished runs into per-site x per-status rows with success
rates (all-time + a recent window). The History view renders it in the
"Success by site" card. Done-vs-everything-else is the success signal —
`stopped`/`cancelled` runs count as not-done by design (a scheduled run
that silently failed must be visible, not averaged away).
Section order matters (state before users of state; boot at 11 runs its
`DOMContentLoaded` wiring late). When adding frontend code: create a new
numbered section or extend an existing one; do not reintroduce a monolith.
Hash router, global SSE subscription, virtualized feed, command palette
Ctrl/Cmd+K, settings editor, model manager, profile manager, replay scrubber.

## Running it

```bash
pip install -r requirements.txt
copy .env.example .env        # then edit OLLAMA_BASE_URL / OLLAMA_MODEL if needed
python main.py                # server on http://127.0.0.1:8765
python tray_app.py            # optional tray icon (Windows)
```

Tests run WITHOUT a real LLM: `scripts/mock_llm.py` fakes Ollama's
OpenAI-compatible endpoint. Most suites also fake/stub the browser layer;
the few that launch real Chromium do so against throwaway profile dirs
(`scripts/kill_test_browsers.py --kill` sweeps leftovers).

## Test suite (scripts/, plain asserts + exit codes)

Fast / no browser: `test_settings_env.py` (49), `test_model_manager.py` (50),
`test_profile_manager.py` (44), `test_phase2_history.py`, `test_events_api.py`,
`test_pool_health.py`, `test_flakiness_report.py`, `test_tab_title_stamp.py`,
`test_queue.py`, `test_queue_features.py`.

Browser-heavy (slower, real Chromium): `e2e_test.py`, `test_reliability.py`,
`test_parallel_tabs.py`, `test_window_watchdog.py`, `test_browser_lost_retry.py`,
`test_desktop_gate.py`, `test_desktop_vision.py`, `test_tray.py`,
`test_tray_toasts.py`, and `test_ui_smoke.py` (headless Playwright against the
real server + mock LLM: 104 checks covering palette, shortcuts, theme,
settings, queue power features, model/profile managers, replay scrubber,
deep links), plus `test_ui_mobile.py` (same harness at PHONE widths 360/390/480:
every routed view + the palette, batch form, live gate cards and the replay
modal must never grow a horizontal scrollbar or poke an unclipped element
past the viewport).

Run any with the venv python; each prints `PASS` and exits 0 on success.

## Conventions & sharp edges

- **Config**: `get_settings()` is cached; after mutating `os.environ` call
  `config.invalidate_settings()`. `.env` writes go through `envfile.update_env()`
  only (validated, atomic, backed up) — never hand-write the file.
- **Events**: anything the UI should react to is `events.publish(kind, ...)`
  → SSE. Kinds: `session_*`, `approval_*`, `queue_changed`, `pool_changed`,
  `ollama_changed`, `profile_changed`, `config_changed`, `history_changed`.
- **Persistence**: JSONL run logs are append-only — never rewrite them.
  History index and queue state are JSON read/rewritten under locks.
- **Windows-first**: the primary platform is Windows (paths, tray, explorer).
  Desktop control hard-fails with a clear RuntimeError elsewhere by design.
- **Line endings**: `static/` files use CRLF; some scripts LF. Don't bulk-
  convert; use targeted edits.
- **No build step**: vanilla JS only. No npm, no CDN, no frameworks. The
  syntax gate is `node --check` on the CONCATENATION:
  `cat static/js/*.js > /tmp/a.js && node --check /tmp/a.js`
  (per-file checks miss cross-section references by design).
- **Tests are behavioral**: they assert server state, files on disk, and bus
  events, not UI text. Keep that style.
- If you add an endpoint: document it in README's API table, and add/extend a
  test. If it mutates config: broadcast `config_changed` and decide honestly
  whether `restart_required` is true. Quick settings (`GET/POST
  /api/quick_settings`) is the reference implementation: persist via
  envfile.update_env, mirror into os.environ, invalidate_settings(),
  broadcast `config_changed` with `restart_required=False`.
- The runner emits every agent step to the session feed as
  `session.emit("step", n=…, max_steps=…, url=…)` — the UI's progress bar
  and historyapi's step replay both render from it. Keep `max_steps` in the
  payload when touching `_on_step_end`.

## Where to be careful

- `browserpool.py` internal locking (`_lock`, `_slot_sessions`) — take the
  lock, never bypass it; the profile dir forces serial mode.
- browser-use is a pinned dependency; only `runner.py`/`browserpool.py` may
  touch its internals (wrapped in small helpers with fallbacks).
- `logs/` in a REAL deployment contains browsing history — code reading it
  must never transmit it anywhere. There is no telemetry anywhere in this
  codebase; keep it that way.

**Close-on-last-tab (`SHUTDOWN_WHEN_UI_CLOSES`).** Launchers call
`lazypcuser.main.install_shutdown_hook()` when they start uvicorn; that hook
is both the graceful-exit path and the arming switch for the close-on-last-tab
watcher. No hook (tests, bare `uvicorn lazypcuser.main:app`) = watcher never
arms, so in-process test suites are immune even with the flag on in `.env`.
The watcher exits only after the last `/api/events` SSE stream has been gone
for the grace period (`UI_IDLE_SHUTDOWN_SECONDS`), and `_ui_busy()` in
`main.py` vetoes while any session is unfinished or the queue worker has
work - the exit lands the moment the work ends. Changing the hook protocol
affects `main.py` (console) and `tray_app.py` (which also exits when its
hosted server thread ends, and follows an attached server into exit).
