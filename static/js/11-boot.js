/* ------------------------------------------------------------- boot */
document.addEventListener("DOMContentLoaded", () => {
  $("taskForm").addEventListener("submit", onStart);
  $("queueBtn").addEventListener("click", onQueue);
  $("queueClear").addEventListener("click", onQueueClear);
  $("queuePrune").addEventListener("click", onQueuePrune);
  $("queuePause").addEventListener("click", toggleQueuePause);
  $("envSave").addEventListener("click", saveEnv);
  $("envDismissRestart").addEventListener("click", () => showRestartBanner(false));
  $("queueRetry").addEventListener("click", retryAllFailed);
  $("queueBatch").addEventListener("click", () => {
    $("batchForm").classList.toggle("hidden");
    if (!$("batchForm").classList.contains("hidden")) $("batchText").focus();
  });
  $("batchSubmit").addEventListener("click", submitBatch);
  $("batchCancel").addEventListener("click", () => {
    $("batchForm").classList.add("hidden");
    $("batchHint").textContent = "";
  });
  $("batchText").addEventListener("keydown", (e) => {
    if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) {
      e.preventDefault();
      submitBatch();
    }
  });
  $("stopBtn").addEventListener("click", onStopTask);
  $("apApprove").addEventListener("click", () => respond("approve"));
  $("apDeny").addEventListener("click", () => respond("deny"));
  $("apCancel").addEventListener("click", () => respond("cancel"));
  $("apSend").addEventListener("click", () => respond("reply"));
  $("apReply").addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); respond("reply"); }
  });
  $("apEdit").addEventListener("click", toggleEdit);
  $("loadEarlier").addEventListener("click", loadEarlier);
  $("themeBtn").addEventListener("click", toggleTheme);
  renderExamples();
  syncThemeBtn();
  $("saveChipBtn").addEventListener("click", saveChip);
  $("chipLabel").addEventListener("keydown", (e) => {
    if (e.key === "Enter") { e.preventDefault(); saveChip(); }
  });
  // Reveal "save as chip" once there's custom text worth keeping.
  $("taskInput").addEventListener("input", () => {
    const has = $("taskInput").value.trim().length >= 3;
    $("saveForm").classList.toggle("hidden", !has);
  });
  $("taskInput").addEventListener("input", coachCheck);
  $("taskInput").addEventListener("change", coachCheck);
  initHistoryUI();
  initReplayControls();
  initModelMgr();
  initProfileMgr();
  $("schedNew").addEventListener("click", () => showSchedForm(true));
  $("schedCancel").addEventListener("click", () => showSchedForm(false));
  $("schedCreate").addEventListener("click", createSchedule);
  $("schedCadence").addEventListener("change", onSchedCadenceChange);
  $("standingSave").addEventListener("click", saveStanding);
  $("standingClear").addEventListener("click", clearStanding);
  loadStanding();
  refreshSchedules();
  // Success-by-site card: load once on boot and on first History expand -
  // a toggle-driven fetch, not a poller; SSE covers the live event stream.
  $("statsBox").addEventListener("toggle", () => {
    if ($("statsBox").open && !statsLoaded) refreshStats();
  });
  refreshConfig();
  wireQuickSettings();
  wireGatePill();
  histResetAndLoad();
  loadAudit();
  refreshQueue();
  refreshPoolHealth();
  connectBus(); // the single live stream - no polling timers anywhere

  // Router boot: migrate the legacy /?session=<id> tray deep link to the
  // hash router, then render whichever view the URL asks for.
  const wanted = new URLSearchParams(location.search).get("session");
  if (wanted) {
    history.replaceState(null, "",
      location.pathname + "#/tasks?session=" + encodeURIComponent(wanted));
  }
  window.addEventListener("hashchange", renderRoute);
  renderRoute();
  updateQueueBadge();
  initPalette();
});

/* Pool-health strip: one header pill for the shared browser window -
   up/down, how many parallel slots are busy, and how long since the pool
   last had to recover something (relaunch, discard, browser loss). */
function _ago(seconds) {
  if (seconds < 60) return "just now";
  if (seconds < 3600) return `${Math.round(seconds / 60)}m ago`;
  if (seconds < 86400) return `${Math.round(seconds / 3600)}h ago`;
  return `${Math.round(seconds / 86400)}d ago`;
}

async function refreshPoolHealth() {
  const pill = $("poolPill");
  try {
    const h = await (await fetch("/api/pool/health")).json();
    const parts = [h.window_state === "up" ? "window up" : "window down"];
    if (h.window_state === "up" && h.max_slots > 1) {
      parts.push(`${h.active_slots}/${h.max_slots} slots`);
    }
    if (h.last_recovery) {
      parts.push(`last recovery ${_ago(h.last_recovery.ago_s)}`);
    }
    pill.textContent = parts.join(" · ");
    pill.className = "pill " + (h.health === "ok" ? "ok"
                                : h.health === "degraded" ? "warn" : "bad");
    const lines = [
      `Mode: ${h.mode} (one shared window)`,
      `Watchdog: ${h.watchdog ? "watching for external closes" : "off"}`,
    ];
    if (h.last_recovery) {
      lines.push(`Last recovery: ${h.last_recovery.kind} at ${h.last_recovery.ts}`);
    }
    pill.title = lines.join("\n");
  } catch {
    pill.textContent = "pool unreachable";
    pill.className = "pill bad";
  }
}

async function refreshConfig() {
  try {
    const cfg = await (await fetch("/api/config")).json();
    $("modelLabel").textContent = `${cfg.model} @ ${cfg.base_url}`;
    if (cfg.gate_mode) {
      state.gateMode = cfg.gate_mode;
      renderGatePill();
    }
    // Quick-settings popover values (single hydrate point; SSE config_changed
    // re-runs refreshConfig so every tab stays in sync).
    if (typeof cfg.result_validation === "boolean"
        || typeof cfg.use_vision === "boolean"
        || typeof cfg.desktop_control === "boolean"
        || cfg.max_steps) {
      state.qs.resultValidation = !!cfg.result_validation;
      state.qs.useVision = !!cfg.use_vision;
      state.qs.desktopControl = !!cfg.desktop_control;
      state.qs.maxSteps = cfg.max_steps;
      renderQuickSettings();
    }
    const ppill = $("profilePill");
    if (cfg.persistent_profile) {
      ppill.textContent = "persistent profile";
      ppill.className = "pill warn";
      ppill.title = "Logins/cookies persist between sessions (BROWSER_PROFILE_DIR is set). See the Security note in the Safety panel.";
      $("profileNote").classList.remove("hidden");
    }
    const dpill = $("desktopPill");
    if (cfg.desktop_control) {
      dpill.textContent = "desktop control";
      dpill.className = "pill warn";
      dpill.title = "Desktop actions enabled (DESKTOP_CONTROL=true). Every desktop action pauses for your approval.";
      $("desktopNote").classList.remove("hidden");
    }
    const o = await (await fetch("/api/ollama/status")).json();
    const pill = $("modelPill");
    if (o.ok) {
      pill.textContent = `ollama: ${o.models.length} models`;
      pill.className = "pill ok";
      pill.title = o.models.join("\n");
    } else {
      pill.textContent = "ollama offline";
      pill.className = "pill bad";
      pill.title = o.error || "";
    }
  } catch {
    $("modelPill").textContent = "server error";
    $("modelPill").className = "pill bad";
  }
}
