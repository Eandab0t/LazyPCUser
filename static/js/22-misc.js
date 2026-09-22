/* ---------------------------------------------------------------- misc */
/* Theme toggle: flips the token set on <html>, persists the choice, and
   keeps the button glyph honest (☀ = currently dark, click for light). */
function themeIsLight() {
  return document.documentElement.dataset.theme === "light";
}

function syncThemeBtn() {
  const b = $("themeBtn");
  b.textContent = themeIsLight() ? "☀" : "☾";
  b.title = themeIsLight() ? "Switch to dark theme" : "Switch to light theme";
}

function toggleTheme() {
  if (themeIsLight()) {
    delete document.documentElement.dataset.theme;
    try { localStorage.setItem("lpu_theme", "dark"); } catch { /* ignore */ }
  } else {
    document.documentElement.dataset.theme = "light";
    try { localStorage.setItem("lpu_theme", "light"); } catch { /* ignore */ }
  }
  syncThemeBtn();
}

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));
}

async function openSession(sessionId) {
  if (parseHash().view !== "tasks") {
    // Route first (renderRoute re-invokes openSession for the actual load);
    // set the marker synchronously so the guard prevents a double load.
    state.sessionId = sessionId;
    routeTo("tasks", { session: sessionId });
    return;
  }
  try {
    // limit=200: a thousands-of-steps session no longer ships its whole event
    // log on open - the newest 200 rows load, "load earlier" pages back.
    const snap = await (await fetch(`/api/sessions/${sessionId}?limit=${FEED_CAP}`)).json();
    // Reopen: replay the snapshot BEFORE connecting SSE so the stream resumes
    // at the right cursor and nothing renders twice.
    state.sessionId = sessionId;
    state.approvalId = null;
    state.esGeneration += 1;
    if (state.es) { state.es.close(); state.es = null; }
    state.cursor = 0;
    _feedTrimmed = false;
    state.firstSeq = 0;
    state.hasMore = false;
    $("loadEarlier").classList.add("hidden");
    setStopVisible(sessionId);
    $("feed").classList.remove("hidden");
    $("feed").innerHTML = "";
    $("approvalCard").classList.add("hidden");
    for (const ev of snap.events) { renderEvent({ ...ev }); state.cursor = ev.seq + 1; }
    state.firstSeq = snap.first_seq || 0;
    state.hasMore = !!snap.has_more;
    $("loadEarlier").classList.toggle("hidden", !snap.has_more);
    $("statusLine").textContent = `Status: ${snap.status}`;
    if (snap.approval) {
      showApproval({
        approval_id: snap.approval.approval_id,
        kind: snap.approval.kind,
        action: snap.approval.action,
        params: snap.approval.kind === "question"
          ? { question: snap.approval.params && snap.approval.params.question }
          : snap.approval.params,
        risk: snap.approval.risk,
        reasons: snap.approval.reasons,
        key_type: snap.approval.key_type,
      });
    }
    if (snap.result_text) {
      const row = document.createElement("div");
      row.className = "ev done";
      row.innerHTML = `<span class="t"></span><div class="body">✔ ${esc(snap.result_text)}</div>`;
      $("feed").appendChild(row);
    }
    if (!["done", "error", "cancelled", "stopped"].includes(snap.status)) {
      connectEvents();
    } else {
      setStopVisible(false);
    }
  } catch {
    // Finished sessions only keep their JSONL log on disk; unknown ids have
    // neither. Only pop the log when it actually exists.
    try {
      const log = await fetch(`/api/sessions/${sessionId}/log`);
      if (log.ok) {
        window.open(`/api/sessions/${sessionId}/log`, "_blank");
        return;
      }
    } catch { /* ignore */ }
    $("feed").classList.add("hidden");
    $("statusLine").textContent = "That session is no longer active (and has no log).";
  }
}
