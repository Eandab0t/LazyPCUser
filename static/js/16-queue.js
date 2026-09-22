/* ---------------------------------------------------------------- queue */
async function onQueue() {
  const task = $("taskInput").value.trim();
  if (task.length < 3) return;
  $("queueBtn").disabled = true;
  try {
    const res = await fetch("/api/queue", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ task }),
    });
    if (!res.ok) throw new Error((await res.json().catch(() => ({}))).detail || res.statusText);
    $("taskInput").value = "";
    $("taskInput").focus();
    await refreshQueue();
    await histResetAndLoad();
  } catch (err) {
    $("statusLine").textContent = `Could not queue: ${err.message}`;
  } finally {
    $("queueBtn").disabled = false;
  }
}

async function onQueueClear() {
  await fetch("/api/queue/clear", { method: "POST" });
  refreshQueue();
}

async function onQueuePrune() {
  try {
    const res = await fetch("/api/queue/clear-finished", { method: "POST" });
    if (!res.ok) throw new Error((await res.json().catch(() => ({}))).detail || res.statusText);
    const d = await res.json();
    toast(d.removed ? "Queue pruned" : "Nothing to prune",
          d.removed ? `${d.removed} finished item${d.removed === 1 ? "" : "s"} removed (${d.kept} newest kept; History keeps the full record).`
                    : "No finished items in the queue right now.");
  } catch (e) {
    toast("Could not prune the queue", String(e.message || e), "warn");
  }
  refreshQueue();
}

async function refreshQueue() {
  try {
    const data = await (await fetch("/api/queue")).json();
    const items = data.items || [];
    // Pause state: the tag pill + the button label mirror the worker.
    $("queuePausedTag").classList.toggle("hidden", !data.paused);
    const pauseBtn = $("queuePause");
    if (pauseBtn) {
      pauseBtn.textContent = data.paused ? "Resume" : "Pause";
      pauseBtn.title = data.paused
        ? "Resume the worker: queued items start again"
        : "Pause the worker: queued items wait, running items finish";
    }
    const list = $("queueList");
    if (queueEditSeq > queueRenderedSeq) {
      return; // a row is being edited inline - don't rebuild the list under it
    }
    queueRenderedSeq = queueEditSeq;
    list.innerHTML = "";
    if (!items.length) {
      list.innerHTML = '<div class="empty">Queue is empty \u2014 add tasks with \u201c+ Queue\u201d.</div>';
      return;
    }
    for (const it of items) {
      const div = document.createElement("div");
      div.className = "session-link";
      div.dataset.itemId = it.id;
      const removable = it.status === "queued";
      const retryable = it.status === "failed";
      div.innerHTML = `<span class="task"></span>
        <span class="meta"><span class="status-${it.status}">${it.status}</span>${it.result_text ? " \u00b7 " + it.status : ""}</span>
        <span class="q-actions"></span>`;
      div.querySelector(".task").textContent = it.task;
      if (removable) {
        const grip = document.createElement("span");
        grip.className = "q-grip";
        grip.title = "Drag to reorder";
        grip.textContent = "\u283f";
        grip.addEventListener("pointerdown", (e) => {
          e.preventDefault(); // the grip is the drag handle, never a click
        });
        div.prepend(grip);
        const btn = document.createElement("button");
        btn.className = "ghost q-remove";
        btn.textContent = "\u2715";
        btn.title = "Remove from queue";
        btn.addEventListener("click", async (e) => {
          e.stopPropagation();
          await fetch(`/api/queue/${it.id}`, { method: "DELETE" });
          refreshQueue();
        });
        div.querySelector(".q-actions").appendChild(btn);
      }
      if (retryable) {
        const btn = document.createElement("button");
        btn.className = "q-retry";
        btn.textContent = "\u21bb Retry";
        btn.title = "Re-queue this failed task";
        btn.addEventListener("click", async (e) => {
          e.stopPropagation();
          const res = await fetch("/api/queue/retry", {
            method: "POST", headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ item_id: it.id }),
          });
          if (!res.ok) {
            const detail = await res.json().catch(() => ({}));
            toast("Could not retry", detail.detail || res.statusText, "bad");
            return;
          }
          refreshQueue();
          updateQueueBadge();
        });
        div.querySelector(".q-actions").appendChild(btn);
      }
      if (it.status === "queued") {
        wireQueueEdit(div, it);
      }
      if (it.session_id) {
        div.addEventListener("click", () => openSession(it.session_id));
      }
      list.appendChild(div);
    }
    wireQueueDrag();
    maybeFollowNext(items);
  } catch { /* server restarting */ }
}

