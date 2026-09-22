/* ---------------------------------------------------- global event stream */
/* ONE EventSource for the whole page. Lifecycle facts (queue advanced, pool
   recovered, sessions started/finished) arrive here and are routed to the
   panels - the old three setInterval pollers are gone, so idle tabs no
   longer hammer the server every few seconds. The per-session feed keeps its
   own richer stream; this bus is everything session-agnostic. */
function routeEvent(ev) {
  const data = ev;
  state.busSeq = Math.max(state.busSeq, data.seq || 0);
  switch (data.kind) {
    case "session_created":
      scheduleHistoryRefresh();
      break;
    case "session_status":
      if (data.session_id === state.sessionId && data.seq === undefined) {
        // cursor reconciliation lives on the per-session stream; bus events
        // never render into the feed directly.
      }
      scheduleHistoryRefresh();
      if (["done", "error", "cancelled", "stopped"].includes(data.status)) {
        refreshConfig(); // a finished run frees the browser: refresh the pill
      }
      break;
    case "session_event":
      if (data.event_kind === "approval_request" || data.event_kind === "question") {
        // A run somewhere needs a human. Nudge the tab title so the request
        // is visible even when this tab is in the background.
        document.title = "⏳ LazyPCUser — needs your approval";
        toast(
          data.event_kind === "question" ? "The agent has a question" : "Approval needed",
          data.event_kind === "question"
            ? "Click to answer."
            : "The agent wants to " + (data.action || "act") + " - click to review.",
          "warn",
          () => routeTo("tasks", { session: data.session_id }));
      }
      break;
    case "approval_resolved":
      document.title = "LazyPCUser";
      break;
    case "queue_changed":
      onQueueChanged(data);
      updateQueueBadge();
      break;
    case "pool_changed":
      schedulePoolRefresh();
      renderPoolEvents();
      if (data.event_kind && data.event_kind !== "session_claimed"
          && data.event_kind !== "session_released") {
        toast("Shared browser recovered",
              data.event_kind + " - the pool handled it.",
              "warn", () => routeTo("history"));
      }
      break;
    case "history_changed":
      scheduleHistoryRefresh();
      loadAudit();
      break;
    case "downloads_changed":
      if (typeof refreshDownloads === "function") refreshDownloads();
      if (data.action === "created" && data.file) {
        toast("Agent wrote a file", data.file, "",
              () => routeTo("tasks", { downloads: "1" }));
      }
      break;
    case "profile_changed":
      loadProfileMgr();
      break;
    case "ollama_changed":
      onOllamaChanged(data);
      break;
    case "gate_changed":
      // Single source of truth: the pill renders state.gateMode, and the
      // server's ack/broadcast is the only thing that sets it (12-gate-mode.js).
      if (data.gate_mode && data.gate_mode !== state.gateMode) {
        state.gateMode = data.gate_mode;
        renderGatePill();
        toast("Gate mode: " + data.gate_mode,
              data.gate_mode === "auto"
                ? "Routine actions now run free - dangerous ones still ask."
                : "Every mutating action asks for approval again.");
      }
      break;
    case "schedule_changed":
      // Debounced: a tick can fire several schedules in one wake-up.
      clearTimeout(routeEvent._schedT);
      routeEvent._schedT = setTimeout(refreshSchedules, 400);
      break;
    case "instructions_changed":
      loadStanding(); // another tab edited them - keep this one in sync
      break;
    case "config_changed":
      // Quick settings (27-quick-settings.js) persisted + live-applied
      // somewhere: re-hydrate this tab's controls from /api/config.
      refreshConfig();
      break;
    default:
      break; // unknown kinds are ignorable by older frontends by design
  }
}

function connectBus() {
  const gen = ++state.busGeneration;
  if (state.bus) state.bus.close();
  const es = new EventSource(`/api/events?since_seq=${state.busSeq}`);
  state.bus = es;
  es.onmessage = (m) => {
    if (gen !== state.busGeneration) return; // stale stream from a reconnect
    let data;
    try { data = JSON.parse(m.data); } catch { return; }
    routeEvent(data);
  };
  // EventSource auto-reconnects and re-issues this same URL, so since_seq
  // replays exactly what we missed while the socket was down.
  es.onerror = () => { /* keep the stream; EventSource retries with backoff */ };
}
