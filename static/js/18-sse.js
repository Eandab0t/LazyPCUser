/* ----------------------------------------------------------------- sse */
function connectEvents() {
  const gen = ++state.esGeneration;
  if (state.es) state.es.close();
  const es = new EventSource(`/api/sessions/${state.sessionId}/events?after=${state.cursor}`);
  state.es = es;
  es.onmessage = (ev) => {
    if (gen !== state.esGeneration) return; // stale stream from an old session
    let data;
    try { data = JSON.parse(ev.data); } catch { return; }
    state.cursor = data.seq + 1;
    renderEvent(data);
  };
  es.addEventListener("end", () => {
    if (gen !== state.esGeneration) return;
    es.close();
    onRunEnded();
  });
  // The old UI closed the stream on any error and sat there silently - a
  // laptop sleep, a server hiccup, or a finished-and-forgotten session meant
  // the feed quietly died mid-task. Reconnect with backoff instead; the
  // server resumes the event log from our cursor (or tells us it is over).
  es.onerror = () => {
    if (gen !== state.esGeneration) return;
    es.close();
    if (state.es === es) state.es = null;
    scheduleReconnect(gen);
  };
}

function scheduleReconnect(gen) {
  if (gen !== state.esGeneration) return;
  if (!state.sessionId) return;
  setTimeout(async () => {
    if (gen !== state.esGeneration || !state.sessionId) return;
    try {
      // Resync from the server's snapshot: replays anything we missed while
      // disconnected and re-shows the approval card if one is pending.
      const snap = await (await fetch(`/api/sessions/${state.sessionId}`)).json();
      if (gen !== state.esGeneration) return;
      replaySnapshot(snap);
    } catch {
      // server still down - try again shortly
      setTimeout(() => scheduleReconnect(gen), 2000);
    }
  }, 1000);
}

function replaySnapshot(snap) {
  // Idempotent-ish replay: clear the feed and re-render from seq 0 so a
  // reconnect can never duplicate or skip events. The server already capped
  // the payload (limit=200 on this fetch), so a huge run can't stall the
  // reconnect either.
  $("feed").innerHTML = "";
  state.cursor = 0;
  state.approvalId = null;
  _feedTrimmed = false;
  state.firstSeq = snap.first_seq || 0;
  state.hasMore = !!snap.has_more;
  $("loadEarlier").classList.toggle("hidden", !snap.has_more);
  $("approvalCard").classList.add("hidden");
  for (const ev of snap.events || []) { renderEvent({ ...ev }); state.cursor = ev.seq + 1; }
  $("statusLine").textContent = `Status: ${snap.status}`;
  if (snap.approval) {
    // Re-show the pending card exactly as the backend describes it.
    showApproval({
      approval_id: snap.approval.approval_id,
      kind: snap.approval.kind,
      action: snap.approval.action,
      params: snap.approval.kind === "question"
        ? { question: snap.approval.params && snap.approval.params.question }
        : snap.approval.params,
      risk: snap.approval.risk,
      reasons: snap.approval.reasons,
    });
  }
  if (["done", "error", "cancelled", "stopped"].includes(snap.status)) {
    onRunEnded();
  } else {
    connectEvents();
  }
}

async function onRunEnded() {
  setStopVisible(false);
  clearProgress();
  $("statusLine").textContent = "Session ended.";
  $("startBtn").disabled = false;
  hideApproval();
  histResetAndLoad();
  // Queue auto-advance: driven by queue_changed bus events via refreshQueue()
  // + maybeFollowNext(), so a just-queued item without a session_id yet is
  // followed as soon as the worker starts it (not silently skipped).
  state.autoFollowAfterEnd = true;
  state.followAttempts = 0;
  await refreshQueue();
}
