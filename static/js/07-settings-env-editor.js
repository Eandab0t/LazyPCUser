/* ------------------------------------------------ settings .env editor --- */
const envState = { groups: [], unknown: [], dirty: false };

let envLoadSeq = 0; // newer loads supersede older ones' renders
async function loadEnvForm() {
  const my = ++envLoadSeq;
  let data, diffs;
  try {
    data = await (await fetch("/api/env")).json();
    diffs = (await (await fetch("/api/env/diff")).json()).diffs || [];
  } catch (e) {
    toast("Settings", "Could not load .env form: " + e, "warn");
    return;
  }
  if (my !== envLoadSeq) return; // a newer load exists; don't clobber the form
  envState.groups = data.groups || [];
  envState.unknown = data.unknown_keys || [];
  renderEnvForm();
  renderEnvDiffs(diffs);
}

function renderEnvForm() {
  const form = $("envForm");
  if (!form) return;
  form.innerHTML = "";
  for (const g of envState.groups) {
    const det = document.createElement("details");
    det.className = "env-group";
    det.id = "envgroup-" + g.id;
    const sum = document.createElement("summary");
    sum.textContent = g.label;
    det.appendChild(sum);
    const body = document.createElement("div");
    for (const k of g.keys) {
      body.appendChild(buildEnvKey(k));
    }
    det.appendChild(body);
    form.appendChild(det);
  }
  const unk = document.getElementById("envUnknown");
  if (unk) {
    unk.textContent = envState.unknown.length
      ? "Not editable here: " + envState.unknown.join(", ")
      : "None - every key in .env is editable here.";
  }
  envState.dirty = false;
  setEnvStatus("");
}

function buildEnvKey(k) {
  const wrap = document.createElement("div");
  wrap.className = "env-key";
  wrap.dataset.key = k.key;
  const err = document.createElement("div");
  err.className = "env-err";
  err.style.display = "none";
  if (k.kind === "bool") {
    const row = document.createElement("div");
    row.className = "env-switch-row";
    const lab = document.createElement("label");
    lab.className = "env-switch";
    const box = document.createElement("input");
    box.type = "checkbox";
    box.dataset.key = k.key;
    box.checked = ["1", "true", "yes", "on"].includes(String(k.value).trim().toLowerCase());
    box.addEventListener("change", markEnvDirty);
    lab.append(box, document.createTextNode(" " + k.key));
    const def = document.createElement("span");
    def.className = "env-def";
    def.textContent = "(default: " + (k.default ? "true" : "false") + ")"
      + (k.in_file ? "" : " - not in .env yet");
    row.append(lab, def);
    if (k.risky) row.appendChild(makeRiskyChip());
    wrap.append(row);
    wrap.appendChild(helpDiv(k.help));
    wrap.appendChild(err);
    return wrap;
  }
  const row = document.createElement("div");
  row.className = "env-key-row";
  const lab = document.createElement("label");
  lab.textContent = k.key;
  lab.htmlFor = "envkey-" + k.key;
  const input = document.createElement("input");
  input.type = "text";
  input.id = "envkey-" + k.key;
  input.value = k.value;
  input.autocomplete = "off";
  input.spellcheck = false;
  input.addEventListener("input", markEnvDirty);
  const def = document.createElement("span");
  def.className = "env-def";
  def.textContent = (k.in_file ? "" : "not in .env yet - ")
    + "default: " + (k.default === "" ? "(empty)" : k.default);
  row.append(lab, input, def);
  if (k.risky) row.appendChild(makeRiskyChip());
  wrap.append(row);
  wrap.appendChild(helpDiv(k.help));
  wrap.appendChild(err);
  return wrap;
}

function makeRiskyChip() {
  const chip = document.createElement("span");
  chip.className = "risky-chip";
  chip.textContent = "risky";
  return chip;
}

function helpDiv(text) {
  const d = document.createElement("div");
  d.className = "env-help";
  d.textContent = text;
  return d;
}

