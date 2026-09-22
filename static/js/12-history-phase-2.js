/* ----------------------------------------------------- history (Phase 2) */
/* The History view is now server-searched and paginated: the query goes to
   /api/sessions/browse (search + status + site + date filters), rows arrive
   50 at a time, and each row carries inline actions (open, replay, exports,
   run again). The audit trail and the replay modal live here too. */
const hist = { q: "", status: "", site: "", since: "", until: "",
               offset: 0, total: 0, hasMore: false, loading: false, rows: [] };
const AUDIT = { entries: [], total: 0, kinds: "", q: "", loading: false };

const STATUS_ORDER = ["done", "error", "stopped", "cancelled", "running",
                      "waiting", "queued", "starting"];
const STATUS_COLORS = { done: "var(--green)", error: "var(--red)",
                        stopped: "var(--amber)", cancelled: "var(--amber)",
                        running: "var(--accent2)", waiting: "var(--amber)",
                        queued: "var(--dim)", starting: "var(--dim)" };

function debounce(fn, ms) {
  let t = null;
  return (...args) => {
    clearTimeout(t);
    t = setTimeout(() => fn(...args), ms);
  };
}

function histResetAndLoad() {
  hist.offset = 0;
  return loadHistoryPage();
}

async function loadHistoryPage(append) {
  if (hist.loading) return;
  hist.loading = true;
  try {
    const p = new URLSearchParams({ offset: hist.offset, limit: 50 });
    if (hist.q) p.set("q", hist.q);
    if (hist.status) p.set("status", hist.status);
    if (hist.site) p.set("site", hist.site);
    if (hist.since) p.set("since", String(new Date(hist.since).getTime() / 1000 || 0));
    if (hist.until) p.set("until", String(new Date(hist.until).getTime() / 1000 || 0));
    const res = await fetch(`/api/sessions/browse?${p}`);
    if (!res.ok) throw new Error(res.status);
    const data = await res.json();
    hist.rows = append ? hist.rows.concat(data.history) : data.history;
    hist.total = data.total;
    hist.hasMore = !!data.has_more;
    hist.offset += data.history.length;
    renderHistory();
  } catch {
    /* server restarting; next bus event re-triggers */
  } finally {
    hist.loading = false;
  }
}

function renderHistory() {
  const list = $("historyList");
  list.innerHTML = "";
  $("histCount").textContent = hist.total
    ? `${hist.total} session${hist.total === 1 ? "" : "s"}` : "";
  if (!hist.rows.length) {
    list.innerHTML = '<div class="empty">No sessions match.</div>';
    return;
  }
  for (const s of hist.rows) {
    const div = document.createElement("div");
    div.className = "session-link";
    const when = s.created ? new Date(s.created * 1000).toLocaleString() : "";
    const persist = s.persistent_profile
      ? ' · <span class="persist-tag" title="Ran with a persistent profile (logins saved)">Persist</span>' : "";
    const pool = s.pool || {};
    const incidents = pool.incidents || [];
    let poolTag = "";
    if (pool.mode === "parallel") {
      poolTag += ' · <span class="pool-tag" title="Ran as a parallel tab of the shared window">Par-tab</span>';
    }
    if (incidents.length) {
      const kinds = incidents.map((i) => i.kind).join(", ");
      poolTag += ` · <span class="pool-tag warn" title="${esc(kinds)} — the shared browser had a hiccup; the pool recovered (see the session's log)">⚠ ${incidents.length}</span>`;
    }
    if (s.attempt > 1 || pool.attempt > 1 || pool.retried) {
      poolTag += ' · <span class="pool-tag" title="Browser was lost mid-run; the task auto-retried once with a fresh window">↻ retry</span>';
    }
    const actions = document.createElement("div");
    actions.className = "hist-actions";
    actions.innerHTML = `
      <button data-act="open" title="Open this session">Open</button>
      <button data-act="replay" title="Condensed step-by-step timeline">Replay</button>
      <button data-act="rerun" title="Start this task again">Run again</button>
      <button data-act="jsonl" title="Download the raw run log (JSONL)">.jsonl</button>
      <button data-act="gates" title="Download the gate decisions (CSV)">Gates CSV</button>`;
    actions.addEventListener("click", (e) => {
      const act = e.target && e.target.dataset && e.target.dataset.act;
      if (!act) return;
      e.stopPropagation();
      if (act === "open") openSession(s.id);
      else if (act === "replay") openReplay(s.id, s.task);
      else if (act === "rerun") rerunTask(s.task);
      else if (act === "jsonl") location.href = `/api/sessions/${s.id}/export`;
      else if (act === "gates") location.href = `/api/sessions/${s.id}/export?format=csv`;
    });
    div.innerHTML = `<span class="task"></span>
      <span class="meta"><span class="status-${s.status}">${s.status}</span> · ${when}${persist}${poolTag}</span>`;
    div.querySelector(".task").textContent = s.task || "(untitled)";
    div.appendChild(actions);
    div.addEventListener("click", () => openSession(s.id));
    list.appendChild(div);
  }
  if (hist.hasMore) {
    const more = document.createElement("div");
    more.className = "empty";
    more.style.cursor = "pointer";
    more.style.color = "var(--accent2)";
    more.textContent = `↓ Load more (${hist.total - hist.rows.length} older)`;
    more.addEventListener("click", () => loadHistoryPage(true));
    list.appendChild(more);
  }
}

function rerunTask(task) {
  const input = $("taskInput");
  if (input) input.value = task || "";
  const form = $("taskForm");
  if (form) form.requestSubmit();
}
