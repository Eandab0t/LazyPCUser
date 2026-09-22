/* ------------------------------------------- profile manager (Phase 5) --- */
const pf = { configured: false, exists: false, path: "" };

async function loadProfileMgr() {
  let d;
  try {
    d = await (await fetch("/api/profile")).json();
  } catch {
    setPfStatus("bad", "Could not reach the LazyPCUser server.");
    return;
  }
  pf.configured = !!d.configured;
  pf.exists = !!d.exists;
  pf.path = d.env_value || "";
  const input = $("pfPathInput");
  if (pf.path && !input.value) input.value = pf.path;
  if (!pf.configured) {
    setPfStatus("", "No persistent profile yet — every task starts from a fresh, signed-out browser.");
  } else if (!pf.exists) {
    setPfStatus("warn", `Profile folder is set to ${pf.path} but does not exist yet — it is created on the next browser start.`);
  } else {
    setPfStatus("ok", `Persistent profile: ${pf.path} (browser is ${d.pool_running ? "up" : "down"}${d.pool_busy ? ", task running" : ""}).`);
  }
  if (pf.configured) {
    $("pfCreateBtn").textContent = "Update path";
  }
}

function setPfStatus(cls, text) {
  const el = $("pfStatus");
  if (!el) return;
  el.textContent = text;
  el.className = "mm-status " + cls;
}

function pfNote(text, cls) {
  const el = $("pfNote");
  if (!el) return;
  el.textContent = text || "";
  el.className = "mm-status " + (cls || "");
}

async function profilePost(action, body) {
  let r, d;
  try {
    r = await fetch(`/api/profile/${action}`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body || {}),
    });
    d = await r.json().catch(() => ({}));
  } catch (e) {
    pfNote(String(e), "bad");
    return null;
  }
  if (!r.ok) {
    pfNote(d.detail || r.statusText, "bad");
    return null;
  }
  return d;
}

async function pfCreate() {
  const path = $("pfPathInput").value.trim();
  if (!path) { pfNote("Type a folder path first.", "warn"); return; }
  const d = await profilePost("create", { path });
  if (!d) return;
  pfNote(`Saved — profile folder is ${d.path}. Backup: ${d.backup || "none"}. Restart the app to use it.`, "ok");
  showRestartBanner(true);
  loadProfileMgr();
}

async function pfOpen() {
  const d = await profilePost("open");
  if (!d) return;
  pfNote(d.pool_stopped ? "Shared browser stopped; the profile folder is open in Explorer."
                        : "Profile folder is open in Explorer.", "ok");
  loadProfileMgr();
}

async function pfStop() {
  const d = await profilePost("stop");
  if (!d) return;
  pfNote(d.stopped ? "Shared browser stopped — the profile folder is free again."
                   : "Shared browser was already down.", "ok");
  loadProfileMgr();
}

async function pfWipe() {
  const btn = $("pfWipeBtn");
  if (!btn.classList.contains("arm")) {
    btn.classList.add("arm"); // second click confirms - an armed state survives reloads
    pfNote("This permanently deletes every login, cookie, and saved session in the profile folder. Click again to confirm.", "warn");
    setTimeout(() => btn.classList.remove("arm"), 8000);
    return;
  }
  btn.classList.remove("arm");
  const d = await profilePost("wipe");
  if (!d) return;
  if (d.deleted) {
    pfNote(`Profile data deleted (${d.deleted}); .env no longer points at it. Backup: ${d.backup || "none"}. Restart to apply.`, "ok");
    showRestartBanner(true);
  } else {
    pfNote("Profile folder was already gone; .env no longer points at it. Restart to apply.", "ok");
    showRestartBanner(true);
  }
  loadProfileMgr();
}

function initProfileMgr() {
  $("pfCreateBtn").addEventListener("click", pfCreate);
  $("pfOpenBtn").addEventListener("click", pfOpen);
  $("pfStopBtn").addEventListener("click", pfStop);
  $("pfWipeBtn").addEventListener("click", pfWipe);
  $("pfPathInput").addEventListener("keydown", (e) => {
    if (e.key === "Enter") { e.preventDefault(); pfCreate(); }
  });
}
