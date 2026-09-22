/* ------------------------------------------------------ feed DOM helpers */
/* The live feed is capped: rows beyond FEED_CAP are trimmed from the top so a
   thousands-of-steps run can't grow the DOM (and the tab's memory) forever.
   A notice row marks the trim point; older events stay in the session log. */
let _feedTrimmed = false;

function _appendFeed(row) {
  const feed = $("feed");
  feed.appendChild(row);
  while (feed.children.length > FEED_CAP) {
    feed.removeChild(feed.firstChild);
    if (!_feedTrimmed) {
      _feedTrimmed = true;
      const note = document.createElement("div");
      note.className = "ev";
      note.innerHTML = '<span class="t"></span><div class="body">⋯ older events trimmed — use “Load earlier” or the raw log for the full history</div>';
      feed.insertBefore(note, feed.firstChild);
    }
  }
  feed.scrollTop = feed.scrollHeight;
}

/* Generic row builder for paged-back history: no side effects (no statusLine
   writes, no approval re-shows) - those belong to live rendering only. */
function _buildRowSimple(ev) {
  const row = document.createElement("div");
  row.className = "ev " + (ev.kind || "");
  const time = (ev.ts || "").replace("T", " ").slice(11, 19) || "--:--:--";
  let text = ev.kind;
  if (ev.kind === "step") text = `— step ${ev.n} —`;
  else if (ev.kind === "done") text = `✔ ${ev.result || "Finished."}`;
  else if (ev.kind === "error") text = `Error: ${ev.error}`;
  else if (ev.kind === "action") text = `wants to ${ev.action} — approval requested`;
  else if (ev.kind === "action_result") text = `${ev.action} ok (${ev.seconds}s)`;
  else if (ev.kind === "action_error") text = `${ev.action} failed: ${ev.error}`;
  else if (ev.kind === "denied") text = `✖ ${ev.action} denied`;
  else if (ev.kind === "validation_failed") text = `⚖️ validator flagged the done claim (${ev.reason || "unclear"}) — agent continues`;
  else if (ev.kind === "cancelled") text = `Cancelled: ${ev.comment || ""}`;
  else if (ev.kind === "question") text = `❓ Agent asks: ${ev.question || ""}`;
  else if (ev.kind === "question_loop") text = `🔁 watchdog: the agent repeated the same question (${ev.repeats || "?"} asks) - steered back on track`;
  else if (ev.kind === "pool_event") text = `🛟 pool: ${ev.event || ""}`;
  else text = JSON.stringify(ev).slice(0, 160);
  row.innerHTML = `<span class="t">${esc(time)}</span><div class="body">${esc(text)}</div>`;
  return row;
}

/* Page back through an older session's events ("load earlier" button). */
async function loadEarlier() {
  const id = state.sessionId;
  if (!id || !state.hasMore || state.loadingEarlier) return;
  state.loadingEarlier = true;
  const btn = $("loadEarlier");
  btn.disabled = true;
  try {
    const snap = await (await fetch(
      `/api/sessions/${id}?limit=${FEED_CAP}&before=${state.firstSeq}`)).json();
    const evs = snap.events || [];
    if (evs.length) {
      const feed = $("feed");
      const beforeHeight = feed.scrollHeight;
      const atBottom = feed.scrollTop + feed.clientHeight >= feed.scrollHeight - 4;
      for (let i = evs.length - 1; i >= 0; i--) {
        feed.insertBefore(_buildRowSimple(evs[i]), feed.firstChild);
      }
      if (!atBottom) feed.scrollTop += feed.scrollHeight - beforeHeight;
      state.firstSeq = evs[0].seq;
    }
    state.hasMore = !!snap.has_more;
    $("loadEarlier").classList.toggle("hidden", !snap.has_more);
  } catch {
    $("statusLine").textContent = "Could not load earlier events.";
  } finally {
    state.loadingEarlier = false;
    btn.disabled = false;
  }
}
