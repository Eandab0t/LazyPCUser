/* ------------------------------------------------ boot-time assertions -- */
/* Loads LAST (sorted after every other section). The bundle is one scope, so
   `node --check` on the concatenation catches syntax but NOT a section that
   renames or drops a function another section calls - that only surfaces as
   a mid-session ReferenceError. These typeof probes pin the cross-section
   contract the moment the page loads instead. Add a symbol here whenever a
   new cross-section function appears. */
(function () {
  const required = {
    connectBus: "04-global-event-stream",
    routeEvent: "04-global-event-stream",
    routeTo: "06-app-shell-phase-3",
    toggleTheme: "22-misc",
    refreshQueue: "16-queue",
    retryAllFailed: "16-queue",
    onQueuePrune: "16-queue",
    histResetAndLoad: "12-history-phase-2",
    toggleGateMode: "12-gate-mode",
    renderProgress: "26-progress",
    clearProgress: "26-progress",
    renderQuickSettings: "27-quick-settings",
    wireQuickSettings: "27-quick-settings",
    showSchedForm: "24-schedules",
    createSchedule: "24-schedules",
    loadStanding: "24-schedules",
    saveStanding: "24-schedules",
    refreshSchedules: "24-schedules",
    refreshStats: "25-stats",
  };
  const missing = Object.keys(required).filter((fn) => typeof window[fn] !== "function");
  if (missing.length) {
    console.error("[lazy] missing cross-section functions:", missing.join(", "));
    // DOMContentLoaded so boot()/toast have a body to talk to.
    document.addEventListener("DOMContentLoaded", () => {
      try {
        toast("UI failed to load fully",
          "Missing: " + missing.join(", ") + " - reload or check the server console.",
          "error");
      } catch (_e) { /* toast itself missing - console already said it */ }
    });
  }
})();
