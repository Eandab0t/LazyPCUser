/* --------------------------------------------- model manager (Ollama) --- */
const mm = { models: [], active: null, ok: null, loaded: false,
             vision: [], useVision: false, desktopVision: "" };

async function loadModelMgr() {
  let data;
  try {
    data = await (await fetch("/api/ollama/status")).json();
  } catch {
    setMmStatus("bad", "Could not reach the LazyPCUser server.");
    return;
  }
  mm.models = data.models || [];
  mm.active = data.active || null;
  mm.ok = !!data.ok;
  mm.vision = data.vision_models || [];
  mm.useVision = !!data.use_vision;
  mm.desktopVision = data.desktop_vision_model || "";
  mm.loaded = true;
  renderVisionHint();
  if (!mm.ok) {
    setMmStatus("bad", `Ollama is not reachable (${data.root || ""}) — is it running? (\`ollama serve\`)`);
    $("mmList").innerHTML = "";
    return;
  }
  setMmStatus("ok", `Ollama is up — ${mm.models.length} model${mm.models.length === 1 ? "" : "s"} pulled.`);
  renderModelList();
}

function setMmStatus(cls, text) {
  const el = $("mmStatus");
  if (!el) return;
  el.textContent = text;
  el.className = "mm-status " + cls;
}

function renderModelList() {
  const list = $("mmList");
  list.innerHTML = "";
  if (!mm.models.length) {
    list.innerHTML = '<div class="empty">No models pulled yet — pull one below (e.g. qwen2.5:7b).</div>';
    return;
  }
  for (const name of mm.models) {
    const row = document.createElement("div");
    row.className = "mm-row";
    const nm = document.createElement("span");
    nm.className = "mm-name";
    nm.textContent = name;
    row.appendChild(nm);
    if (mm.vision.includes(name)) {
      const chip = document.createElement("span");
      chip.className = "mm-vision-chip";
      chip.textContent = "vision";
      chip.title = "This model looks vision-capable (it can read screenshots)";
      row.appendChild(chip);
    }
    if (name === mm.active) {
      const chip = document.createElement("span");
      chip.className = "mm-active-chip";
      chip.textContent = "active";
      row.appendChild(chip);
    } else {
      const btn = document.createElement("button");
      btn.className = "ghost";
      btn.textContent = "Use";
      btn.title = `Make ${name} the model the agent uses`;
      btn.addEventListener("click", () => pickModel(name));
      row.appendChild(btn);
    }
    if (mm.vision.includes(name)) {
      const cv = document.createElement("button");
      cv.className = "ghost";
      const cvOn = mm.useVision && mm.active === name;
      cv.textContent = cvOn ? "✓ page vision" : "page vision";
      cv.title = cvOn
        ? "USE_VISION is on and this model is active — click to turn it off"
        : "Turn on USE_VISION: send page screenshots to the model (screenshots go to the ACTIVE model)";
      cv.addEventListener("click", () => setVision(name, "agent", !cvOn));
      row.appendChild(cv);
      const dv = document.createElement("button");
      dv.className = "ghost";
      const dvOn = mm.desktopVision === name;
      dv.textContent = dvOn ? "✓ desktop vision" : "desktop vision";
      dv.title = dvOn
        ? "This model describes desktop screenshots — click to unset"
        : "Use this model as the small vision model that describes desktop screenshots";
      dv.addEventListener("click", () => setVision(name, "desktop", !dvOn));
      row.appendChild(dv);
    }
    list.appendChild(row);
  }
}

function renderVisionHint() {
  const hint = $("mmVisionHint");
  if (!hint) return;
  const v = mm.vision || [];
  const parts = [];
  if (!mm.useVision) {
    const cand = v[0];
    if (cand) {
      parts.push(`“${cand}” can read screenshots — `);
      const b = document.createElement("button");
      b.className = "ghost";
      b.textContent = `turn on page vision with ${cand}`;
      if (cand !== mm.active) {
        b.title = "This also switches the active model, so the screenshots have somewhere to go";
      }
      b.addEventListener("click", () => setVision(cand, "agent", true));
      parts.push(b);
    }
  }
  if (v.length && !mm.desktopVision) {
    const dv = v.find((m) => m !== mm.active) || v[0];
    if (dv) {
      if (parts.length) parts.push(" · ");
      parts.push(`use “${dv}” for desktop screenshots? `);
      const b = document.createElement("button");
      b.className = "ghost";
      b.textContent = "set desktop vision";
      b.addEventListener("click", () => setVision(dv, "desktop", true));
      parts.push(b);
    }
  }
  hint.innerHTML = "";
  if (!parts.length) { hint.classList.add("hidden"); return; }
  hint.classList.remove("hidden");
  for (const p of parts) {
    if (typeof p === "string") hint.appendChild(document.createTextNode(p));
    else hint.appendChild(p);
  }
}

