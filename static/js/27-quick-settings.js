/* ------------------------------------------------------ quick settings -- */
/* One-click versions of the most-edited .env keys, right in the header:
   result validation, page vision, desktop control, and the per-task step
   cap. Same mechanics as the gate-mode pill (12-gate-mode.js): the POST
   persists to .env (backup first), live-applies via os.environ +
   invalidate_settings(), and broadcasts config_changed - which is the only
   thing that flips state.qs (one-way data flow, every tab stays in sync).
   One way it differs from the pill: the values ride on /api/config too, so
   refreshConfig() is the single hydrate point and the SSE handler just
   refreshes. Vision enablement is server-guarded: 409 when the active
   model cannot read screenshots. */
function renderQuickSettings() {
  const qs = state.qs;
  const v = $("qsValidation"), vis = $("qsVision"), d = $("qsDesktop"),
        s = $("qsMaxSteps");
  if (!v || !vis || !d || !s) return;
  v.checked = qs.resultValidation;
  vis.checked = qs.useVision;
  d.checked = qs.desktopControl;
  s.value = String(qs.maxSteps);
}

function setQuickStatus(text, isErr) {
  const el = $("qsStatus");
  if (!el) return;
  el.textContent = text || "";
  el.classList.toggle("err", !!isErr);
}

function setQuickBusy(busy) {
  state.qs.busy = busy;
  for (const id of ["qsValidation", "qsVision", "qsDesktop", "qsStepsApply"]) {
    const el = $(id);
    if (el) el.disabled = busy;
  }
}

async function applyQuickSettings(partial) {
  if (state.qs.busy) return;
  setQuickBusy(true);
  setQuickStatus("Saving…");
  try {
    const res = await fetch("/api/quick_settings", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(partial),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      throw new Error(data.detail || `HTTP ${res.status}`);
    }
    // The server ack is authoritative: adopt its payload (every tab renders
    // the same values, and config_changed only nudges a refresh).
    Object.assign(state.qs, {
      resultValidation: !!data.result_validation,
      useVision: !!data.use_vision,
      desktopControl: !!data.desktop_control,
      maxSteps: data.max_steps,
    });
    renderQuickSettings();
    setQuickStatus(data.changed && data.changed.length
      ? "Saved to .env (backup made first) — applied now."
      : "No changes to save.");
  } catch (e) {
    renderQuickSettings(); // snap the controls back to the real values
    setQuickStatus(String(e.message || e), true);
    toast("Quick settings", String(e.message || e), "warn");
  } finally {
    setQuickBusy(false);
  }
}

function toggleQuickSetting(key, checkboxId) {
  const box = $(checkboxId);
  if (!box) return;
  applyQuickSettings({ [key]: box.checked });
}

function toggleQuickPanel(force) {
  const pop = $("quickSettings");
  if (!pop) return;
  const show = force != null ? force : pop.classList.contains("hidden");
  pop.classList.toggle("hidden", !show);
  $("quickSettingsBtn").setAttribute("aria-expanded", String(show));
  if (show) renderQuickSettings();
}

function wireQuickSettings() {
  const btn = $("quickSettingsBtn");
  const pop = $("quickSettings");
  if (!btn || !pop) return;
  btn.addEventListener("click", (e) => {
    e.stopPropagation();
    toggleQuickPanel();
  });
  // Click-outside closes (button excluded via stopPropagation above); a click
  // inside the panel must not close it, so only outside-hits fall through.
  document.addEventListener("click", (e) => {
    if (!pop.classList.contains("hidden")
        && !pop.contains(e.target) && e.target !== btn
        && !btn.contains(e.target)) {
      toggleQuickPanel(false);
    }
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && !pop.classList.contains("hidden")) {
      toggleQuickPanel(false);
    }
  });
  $("qsValidation").addEventListener("change",
    () => toggleQuickSetting("result_validation", "qsValidation"));
  $("qsVision").addEventListener("change",
    () => toggleQuickSetting("use_vision", "qsVision"));
  $("qsDesktop").addEventListener("change",
    () => toggleQuickSetting("desktop_control", "qsDesktop"));
  const apply = () => {
    const n = Number($("qsMaxSteps").value);
    if (!Number.isInteger(n) || n < 1 || n > 500) {
      setQuickStatus("Steps must be a whole number between 1 and 500.", true);
      renderQuickSettings();
      return;
    }
    applyQuickSettings({ max_steps: n });
  };
  $("qsStepsApply").addEventListener("click", apply);
  $("qsMaxSteps").addEventListener("keydown", (e) => {
    if (e.key === "Enter") { e.preventDefault(); apply(); }
  });
}
