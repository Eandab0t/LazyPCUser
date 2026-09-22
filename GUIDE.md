# LazyPCUser — everyday user guide

One page, three recipes, zero fluff. Start here after `start.bat`
(or `start_tray.bat`): **http://127.0.0.1:8765**

## The 20-second mental model

You type a task in plain language. The agent works in **one shared browser
window** — each task gets its own tab in that window (read-only stuff:
searching, scrolling, reading just happens). **The moment it wants to *type,
click, or submit* something, a card appears showing exactly what it will do — you **Approve**, **Edit** the JSON, **Deny with a
comment**, or **Cancel**. Even the final answer waits on a card. Passwords,
card numbers, and 2FA/CAPTCHA are never automated: the agent asks you and you
type them (in the agent's browser window, or in a `question` card).

**Pace:** a local model thinks for ~20–60s per step. That's normal. If it's
going down a wrong path, don't cancel — **Deny with a comment** ("that's the
wrong listing, pick the one under $40") is how you steer.

**Running errands side by side:** with `PARALLEL_TABS=2` (or `3`) in `.env`,
queued tasks run at the same time, each in its own tab of the same window —
and each gets its **own** approval cards, so answer them as they come in. The
tab titles show which task is which.

**Batching:** several errands? Hit **+ Queue** instead of **Start** — they
run one at a time and the console follows along. You approve each task's
cards as it comes up; nothing runs past you.

---

## Recipe 1 — School portal (assignments)

**Task box:**
> Go to [your portal URL]. Log in — I'll handle the login. Then check my
> assignments and list anything due in the next 7 days with its due date.

**How it plays out:**
1. The agent navigates to the portal (free), then hits a login page. It will
   ask a **question** — reply "go to the login page and wait" and type your
   password yourself in the browser window. 2FA/CAPTCHA: same deal — it asks,
   you handle it.
2. From there it's read-only: finding the assignments page, reading due dates.
   You'll mostly just watch.
3. It ends with a `done` card: the list of what's due and when. Approve it and
   it lands in History (the full log is in `logs/runs/`).

**Tip:** want the files too? Add "and download the syllabus PDF to my
Downloads folder" — the download itself gates as medium risk.

**Pro move:** enable persistent logins (`.env`: `BROWSER_PROFILE_DIR=...`,
see README) once, log into the portal yourself one time, and every future
session starts already logged in — the agent never needs your credentials at
all. Treat desktop control (`DESKTOP_CONTROL=true`) the same way: useful,
opt-in, and every action still stops for you.

---

## Recipe 2 — eBay hunting (search & compare)

**Task box:**
> Search eBay for a used ThinkPad T480 under $50 with at least 8GB RAM and
> 256GB SSD. Compare the first 5 results (price, condition, shipping) and
> tell me which two are the best deals. Don't buy anything.

**How it plays out:**
1. Searching, opening listings, scrolling — all free, no prompts.
2. You'll get maybe one or two prompts early (typing the search terms).
3. The final `done` card carries the comparison and its top-two picks.
4. The "don't buy anything" line is belt-and-suspenders: buying would require
   your approval anyway (checkout pages escalate to HIGH and typing near a
   payment field always stops for you).

**Good variants:** "…and tell me if the price of X drops below $Y" style
watch tasks work as repeated sessions; "watchlist" style monitoring is best
run through persistent mode so you stay logged in.

**The caution (short version):** eBay's terms restrict automated agents and
scraping. Keep this to modest, human-paced searching with human-approved
purchases. Don't automate purchases without review, don't create accounts to
dodge limits, and don't ask the agent to touch bot detection — it won't;
that's built out of the tool, not just discouraged.

---

## Recipe 3 — Account cleanup (deactivate / delete)

**Task box:**
> Go to [service].com's account settings. Find where account deletion or
> deactivation lives. Do NOT delete anything — just walk me through every
> step and list what I'll lose (data, subscriptions, linked accounts).

**How it plays out:**
1. The agent finds the settings/deletion page (free) and reports the path.
2. If you want it to actually do it: every click on that path gates, the
   confirmation/reason flows are HIGH risk, and any "type your password to
   confirm" moment becomes a question card — you type it, not the agent.
3. Deletion emails/confirmation links: handle those in your own mail.

**Good variants:** "unsubscribe me from all marketing emails in my [service]
account" (each unsubscribe click gates); "download my data export from
[service] before we delete it" (download gates as medium).

**Rule of thumb for anything destructive:** first run with "do NOT delete —
just show me", then a second session if you're satisfied.

---

## When it goes sideways

| Symptom | Fix |
|---|---|
| Sitting on one step a long time | Probably still thinking. If >2 min on the *same* step, Deny with "try a different approach". |
| Wrong element clicked / wrong page | Deny, describe the target better ("the blue 'Search' button, not the nav one"). |
| Loops between the same two pages | Cancel, reword the task with concrete URLs and steps. |
| Agent missed something obvious | Lower your ambition per run — 3 clear steps beat 1 vague goal. |
| Browser window closed mid-run | That ends that task with a clear message. The next task reopens the shared window automatically. Leave it alone except during CAPTCHA/2FA. |
| `400 multimodal` error in the log | You set `USE_VISION=true` with a text-only model — flip it back to `false`. |

**Write tasks like you'd brief a temp:** the site, the goal, the output you
want, and what's off-limits. The agent is only as good as the brief.

You don't have to write these from scratch — the console has **clickable
example-task chips** right under the task box (school / eBay / accounts).
Each one loads a ready-made best-practice brief into the input so you can
tweak it: site, concrete goal, the exact output to report, explicit
off-limits, and a "stop and ask instead of guessing" escape hatch. Hover a
chip to preview its full task text.

Once you've written a brief you like, keep it: the **Save chip** button
appears under the box whenever the task field has text. Label it (or let it
auto-label), and it becomes a chip of your own — stored on the server, so
it's still there after a restart. Delete with the ✕ on the chip. Reusing a
proven brief is the whole point: same site, same good result.

As you type, the **task coach** right above the chips grades your brief on
the three components — `goal` (a named site/app), `output` (what to report
back), `limits` (an explicit fence like "do not buy anything"). Green dots
mean covered, amber dots carry a one-line fix in the tooltip, and a fourth
warning appears when the task mentions a password or other secret (the agent
will always hand those to you). It's instant local pattern-matching — hints,
never blocks — so you can always start a rough task and steer it with Deny.

Curious whether it pays off? `.venv\Scripts\python scripts\coach_report.py`
compares finish rates and denials-per-run between briefs the coach would
score ≥2 and the rest, straight from your history log.
