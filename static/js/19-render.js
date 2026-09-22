/* --------------------------------------------------------------- render */
function renderEvent(ev) {
  const feed = $("feed");
  const row = document.createElement("div");
  const time = (ev.ts || "").replace("T", " ").slice(11, 19) || "--:--:--";
  let body = "";

  switch (ev.kind) {
    case "status":
      $("statusLine").textContent = `Status: ${ev.status}`;
      setStopVisible(!["done", "error", "cancelled", "stopped"].includes(ev.status));
      return;
    case "step":
      $("statusLine").textContent = `Step ${ev.n} — thinking…`;
      renderProgress(ev.n || 0, ev.max_steps);
      row.className = "ev step";
      body = `<span class="t">${time}</span><div class="body">— step ${ev.n} —</div>`;
      break;
    case "action": {
      row.className = "ev action";
      const tag = ev.risk ? `<span class="risk-tag risk-${ev.risk}">${ev.risk}</span>` : "";
      body = `<span class="t">${time}</span><div class="body">${tag} wants to <code>${esc(ev.action)}</code> — waiting for your approval</div>`;
      break;
    }
    case "approval_request":
      showApproval(ev);
      return;
    case "approval_result":
      if (ev.approval_id === state.approvalId) { state.approvalId = null; hideApproval(); }
      return;
    case "pool_event": {
      // Shared-browser lifecycle: recoveries surface here so a flake is
      // explainable without digging through server logs.
      row.className = "ev" + (ev.warn ? " poolwarn" : "");
      const d = ev.detail && typeof ev.detail === "object" ? ev.detail : {};
      const extra = d.error ? ` — ${esc(String(d.error).slice(0, 90))}` : "";
      body = `<span class="t">${time}</span><div class="body">🛟 pool: ${esc(ev.event)}${extra}</div>`;
      break;
    }
    case "action_result": {
      row.className = "ev ok";
      const extra = ev.extracted ? ` → ${esc(ev.extracted)}` : "";
      body = `<span class="t">${time}</span><div class="body"><code>${esc(ev.action)}</code> ok (${ev.seconds}s)${extra}</div>`;
      break;
    }
    case "action_error":
      row.className = "ev error";
      body = `<span class="t">${time}</span><div class="body"><code>${esc(ev.action)}</code> failed: ${esc(ev.error)}</div>`;
      break;
    case "denied":
      row.className = "ev denied";
      body = `<span class="t">${time}</span><div class="body">✖ <code>${esc(ev.action)}</code> denied — ${esc(ev.comment || "")}</div>`;
      break;
    case "cancelled":
      row.className = "ev cancelled";
      $("statusLine").textContent = "Task cancelled.";
      setStopVisible(false);
      clearProgress();
      body = `<span class="t">${time}</span><div class="body">Cancelled: ${esc(ev.comment || "")}</div>`;
      break;
    case "question":
      row.className = "ev question";
      body = `<span class="t">${time}</span><div class="body">❓ Agent asks: ${esc(ev.question)}</div>`;
      showApproval(ev); // the reply card - same shape the backend sends for ask_user
      break;
    case "error":
      row.className = "ev error";
      $("statusLine").textContent = `Error: ${ev.error}`;
      body = `<span class="t">${time}</span><div class="body">Error: ${esc(ev.error)}</div>`;
      break;
    case "done":
      row.className = "ev done";
      $("statusLine").textContent = "Done.";
      clearProgress();
      body = `<span class="t">${time}</span><div class="body">✔ ${esc(ev.result || "Finished.")}</div>`;
      break;
    default:
      row.className = "ev";
      body = `<span class="t">${time}</span><div class="body">${esc(JSON.stringify(ev))}</div>`;
  }

  row.innerHTML = body;
  _appendFeed(row);
}
