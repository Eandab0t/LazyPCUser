# LazyPCUser

A browser agent that runs on your own machine with your own local model, and
refuses to do anything that changes something — clicks, typing, form submits —
until you say yes.

You type what you want in plain language. It opens a real Chrome window,
breaks the task into steps, and works through them. Reading, searching, and
scrolling happen on their own; the moment it wants to touch something, you get
a card showing the exact action and the exact JSON it will send. Approve, edit
it, deny with a comment, or cancel the run. Even the final "I'm done" waits
for your sign-off.

It runs on [Ollama](https://ollama.com) — no API keys, no cloud, nothing
leaves your machine. Passwords and 2FA codes are never automated: the agent
asks, you type them yourself.

> New here? **[GUIDE.md](GUIDE.md)** has three everyday recipes (school
> portal, eBay hunting, account cleanup) and what makes a good task brief.

## Quick start

You need Python 3.11+, [Ollama](https://ollama.com/download) with a model
pulled, and any installed Chrome, Edge, or Chromium (auto-detected).

Browser control is a hard task for an LLM. Use a 14B+ instruct model —
ideally 30B class. 7B models mostly flail. Text-only is fine; that's the
default.

```bat
ollama pull gpt-oss:20b

:: optional: a 32k-context variant so big pages fit (ollama/Modelfile.brain)
ollama create lazypc-brain -f ollama/Modelfile.brain

start.bat
```

`start.bat` creates a virtualenv, installs dependencies, makes your `.env`
from the example, and opens the UI at **http://127.0.0.1:8765**. On
Linux/macOS use `./start.sh`.

```bat
start_tray.bat   :: instead: tray app with toast notifications (Windows)
```

The tray icon turns amber when the agent needs you, toasts are clickable and
deep-link into the exact approval card, and there's a "Start with Windows"
toggle in the tray menu.

## Using it

Type a task — *"Go to Wikipedia, find when the Nintendo 64 released in Japan
and North America"* — and hit **Start**. Read-only stuff runs silently. When
the agent wants to type or click, a card appears with the action, the risk
level, why it's gated, and the raw JSON (editable under **Advanced**). Deny
with a comment and the agent re-plans; that's how you steer.

- **CAPTCHA / 2FA / passwords** — the agent hands these to you with a question
  card and waits. It never tries to solve, bypass, or record them. Your reply
  text is stored as a length only, never as content.
- **Progress** — the Live status card shows a step bar (`step 7 / 40`) driven
  by the agent's actual step events.
- **⚙ Quick settings** in the header flips result validation, page vision,
  desktop control, or the step cap without editing `.env`. Changes persist
  with a backup and apply immediately — no restart.
- **Spreadsheets** — the agent builds rows and calls `create_spreadsheet`; you
  approve the exact content and the `.xlsx` lands in `Downloads/`.

Expect a local 20B model to need 20–60s per step. That's the honest pace of
running this locally.

### Things people actually use

| Feature | What it does |
|---|---|
| **Task queue** | Line up errands with **+ Queue**; they run one at a time and survive restarts. Drag to reorder, pause the worker, retry failures, batch-paste many at once, double-click to edit text in place. |
| **Scheduled tasks** | Hourly / daily / weekly cadences through the normal approval gate. |
| **One window** | All tasks share a single browser window, one tab per task. Tabs are titled after their task; a watchdog quietly relaunches the window if you close it while idle. If the browser dies mid-run, the task retries once on a fresh window and History says so. |
| **Parallel tasks** | `PARALLEL_TABS=2` or `3` runs queued tasks simultaneously in separate tabs of the same window, each with its own approval cards. Throwaway profile only. |
| **History & replay** | Every session is searchable and filterable (by task, result, and the domains it actually visited). **Replay** scrubs through the run gate by gate; the audit log lists every approval, denial, and reply with CSV export. |
| **Model manager** | See pulled Ollama models, switch with one click (live-applied), pull new ones with a progress bar. Vision-capable models get a chip. |
| **Desktop control** | Optional: the agent can drive your real mouse/keyboard/windows under the same gate. Screenshots are read through Windows OCR with click coordinates, optionally described by a small vision model (`moondream`). No shell execution exists. |
| **Persistent profile** | By default every session is a throwaway profile. Opt into a folder and logins survive restarts — the UI shows an amber pill so you always know which mode you're in. |

## Configuration

Everything lives in `.env` (the Settings page edits it safely with backups,
or just use the header's ⚙ Quick settings):

| Variable | Default | Meaning |
|---|---|---|
| `OLLAMA_BASE_URL` | `http://localhost:11434/v1` | OpenAI-compatible endpoint |
| `OLLAMA_MODEL` | `qwen2.5:14b` | Must match a model you pulled |
| `HOST` / `PORT` | `127.0.0.1` / `8765` | Web UI bind address |
| `MAX_STEPS` | `40` | Agent step budget per task |
| `GATE_MODE` | `supervised` | `auto` frees routine clicks/typing; HIGH risk, passwords, desktop, and `done` still always ask |
| `RESULT_VALIDATION` | `true` | A second LLM call grades the "done" claim before you see it |
| `USE_VISION` | `false` | Send page screenshots (needs a vision model) |
| `STEP_TIMEOUT` | `0` | Keep at 0 — approvals wait *inside* a step |
| `HEADLESS` | `false` | Watching the window is part of the safety model |
| `BROWSER_PROFILE_DIR` | *(empty)* | Opt-in persistent profile (disables parallel mode) |
| `PARALLEL_TABS` | `1` | Opt-in 2–3 concurrent tasks |
| `TRUSTED_DOMAINS` | *(empty)* | Extra domains that skip the gate for non-HIGH actions |
| `SHUTDOWN_WHEN_UI_CLOSES` | `false` | Shut down ~10s after the last UI tab closes |
| `DESKTOP_CONTROL` | `false` | Real mouse/keyboard control (still fully gated) |
| `DESKTOP_VISION_MODEL` | *(empty)* | e.g. `moondream`, describes desktop screenshots |

## How the gate works

`lazypcuser/gate.py` risk-scores every action before it executes:

- **HIGH** — form submits, deletes, anything touching passwords, cards, CVV,
  OTP codes, SSN, CAPTCHA. Always held for approval, everywhere.
- **MEDIUM** — clicks, typing, selects, uploads, tab-close, downloads, and any
  unrecognized action (the conservative default). Held unless you're on a
  trusted domain.
- **LOW** — navigation, scrolling, reading, extraction. Never gated.

The registry's `execute_action` is wrapped, so nothing executes without
passing `classify()` first — not even actions the model invents. The `done`
action always asks. A stuck-run watchdog auto-denies exact back-to-back
repeats with a diagnosis, asks you one repeat later, and ends runs that
cannot progress.

## Project layout

```
main.py                  # python main.py → UI at 127.0.0.1:8765
lazypcuser/
  gate.py                # risk classifier + task-policy prompts
  session.py             # event stream, approvals, JSONL persistence
  browserpool.py         # one shared window, one tab per task, watchdog
  runner.py              # browser-use agent + gated registry + watchdogs
  main.py                # FastAPI: REST + SSE + static hosting
static/                  # vanilla JS single-page UI, no build step
scripts/                 # ~45 test suites + tools (mock LLM, e2e, reports)
```

`scripts/mock_llm.py` speaks the OpenAI-compatible protocol, so
`scripts/e2e_test.py` can drive a real Chromium through the full approval
pipeline (approve, deny-then-recover, cancel) without any model installed.
`scripts/test_ui_smoke.py` drives the actual web UI headless. Run any suite
with `.venv/Scripts/python scripts/<name>.py` — they print PASS/FAIL and
sandbox their data.

## API quick reference

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/config` | Effective settings |
| GET | `/api/health` | Pool + queue + Ollama + version |
| POST | `/api/sessions` | Start a task `{"task": "..."}` |
| GET | `/api/sessions/{id}/events` | Live SSE event stream |
| POST | `/api/sessions/{id}/approval` | `approve` / `deny` / `cancel` / `reply` |
| GET | `/api/events` | Global SSE stream (`?since_seq=` replays) |
| GET/POST | `/api/quick_settings` | Flip validation/vision/desktop/steps live |
| POST | `/api/queue` | Queue a task; `/pause`, `/resume`, `/reorder`, `/retry_failed` too |
| GET | `/api/pool/health` | Shared-window state, slots, last recovery |
| GET | `/api/audit` | Approval/denial trail (`/export` for CSV) |
| GET/POST | `/api/env` | Read/validate/save `.env` (backed up) |
| GET | `/api/sessions/{id}/replay` | Condensed per-gate timeline |
| GET/POST | `/api/schedules` | List / create scheduled tasks; `/{id}/enabled`, `/{id}/run-now`, `DELETE /{id}` |
| GET/PUT | `/api/instructions` | Standing instructions text injected into every task prompt |
| POST | `/api/queue/clear-finished` | Drop finished queue items; optional `{"keep": N}` (default keeps a few) |

The UI keeps itself live with one SSE subscription — no polling timers.

## Troubleshooting

- **"LLM backend not reachable"** — start Ollama and check `OLLAMA_BASE_URL`.
  The header pill goes green when it answers.
- **Agent loops or does dumb things** — the local-model reality gap. Bigger
  model, lower `MAX_STEPS`, or a more precise brief ("go to X, find Y, extract
  Z"). Deny and redirect instead of letting it thrash; the watchdog will
  eventually stop it for you.
- **`does not support multimodal requests`** — a text-only model got
  screenshots. Keep `USE_VISION=false` for text-only models.
- **Feed frozen mid-run** — the UI reconnects itself, and **Stop task** works
  even when the approval card went stale. Worst case: History → open session →
  stop it there.

## Platform cautions

- **eBay** (and similar): their user agreements prohibit unauthorized
  third-party AI agents and automated scraping. Approval-gated purchases are
  closer to the spirit of human review, but automated browsing itself is
  flagged — keep it to modest, human-paced searching, never automate
  purchases without review, and know that suspensions can spread across your
  accounts. This tool does not and will not bypass bot detection.
- **School portals**: submitting assignments on your behalf may violate
  academic-integrity rules — keep submissions human-driven.
- **Account creation/deletion** via automation may violate site terms even
  with per-step approvals.

## Similar projects

If this isn't quite what you need, these are the ones worth knowing:

- [browser-use](https://github.com/browser-use/browser-use) — the Python
  library this project is built on. Cloud or local LLMs, but fully autonomous:
  no built-in human checkpoint on every action.
- [Skyvern](https://github.com/Skyvern-AI/skyvern) — LLM+CV agent aimed at
  recurring portal workflows, with a hosted offering and a workflow UI.
- [nanobrowser](https://github.com/nanobrowser/nanobrowser) — Chrome-extension
  multi-agent web automation. Closest in spirit, but it lives in the browser
  rather than driving a dedicated window from a local server.
- [Stagehand](https://github.com/browserbase/stagehand) — Playwright-style SDK
  where you write the automation and the LLM fills the gaps. For developers
  embedding AI into existing scripts rather than delegating whole tasks.
- [OpenAI Operator](https://openai.com/index/introducing-operator/) — the
  hosted take on the same idea. LazyPCUser is the "your hardware, your model,
  your data never leaves the machine" answer.

The niche this fills: **every** mutating action behind a human card, a
queue/scheduler around it, and everything running locally on your own GPU —
with the audit trail to prove what was approved and when. Broader lists:
[awesome-web-agents](https://github.com/steel-dev/awesome-web-agents),
[awesome-local-ai](https://github.com/janhq/awesome-local-ai).

## License

[MIT](LICENSE)