function markEnvDirty() {
  envState.dirty = true;
  setEnvStatus("Unsaved changes - press Save to write .env (a backup is made first).");
}

function setEnvStatus(text) {
  const el = $("envSaveStatus");
  if (el) el.textContent = text;
}

function findEnvMeta(key) {
  for (const g of envState.groups) {
    const k = g.keys.find((x) => x.key === key);
    if (k) return k;
  }
  return null;
}

function showEnvKeyError(key, msg) {
  const wrap = document.querySelector('#envForm .env-key[data-key="' + key + '"]');
  const err = wrap && wrap.querySelector(".env-err");
  if (err) {
    err.textContent = msg;
    err.style.display = "block";
  }
  setEnvStatus(msg);
}

function collectEnvUpdates() {
  const updates = {};
  for (const g of envState.groups) {
    for (const k of g.keys) {
      let val;
      if (k.kind === "bool") {
        const box = document.querySelector(
          '#envForm input[type="checkbox"][data-key="' + k.key + '"]');
        val = box && box.checked ? "true" : "false";
      } else {
        const inp = $("envkey-" + k.key);
        val = inp ? inp.value : k.value;
      }
      const unchangedDefaultAbsent =
        !k.in_file && String(val) === String(k.default);
      if (!unchangedDefaultAbsent && String(val) !== String(k.value)) {
        updates[k.key] = String(val);
      }
    }
  }
  return updates;
}

async function saveEnv() {
  const updates = collectEnvUpdates();
  if (!Object.keys(updates).length) {
    setEnvStatus("No changes to save.");
    return;
  }
  // Client-side guard rails mirroring the server validation.
  for (const [key, val] of Object.entries(updates)) {
    const meta = findEnvMeta(key);
    if (!meta) continue;
    if (meta.kind === "int") {
      const n = Number(val);
      if (!Number.isInteger(n) || Number.isNaN(n)
          || (meta.min != null && n < meta.min)
          || (meta.max != null && n > meta.max)) {
        return showEnvKeyError(key, key + ": must be a whole number between "
          + meta.min + " and " + meta.max);
      }
    }
    if (meta.kind === "url" && val && !/^https?:\/\//.test(val)) {
      return showEnvKeyError(key, key + ": must start with http:// or https://");
    }
  }
  try {
    const r = await fetch("/api/env", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ updates }),
    });
    const data = await r.json();
    if (!r.ok) {
      const msg = data.detail || "Save failed";
      const m = String(msg).match(/^([A-Z_0-9]+):/);
      if (m && $("envkey-" + m[1])) showEnvKeyError(m[1], msg);
      setEnvStatus(msg);
      toast("Settings", msg, "warn");
      return;
    }
    showRestartBanner(true);
    toast("Settings", ".env saved. Restart to apply.", "ok");
    await loadEnvForm(); // refreshes values (and clears the status line)
    setEnvStatus("Saved - backup: " + (data.backup || "none (file created)"));
  } catch (e) {
    setEnvStatus("Save failed: " + e);
    toast("Settings", "Save failed: " + e, "warn");
  }
}

function renderEnvDiffs(diffs) {
  const table = $("diffTable");
  if (!table) return;
  const tbody = table.querySelector("tbody");
  tbody.innerHTML = "";
  const empty = $("diffEmpty");
  if (!diffs.length) {
    empty.style.display = "";
    return;
  }
  empty.style.display = "none";
  for (const d of diffs) {
    const tr = document.createElement("tr");
    const k = document.createElement("td");
    k.className = "k";
    k.textContent = d.key;
    const v = document.createElement("td");
    v.textContent = "running: " + JSON.stringify(d.running)
      + "  |  .env: " + JSON.stringify(d.in_env);
    tr.append(k, v);
    tbody.appendChild(tr);
  }
}

function showRestartBanner(show) {
  const b = $("restartBanner");
  if (!b) return;
  b.style.display = show ? "" : "none";
}