/* Inline edit of a queued row's task text: double-click swaps the .task span
   for an input; Enter/blur saves via POST /api/queue/{id}/update, Esc
   cancels. Only queued rows are editable - a running item's text is what the
   agent is already executing. */
let queueEditSeq = 0;   // bumped when an editor opens; guards rebuilds
let queueRenderedSeq = 0; // last queueEditSeq the list was rendered at
function wireQueueEdit(row, item) {
  const task = row.querySelector(".task");
  if (!task) return;
  task.classList.add("editable");
  task.title = "Double-click to edit";
  task.insertAdjacentHTML("beforeend", '<span class="edit-hint">edit</span>');
  row.addEventListener("dblclick", (e) => {
    if (e.target.closest("button, .q-grip") || task.querySelector(".q-edit")) return;
    e.preventDefault();
    startQueueEdit(row, item);
  });
}

function startQueueEdit(row, item) {
  const task = row.querySelector(".task");
  if (!task || task.querySelector(".q-edit")) return;
  const my = ++queueEditSeq; // any refreshQueue() while editing bails out
  const input = document.createElement("input");
  input.className = "q-edit";
  input.type = "text";
  input.value = item.task;
  input.maxLength = 4000;
  task.textContent = "";
  task.appendChild(input);
  input.focus();
  input.select();
  let done = false;
  const finish = async (save) => {
    if (done) return;
    done = true;
    const value = input.value.trim();
    if (save && value && value !== item.task) {
      try {
        const r = await fetch(`/api/queue/${item.id}/update`, {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ task: value }),
        });
        if (!r.ok) {
          const detail = await r.json().catch(() => ({}));
          toast("Could not save edit", detail.detail || r.statusText, "bad");
        }
      } catch { /* server restarting */ }
    }
    queueRenderedSeq = queueEditSeq; // editing done: release the rebuild guard
    refreshQueue(); // server response re-renders the row either way
  };
  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter") { e.preventDefault(); finish(true); }
    else if (e.key === "Escape") { e.preventDefault(); finish(false); }
    e.stopPropagation(); // global shortcuts must not fire while typing
  });
  input.addEventListener("blur", () => finish(true));
}

/* Drag & drop reorder (queued items only). The grip is the handle; rows
   swap via an inset marker, and the final order is sent on drop. */
function wireQueueDrag() {
  const list = $("queueList");
  let dragging = null;
  for (const row of list.querySelectorAll(".session-link[data-item-id]")) {
    const grip = row.querySelector(".q-grip");
    if (!grip) continue; // running/finished rows don't reorder
    row.draggable = true;
    grip.addEventListener("pointerdown", () => { row.draggable = true; });
    row.addEventListener("dragstart", (e) => {
      dragging = row;
      row.classList.add("dragging");
      e.dataTransfer.effectAllowed = "move";
      try { e.dataTransfer.setData("text/plain", row.dataset.itemId); } catch {}
    });
    row.addEventListener("dragend", () => {
      row.classList.remove("dragging");
      for (const r of list.children) r.classList.remove("drop-target");
      dragging = null;
    });
    row.addEventListener("dragover", (e) => {
      if (!dragging || dragging === row) return;
      e.preventDefault();
      e.dataTransfer.dropEffect = "move";
      row.classList.add("drop-target");
    });
    row.addEventListener("dragleave", () => row.classList.remove("drop-target"));
    row.addEventListener("drop", async (e) => {
      e.preventDefault();
      row.classList.remove("drop-target");
      if (!dragging || dragging === row) return;
      // Reorder locally (queued rows only), then send the final id order.
      const rows = [...list.querySelectorAll(".session-link[data-item-id]")];
      const from = rows.indexOf(dragging);
      const to = rows.indexOf(row);
      if (to > from) list.insertBefore(dragging, row.nextSibling);
      else list.insertBefore(dragging, row);
      const order = [...list.querySelectorAll(".session-link[data-item-id]")]
        .map((r) => r.dataset.itemId);
      try {
        await fetch("/api/queue/reorder", {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ order }),
        });
      } catch { /* server restarting; next queue_changed re-renders */ }
      dragging = null;
    });
  }
}

