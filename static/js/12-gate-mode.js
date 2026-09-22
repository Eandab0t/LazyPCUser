/* ------------------------------------------------- approval gate mode pill */
/* supervised = every mutating action asks (the default). auto = MEDIUM-risk
   actions (clicks, typing, form fills) run free; HIGH risk, passwords/cards,
   desktop control, done, and untrusted domains still always ask. Clicking the
   pill toggles live - the server persists to .env and broadcasts gate_changed
   so every open tab flips together. One-way data flow: the pill renders
   state.gateMode; only setGateMode() changes it (and only on server ack). */

function renderGatePill() {
  const pill = $("gatePill");
  if (!pill) return;
  pill.classList.remove("hidden");
  const auto = state.gateMode === "auto";
  pill.textContent = auto ? "auto" : "supervised";
  pill.className = "pill " + (auto ? "warn" : "ok");
  pill.title = auto
    ? "Gate mode: AUTO - routine clicks/typing run free. Dangerous actions (passwords, payments, desktop, done) still ask. Click to switch back to supervised."
    : "Gate mode: SUPERVISED - every mutating action asks first. Click to let routine actions run free (dangerous ones still ask).";
}

async function setGateMode(mode) {
  try {
    const res = await fetch("/api/gate_mode", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ mode }),
    });
    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      throw new Error(err.detail || `HTTP ${res.status}`);
    }
    const data = await res.json();
    state.gateMode = data.gate_mode;
    renderGatePill();
  } catch (e) {
    toast("Gate mode unchanged", String(e.message || e), "warn");
  }
}

async function toggleGateMode() {
  await setGateMode(state.gateMode === "auto" ? "supervised" : "auto");
}

function wireGatePill() {
  const pill = $("gatePill");
  if (!pill) return;
  pill.addEventListener("click", toggleGateMode);
  renderGatePill();
}
