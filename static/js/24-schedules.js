/* ------------------------------------------------- scheduled tasks (Cowork) */
/* A schedule = task text + cadence (hourly / daily HH:MM / weekly DOW HH:MM).
   Firing enqueues the task into the normal queue - gate, approvals, watchdog
   and history all apply exactly as if the human had typed it. The server
   contract (lazypcuser/scheduler.py): GET/POST /api/schedules,
   POST /api/schedules/{id}/enabled, POST /api/schedules/{id}/run-now,
   DELETE /api/schedules/{id}; GET/PUT /api/instructions (key: text). */

function schedLabel(s) {
  if (s.cadence === "hourly") return "every hour";
  const t = s.time || "";
  if (s.cadence === "daily") return `daily at ${t}`;
  const days = { mon: "Monday", tue: "Tuesday", wed: "Wednesday",
                 thu: "Thursday", fri: "Friday", sat: "Saturday", sun: "Sunday" };
  return `weekly on ${days[s.weekday] || s.weekday} at ${t}`;
}

async function refreshSchedules() {
  let list = [];
  try {
    const data = await (await fetch("/api/schedules")).json();
    list = data.schedules || [];
  } catch { return; /* server hiccup - next tick or SSE-triggered refresh retries */ }
  $("schedulesEmpty").classList.toggle("hidden", list.length > 0);
  const box = $("schedulesList");
  box.innerHTML = "";
  for (const s of list) {
    const row = document.createElement("div");
    row.className = "session-link";
    const left = document.createElement("div");
    left.style.flex = "1";
    left.style.minWidth = "0";
    const title = document.createElement("div");
    title.textContent = s.task;
    title.style.cssText = "overflow:hidden;text-overflow:ellipsis;white-space:nowrap;";
    const meta = document.createElement("div");
    meta.className = "hint";
    meta.textContent = schedLabel(s) +
      (s.enabled ? "" : "  ·  paused") +
      (s.last_run ? `  ·  last run ${s.last_run.replace("T", " ")}` : "  ·  never run") +
      (s.enabled && s.next_run ? `  ·  next ${s.next_run.replace("T", " ")}` : "");
    left.append(title, meta);
    const now = document.createElement("button");
    now.className = "ghost";
    now.textContent = "Run now";
    now.title = "Enqueue this task immediately without touching its cadence";
    now.addEventListener("click", async () => {
      try {
        const r = await fetch(`/api/schedules/${s.id}/run-now`, { method: "POST" });
        if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || r.statusText);
        toast("Task queued", "The scheduled task is now in the queue like any other.", "ok");
      } catch (e) { toast("Run now failed", String(e.message || e), "warn"); }
      refreshSchedules();
    });
    const pause = document.createElement("button");
    pause.className = "ghost";
    pause.textContent = s.enabled ? "Pause" : "Resume";
    pause.addEventListener("click", async () => {
      try {
        const r = await fetch(`/api/schedules/${s.id}/enabled`, {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ enabled: !s.enabled }) });
        if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || r.statusText);
      } catch (e) { toast("Update failed", String(e.message || e), "warn"); }
      refreshSchedules();
    });
    const del = document.createElement("button");
    del.className = "ghost";
    del.textContent = "✕";
    del.title = "Delete schedule";
    del.addEventListener("click", async () => {
      if (!confirm("Delete this schedule?")) return;
      await fetch(`/api/schedules/${s.id}`, { method: "DELETE" });
      refreshSchedules();
    });
    row.append(left, now, pause, del);
    box.appendChild(row);
  }
}

function showSchedForm(show) {
  $("schedForm").classList.toggle("hidden", !show);
  if (show) {
    $("schedTask").focus();
    onSchedCadenceChange();
  }
}

function updateSchedHint() {
  const cad = $("schedCadence").value;
  const t = $("schedTime").value || "09:00";
  let label;
  if (cad === "hourly") label = "every hour";
  else if (cad === "daily") label = `daily at ${t}`;
  else label = `weekly on ${$("schedWeekday").selectedOptions[0].textContent} at ${t}`;
  $("schedHint").textContent = "Runs: " + label;
}

function onSchedCadenceChange() {
  const cad = $("schedCadence").value;
  $("schedTime").classList.toggle("hidden", cad === "hourly");
  $("schedWeekday").classList.toggle("hidden", cad !== "weekly");
  updateSchedHint();
}

async function createSchedule() {
  const task = $("schedTask").value.trim();
  if (!task) { $("schedTask").focus(); return; }
  const cad = $("schedCadence").value;
  const body = { task, cadence: cad };
  if (cad !== "hourly") body.time = $("schedTime").value || "09:00";
  if (cad === "weekly") body.weekday = $("schedWeekday").value;
  try {
    const r = await fetch("/api/schedules", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || r.statusText);
    $("schedTask").value = "";
    showSchedForm(false);
    refreshSchedules();
  } catch (err) {
    toast("Schedule failed", String(err.message || err), "bad");
  }
}

/* ------------------------------------------- standing instructions (Cowork) */

async function loadStanding() {
  try {
    const data = await (await fetch("/api/instructions")).json();
    $("standingText").value = data.text || "";
  } catch { /* non-fatal */ }
}

async function saveStanding() {
  const text = $("standingText").value;
  $("standingSave").disabled = true;
  try {
    const r = await fetch("/api/instructions", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text }),
    });
    if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || r.statusText);
    $("standingStatus").textContent = "Saved - applies to the next task that starts.";
    toast("Standing instructions saved", "", "ok");
  } catch (err) {
    $("standingStatus").textContent = "";
    toast("Save failed", String(err.message || err), "bad");
  } finally {
    $("standingSave").disabled = false;
  }
}

async function clearStanding() {
  $("standingText").value = "";
  await saveStanding();
}