/* Pause / resume the worker (Phase 6): the flag persists server-side. */
async function toggleQueuePause() {
  const target = !$("queuePausedTag").classList.contains("hidden"); // shown = paused
  try {
    const res = await fetch("/api/queue/pause", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ paused: !target }),
    });
    if (!res.ok) throw new Error(res.status);
  } catch {
    toast("Could not reach the server", "Pause/resume failed.", "bad");
  }
  refreshQueue();
}

/* Batch paste (Phase 6): one task per line -> /api/queue/batch. */
async function submitBatch() {
  const lines = ($("batchText").value || "")
    .split("\n").map((s) => s.trim()).filter(Boolean);
  if (!lines.length) {
    $("batchHint").textContent = "nothing to queue yet";
    return;
  }
  try {
    const res = await fetch("/api/queue/batch", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ tasks: lines }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      $("batchHint").textContent = data.detail || "could not queue";
      return;
    }
    toast("Batch queued", `Queued ${data.added} task${data.added === 1 ? "" : "s"}.`,
          "", () => routeTo("queue"));
    $("batchText").value = "";
    $("batchForm").classList.add("hidden");
    $("batchHint").textContent = "";
    refreshQueue();
    updateQueueBadge();
  } catch {
    $("batchHint").textContent = "could not reach the server";
  }
}

/* Retry every failed item (Phase 6; the palette command uses this too). */
async function retryAllFailed() {
  try {
    const res = await fetch("/api/queue/retry", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({}),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      toast("Could not retry", data.detail || res.statusText, "bad");
      return;
    }
    toast(data.retried ? "Retry queued" : "Nothing to retry",
          data.retried ? `Re-queued ${data.retried} failed task${data.retried === 1 ? "" : "s"}.`
                       : "No failed items in the queue.",
          "", () => routeTo("queue"));
    refreshQueue();
    updateQueueBadge();
  } catch {
    toast("Could not reach the server", "Retry failed: request error.", "bad");
  }
}

/* Queue auto-follow (bug fix): the old onRunEnded only followed the next
   item if it ALREADY had a session_id, but a just-queued item doesn't get
   one until the worker starts it - so it was silently skipped. Now the
   follow is event-driven (queue_changed bus events re-render the queue) and
   bounded-retries until the worker assigns a session. */
function maybeFollowNext(items) {
  if (!state.autoFollowAfterEnd) return;
  const next = items.find((it) => it.status === "running" || it.status === "queued");
  if (!next) { state.autoFollowAfterEnd = false; return; } // queue drained
  if (next.session_id) {
    state.autoFollowAfterEnd = false;
    if (state.followRetry) { clearTimeout(state.followRetry); state.followRetry = null; }
    openSession(next.session_id);
    $("statusLine").textContent = `Queue: next task (${next.status})…`;
  } else if (state.followAttempts < 15) {
    // Worker hasn't picked it up yet (browser busy, parallel slot opening):
    // brief retry until it starts - never spins forever if the queue stalls.
    state.followAttempts += 1;
    if (state.followRetry) clearTimeout(state.followRetry);
    state.followRetry = setTimeout(refreshQueue, 1000);
  }
}

function onQueueChanged(_data) {
  refreshQueue();
  updateQueueBadge();
}

async function updateQueueBadge() {
  try {
    const items = (await (await fetch("/api/queue")).json()).items || [];
    const n = items.filter((it) => it.status === "queued").length;
    const badge = $("navQueueBadge");
    badge.textContent = String(n);
    badge.classList.toggle("hidden", n === 0);
  } catch { /* server restarting */ }
}

function setStopVisible(sessionId) {
  // The Stop button exists to work when everything else is broken - a stale
  // approval card, a dropped SSE stream, a wedged run. It is visible whenever
  // a specific session is open (never on a bare landing page).
  $("stopBtn").classList.toggle("visible", !!sessionId);
}

function resetFeed(sessionId) {
  state.sessionId = sessionId;
  state.cursor = 0;
  state.approvalId = null;
  state.esGeneration += 1; // invalidate any previous stream
  if (state.es) { state.es.close(); state.es = null; }
  _feedTrimmed = false;
  state.firstSeq = 0;
  state.hasMore = false;
  $("loadEarlier").classList.add("hidden");
  setStopVisible(sessionId);
  $("feed").classList.remove("hidden");
  $("feed").innerHTML = "";
  $("approvalCard").classList.add("hidden");
  $("statusLine").textContent = "Starting agent…";
  connectEvents();
}