async function setVision(name, role, enabled) {
  try {
    const r = await fetch("/api/ollama/vision", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ model: name, role, enabled }),
    });
    const d = await r.json();
    if (!r.ok) {
      toast("Could not update vision", d.detail || r.statusText, "bad");
      return;
    }
    if (role === "agent") {
      // The screenshots go to the active model: switching USE_VISION on for a
      // non-active model would be a no-op, so pick it as the active one too.
      if (enabled && mm.active !== name) {
        await pickModel(name);
      }
      mm.useVision = enabled;
      toast("Page vision " + (enabled ? "on" : "off"),
            enabled ? `Screenshots go to ${name}.`
                    : "The agent no longer sends screenshots.", "ok");
    } else {
      mm.desktopVision = enabled ? name : "";
      toast("Desktop vision " + (enabled ? "set" : "cleared"),
            enabled ? `${name} describes desktop screenshots.`
                    : "No desktop vision model.", "ok");
    }
    renderModelList();
    renderVisionHint();
    refreshConfig();
  } catch (e) {
    toast("Could not update vision", String(e), "bad");
  }
}

async function pickModel(name) {
  try {
    const r = await fetch("/api/ollama/pick", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ model: name }),
    });
    const d = await r.json();
    if (!r.ok) {
      toast("Could not switch model", d.detail || r.statusText, "bad");
      return;
    }
    mm.active = name;
    renderModelList();
    setMmStatus("ok", `Active model is now ${name} — applied live, no restart needed.`);
    toast("Model switched", `${name} runs from the next task.`, "ok");
    refreshConfig();
  } catch (e) {
    toast("Could not switch model", String(e), "bad");
  }
}

async function pullModel() {
  const input = $("mmPullInput");
  const name = (input.value || "").trim();
  if (!name) {
    setMmStatus("bad", "Type a model name to pull, e.g. qwen2.5:7b.");
    return;
  }
  try {
    const r = await fetch("/api/ollama/pull", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ model: name }),
    });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) {
      toast("Could not start pull", d.detail || r.statusText, "bad");
      return;
    }
    $("mmProgress").classList.remove("hidden");
    $("mmBarFill").style.width = "0%";
    $("mmProgressText").textContent = `starting ${name}…`;
    // Progress arrives as ollama_changed events on the global bus.
  } catch (e) {
    toast("Could not start pull", String(e), "bad");
  }
}

function onOllamaChanged(data) {
  if (data.action === "pulling") {
    $("mmProgress").classList.remove("hidden");
    if (typeof data.pct === "number") {
      $("mmBarFill").style.width = data.pct + "%";
      $("mmProgressText").textContent =
        `pulling ${data.model} — ${data.pct}%${data.status ? " · " + data.status : ""}`;
    } else if (data.status) {
      $("mmProgressText").textContent = `pulling ${data.model} — ${data.status}`;
    }
  } else if (data.action === "success") {
    $("mmBarFill").style.width = "100%";
    $("mmProgressText").textContent = `${data.model} pulled ✓`;
    setTimeout(() => $("mmProgress").classList.add("hidden"), 4000);
    loadModelMgr(); // refresh the list; the new model appears with a Use button
    toast("Model pulled", `${data.model} is ready — press Use to switch.`, "ok");
  } else if (data.action === "error") {
    $("mmProgress").classList.add("hidden");
    toast("Model pull failed", data.error || "unknown error", "bad");
  } else if (data.action === "vision") {
    loadModelMgr(); // another tab (or the palette) changed a vision setting
  }
}

function initModelMgr() {
  $("mmPullBtn").addEventListener("click", pullModel);
  $("mmPullInput").addEventListener("keydown", (e) => {
    if (e.key === "Enter") { e.preventDefault(); pullModel(); }
  });
}


function fillSettings() {
  Promise.all([
    fetch("/api/config").then((r) => r.json()),
    fetch("/api/health").then((r) => r.json()).catch(() => ({})),
  ]).then(([cfg, health]) => {
    const tbody = $("settingsTable").querySelector("tbody");
    tbody.innerHTML = "";
    const rows = [
      ["Model", cfg.model || "(default)"],
      ["Ollama URL", cfg.base_url || "-"],
      ["Gate mode", cfg.gate_mode === "auto"
        ? "auto (routine actions run free; dangerous ones still ask)"
        : "supervised (every mutating action asks)"],
      ["Max steps per task", String(cfg.max_steps ?? "-")],
      ["Parallel tabs", String(cfg.parallel_tabs ?? 1)],
      ["Persistent profile", cfg.persistent_profile ? "ON (logins survive restarts)" : "off"],
      ["Desktop control", cfg.desktop_control ? "ON (every action gated)" : "off"],
      ["Headed window", cfg.headless ? "headless" : "headed"],
      ["Vision (screenshots to the model)", cfg.use_vision ? "on" : "off"],
      ["Trusted domains", (cfg.trusted_domains || []).join(", ") || "-"],
      ["Version", (health && health.version) || "-"],
    ];
    for (const [k, v] of rows) {
      const tr = document.createElement("tr");
      const td1 = document.createElement("td");
      td1.className = "k";
      td1.textContent = k;
      const td2 = document.createElement("td");
      td2.textContent = v;
      tr.append(td1, td2);
      tbody.appendChild(tr);
    }
  }).catch(() => {});
}
