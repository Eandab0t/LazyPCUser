/* ------------------------------------------------------------ replay view */
/* Session replay scrubber: the condensed timeline renders once; the controls
   then step through it one entry at a time (arrow keys, slider, buttons).
   "Gates only" filters to approval gates/questions for a per-gate walk,
   and "raw" fetches the bounded window of raw log events around the current
   step's seq (GET /api/sessions/{id}/log?seq=..&context=5). */
const replay = { sid: null, steps: [], i: 0, gatesOnly: false, rawSeq: -1 };

function replayVisibleIdx() {
  if (!replay.gatesOnly) return null; // null = full timeline
  const idx = [];
  replay.steps.forEach((s, n) => {
    if (s.kind === "gate" || s.kind === "question" || s.kind === "denied") idx.push(n);
  });
  return idx;
}

function replaySetPosition(i) {
  const visible = replayVisibleIdx() || replay.steps.map((_, n) => n);
  const max = visible.length - 1;
  i = Math.max(0, Math.min(i, Math.max(0, max)));
  replay.i = i;
  const stepN = visible[i] ?? 0;
  const body = $("replayBody");
  for (const [n, row] of replay.steps.entries()) {
    const el = body.children[n];
    if (el) el.classList.toggle("current", n === stepN);
  }
  $("replayCount").textContent = `${i + 1} / ${Math.max(0, max + 1)}`;
  const slider = $("replaySlider");
  slider.max = Math.max(0, max);
  slider.value = String(i);
  $("replayPrev").disabled = i <= 0;
  $("replayNext").disabled = i >= max;
  if ($("replayRaw").classList.contains("on")) loadReplayRaw(stepN);
  const cur = body.children[stepN];
  if (cur) cur.scrollIntoView({ block: "nearest" });
}

function loadReplayRaw(stepN) {
  const s = replay.steps[stepN];
  if (!s) return;
  if (s.seq === replay.rawSeq) return; // already showing this step's raw events
  replay.rawSeq = s.seq;
  const box = $("replayRawBox");
  if (!box) return;
  box.classList.remove("hidden");
  box.textContent = "Loading raw events…";
  fetch(`/api/sessions/${replay.sid}/log?seq=${s.seq || 0}&context=5`)
    .then((r) => { if (!r.ok) throw new Error(r.status); return r.json(); })
    .then((d) => {
      box.innerHTML = "";
      if (!d.events || !d.events.length) {
        box.textContent = "(no raw events around this step)";
        return;
      }
      for (const ev of d.events) {
        const row = document.createElement("div");
        row.className = "replay-raw-row";
        const seq = document.createElement("span");
        seq.className = "replay-raw-seq";
        seq.textContent = String(ev.seq ?? "?");
        const pre = document.createElement("pre");
        pre.textContent = JSON.stringify(ev, null, 1);
        row.append(seq, pre);
        box.appendChild(row);
      }
    })
    .catch(() => { box.textContent = "(raw events unavailable)"; });
}

function openReplay(sessionId, task) {
  const modal = $("replayModal");
  modal.classList.remove("hidden");
  $("replayTitle").textContent = task
    ? (task.length > 70 ? task.slice(0, 70) + "…" : task) : "Session replay";
  replay.sid = sessionId;
  replay.i = 0;
  replay.rawSeq = -1;
  $("replayControls").classList.add("hidden");
  $("replayRawBox").classList.add("hidden");
  $("replayRaw").classList.remove("on");
  $("replayBody").innerHTML = '<div class="empty">Loading timeline…</div>';
  $("replayBody").dataset.sid = sessionId;
  fetch(`/api/sessions/${sessionId}/replay`)
    .then((r) => { if (!r.ok) throw new Error(r.status); return r.json(); })
    .then((d) => renderReplay(d))
    .catch(() => {
      $("replayBody").innerHTML = '<div class="empty">Could not load the timeline (missing run log?).</div>';
    });
}

function closeReplay() {
  $("replayModal").classList.add("hidden");
}

function initReplayControls() {
  $("replayPrev").addEventListener("click", () => replaySetPosition(replay.i - 1));
  $("replayNext").addEventListener("click", () => replaySetPosition(replay.i + 1));
  $("replaySlider").addEventListener("input", () =>
    replaySetPosition(Number($("replaySlider").value)));
  $("replayGatesOnly").addEventListener("change", () => {
    replay.gatesOnly = $("replayGatesOnly").checked;
    replaySetPosition(0);
  });
  $("replayRaw").addEventListener("click", () => {
    const btn = $("replayRaw");
    btn.classList.toggle("on");
    const box = $("replayRawBox");
    if (btn.classList.contains("on")) {
      btn.textContent = "raw ⌃";
      loadReplayRaw(replayVisibleIdx()?.[replay.i] ?? replay.i);
    } else {
      btn.textContent = "raw ⌄";
      box.classList.add("hidden");
      replay.rawSeq = -1;
    }
  });
}

function renderReplay(d) {
  const body = $("replayBody");
  body.innerHTML = "";
  if (!d.steps || !d.steps.length) {
    replay.steps = [];
    $("replayControls").classList.add("hidden");
    body.innerHTML = '<div class="empty">Nothing recorded.</div>';
    return;
  }
  replay.steps = d.steps;
  replay.i = 0;
  const fmt = (ts) => ts ? new Date(ts).toLocaleTimeString() : "";
  for (const s of d.steps) {
    const row = document.createElement("div");
    row.className = `replay-step replay-${s.kind}`;
    let main = "", sub = "";
    if (s.kind === "gate" || s.kind === "question") {
      const icon = s.kind === "question" ? "❓" : "🛂";
      main = `${icon} ${s.kind === "question" ? (s.question || "question") : s.action}`;
      sub = `risk ${s.risk || "?"}${s.url ? " · " + s.url : ""}`
        + (s.decision ? ` · <b class="replay-decision">${esc(s.decision)}</b>` : " · <b class='replay-decision'>unresolved</b>")
        + (s.comment ? ` · “${esc(s.comment)}”` : "");
    } else if (s.kind === "step") {
      main = `➡️ ${s.url || ""}`;
      sub = `step ${s.n}`;
    } else if (s.kind === "action_result") {
      main = `⚙️ ${s.action}`;
      sub = s.summary || "";
    } else if (s.kind === "action_error") {
      main = `❌ ${s.action}`;
      sub = s.error || "";
    } else if (s.kind === "denied") {
      main = `⛔ ${s.action} denied`;
      sub = s.comment || "";
    } else if (s.kind === "status") {
      main = `▪ ${s.status}`;
      sub = s.detail || "";
    } else {
      main = s.kind;
      sub = "";
    }
    row.innerHTML = `<span class="replay-ts">${fmt(s.ts)}</span>
      <span class="replay-main"></span><span class="replay-sub">${sub}</span>`;
    row.querySelector(".replay-main").textContent = main;
    body.appendChild(row);
  }
  if (d.result_text) {
    const r = document.createElement("div");
    r.className = "replay-result";
    r.textContent = `✔ Result: ${d.result_text}`;
    body.appendChild(r);
  } else if (d.error) {
    const r = document.createElement("div");
    r.className = "replay-result replay-error";
    r.textContent = `✖ Error: ${d.error}`;
    body.appendChild(r);
  }
  // Scrubber: enable the controls and land on the first entry.
  const card = $("replayCard");
  card.classList.remove("focus-mode", "show-result");
  if (d.result_text || d.error) card.classList.add("show-result");
  body.classList.add("jumpable");
  $("replayControls").classList.remove("hidden");
  $("replayGatesOnly").checked = replay.gatesOnly;
  replaySetPosition(0);
}
