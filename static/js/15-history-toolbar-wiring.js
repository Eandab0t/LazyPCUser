/* ------------------------------------------------- history toolbar wiring */
function initHistoryUI() {
  $("histSearch").addEventListener("input", debounce(() => {
    hist.q = $("histSearch").value.trim();
    histResetAndLoad();
  }, 300));
  $("histSite").addEventListener("input", debounce(() => {
    hist.site = $("histSite").value.trim();
    histResetAndLoad();
  }, 300));
  $("histFrom").addEventListener("change", () => {
    hist.since = $("histFrom").value;
    histResetAndLoad();
  });
  $("histTo").addEventListener("change", () => {
    hist.until = $("histTo").value;
    histResetAndLoad();
  });
  const chips = document.querySelectorAll("#histChips button");
  chips.forEach((b) => b.addEventListener("click", () => {
    const wasOn = b.classList.contains("on");
    chips.forEach((x) => x.classList.remove("on"));
    if (!wasOn) {
      b.classList.add("on");
      hist.status = b.dataset.status === "all" ? "" : b.dataset.status;
    } else {
      hist.status = "";
    }
    histResetAndLoad();
  }));
  $("histExport").addEventListener("click", () => {
    const p = new URLSearchParams();
    if (hist.q) p.set("q", hist.q);
    if (hist.status) p.set("status", hist.status);
    if (hist.site) p.set("site", hist.site);
    if (hist.since) p.set("since", String(new Date(hist.since).getTime() / 1000 || 0));
    if (hist.until) p.set("until", String(new Date(hist.until).getTime() / 1000 || 0));
    location.href = `/api/sessions/export?${p}`;
  });
  $("histExportJson").addEventListener("click", () => {
    const p = new URLSearchParams({ format: "json" });
    if (hist.q) p.set("q", hist.q);
    if (hist.status) p.set("status", hist.status);
    if (hist.site) p.set("site", hist.site);
    location.href = `/api/sessions/export?${p}`;
  });
  $("auditKinds").addEventListener("change", () => {
    AUDIT.kinds = $("auditKinds").value;
    loadAudit();
  });
  $("auditSearch").addEventListener("input", debounce(() => {
    AUDIT.q = $("auditSearch").value.trim();
    loadAudit();
  }, 300));
  $("auditExport").addEventListener("click", () => {
    const p = new URLSearchParams();
    if (AUDIT.kinds) p.set("kinds", AUDIT.kinds);
    if (AUDIT.q) p.set("q", AUDIT.q);
    location.href = `/api/audit/export?${p}`;
  });
  $("replayClose").addEventListener("click", closeReplay);
  $("replayModal").addEventListener("click", (e) => {
    if (e.target === $("replayModal")) closeReplay(); // click outside = close
  });
  document.addEventListener("keydown", (e) => {
    if ($("replayModal").classList.contains("hidden")) return;
    const t = e.target;
    const typing = t && (t.tagName === "INPUT" || t.tagName === "TEXTAREA" || t.isContentEditable);
    if (e.key === "Escape") {
      closeReplay();
    } else if (!typing && e.key === "ArrowLeft") {
      e.preventDefault();
      replaySetPosition(replay.i - 1);
    } else if (!typing && e.key === "ArrowRight") {
      e.preventDefault();
      replaySetPosition(replay.i + 1);
    }
  });
}

/* Pool lifecycle events: window opened/relaunched, launch retries, session
   discards, per-task claims. Shown collapsed under History so flakes (e.g.
   the window quietly relaunching after an external close) are visible.
   Re-rendered on each pool_changed bus event (no polling). */
async function renderPoolEvents() {
  try {
    const data = await (await fetch("/api/pool/events?limit=25")).json();
    const box = $("poolEvents");
    if (!box) return;
    if (!(data.events || []).length) {
      box.innerHTML = '<div class="empty">No pool events yet</div>';
      return;
    }
    box.innerHTML = "";
    const WARN = new Set(["launch_retry", "launch_failed", "relaunch_failed",
                          "external_close_relaunch", "session_discarded",
                          "browser_lost", "cleanup_failed"]);
    for (const e of data.events) {
      const div = document.createElement("div");
      div.className = "pool-ev" + (WARN.has(e.kind) ? " warn" : "");
      const bits = [e.ts ? e.ts.replace("T", " ").slice(11, 19) : ""];
      let label = `<b>${esc(e.kind)}</b>`;
      const d = e.detail || {};
      if (e.kind === "task_started" || e.kind === "task_released") {
        label += ` ${esc(d.mode || "")}${d.tab ? " tab " + esc(d.tab) : ""}`;
        if (e.kind === "task_released" && d.incidents) label += ` — ${d.incidents} incident(s)`;
      } else if (d.error) {
        label += ` — ${esc(String(d.error).slice(0, 90))}`;
      } else if (d.attempt) {
        label += ` #${esc(d.attempt)}`;
      }
      if (e.session) label += ` [${esc(e.session)}]`;
      div.innerHTML = `<span class="t">${esc(bits[0])}</span> ${label}`;
      box.appendChild(div);
    }
  } catch { /* server restarting */ }
}

async function onStart(ev) {
  ev.preventDefault();
  const task = $("taskInput").value.trim();
  if (task.length < 3) return;
  $("startBtn").disabled = true;
  try {
    const res = await fetch("/api/sessions", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ task }),
    });
    if (!res.ok) throw new Error((await res.json().catch(() => ({}))).detail || res.statusText);
    const snap = await res.json();
    resetFeed(snap.id);
    $("startBtn").disabled = false;
  } catch (err) {
    $("statusLine").textContent = `Could not start: ${err.message}`;
    $("startBtn").disabled = false;
  }
}
