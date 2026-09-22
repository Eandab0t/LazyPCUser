/* ------------------------------------------------------------- approval */
/* Action cards approve/deny; question cards are answered with "Send reply".
   The old UI rendered the action buttons on question cards too, so its
   "Approve" posted action:"approve" and the server silently mapped it to a
   reply - the button label lied about what the click did. Each card kind now
   shows only the buttons that tell the truth, and R focuses the reply box. */
function showApproval(ev) {
  state.approvalId = ev.approval_id;
  state.approval = ev;
  state.editing = false;
  state.cardKind = ev.kind || "action";
  const card = $("approvalCard");
  card.classList.remove("hidden");
  $("apComment").value = "";
  $("apReply").value = "";
  const isQ = state.cardKind === "question";
  $("apApprove").classList.toggle("hidden", isQ);
  $("apDeny").classList.toggle("hidden", isQ);
  $("apReply").classList.toggle("hidden", !isQ);   // the answer field: questions only
  $("apSend").classList.toggle("hidden", !isQ);    // Send reply: questions only
  $("apComment").classList.toggle("hidden", isQ);  // note field: action cards only
  $("apEdit").textContent = "Edit JSON";
  $("apParams").contentEditable = "false";

  if (isQ) {
    const q = ev.question || (ev.params && ev.params.question) || "(no question text)";
    $("apTitle").textContent = "The agent needs an answer";
    $("apRiskHeader").className = "risk-header medium";
    $("apRisk").textContent = "question";
    $("apRisk").className = "risk medium";
    $("apAction").textContent = "ask_user";
    $("apPlain").innerHTML = "The agent is asking: <b></b>";
    $("apPlain").querySelector("b").textContent = q;
    fillParamTable([["question", q]]);
    $("apWhyBox").classList.add("hidden");
    $("apAdvanced").open = false;
    $("apParams").textContent = JSON.stringify(ev.params || { question: q }, null, 2);
    $("apReply").focus();
  } else {
    const action = ev.action || "";
    const risk = ev.risk || "high";
    const params = ev.params || {};
    $("apTitle").textContent = "The agent wants to perform an action";
    $("apRiskHeader").className = "risk-header " + risk;
    $("apRisk").textContent = risk;
    $("apRisk").className = "risk " + risk;
    $("apAction").textContent = action;
    $("apPlain").innerHTML = "";
    $("apPlain").appendChild(document.createTextNode(plainEnglish(action, params)));
    fillParamTable(Object.entries(params));
    const why = whyGated(ev);
    $("apWhyBox").classList.remove("hidden");
    $("apWhy").textContent = why;
    $("apWhy").classList.toggle("hidden", !why);
    $("apReasons").textContent = (ev.reasons || []).join(" · ");
    $("apAdvanced").open = false;
    $("apParams").textContent = JSON.stringify(params, null, 2);
    $("apApprove").focus(); // the card steals focus; the feed is aria-live
  }
}

/* One plain sentence for the known actions; falls back to a readable
   description built from the params for anything unrecognized. */
function plainEnglish(action, p) {
  const val = (k) => (p[k] === undefined ? "" : String(p[k]));
  switch (action) {
    case "click": {
      const t = val("text") || val("label");
      return t ? "Clicks “" + t + "” on the page." : "Clicks an element on the page.";
    }
    case "type_text":
    case "write":
      return "Types text into " + (val("index") ? "element #" + val("index") : "a field") + ".";
    case "navigate":
    case "go_to_url":
      return "Opens " + (val("url") || "a page") + " in the browser.";
    case "search_google":
      return "Searches Google for “" + val("query") + "”.";
    case "extract":
      return "Reads content from the current page (read-only).";
    case "scroll":
      return "Scrolls the page.";
    case "switch_tab":
      return "Switches to browser tab #" + val("index") + ".";
    case "open_tab":
      return "Opens a new tab" + (val("url") ? " at " + val("url") : "") + ".";
    case "close_tab":
      return "Closes browser tab #" + val("index") + ".";
    case "upload_file":
      return "Uploads the file at " + val("path") + " into a form.";
    case "save_pdf":
      return "Saves the current page as a PDF.";
    case "done":
      return "Ends the task and reports the result below.";
    default: {
      const bits = Object.keys(p).slice(0, 3)
        .map((k) => k + ": " + String(p[k]).slice(0, 30));
      return "Runs the “" + action + "” browser action"
        + (bits.length ? " (" + bits.join(", ") + ")" : "") + ".";
    }
  }
}

/* Human-readable reason derived from the gate decision, shown under the
   plain-English line; the raw reasons stay in "Why this is gated". */
function whyGated(ev) {
  const kt = ev.key_type || [];
  if (kt.length) {
    return "This needs your OK because it handles sensitive data: " + kt.join(", ") + ".";
  }
  const risk = ev.risk || "high";
  if (risk === "high") {
    return "This needs your OK: it can change data or state outside the page.";
  }
  if (risk === "medium") {
    return "This needs your OK because it interacts with the page on your behalf.";
  }
  return "";
}

/* Structured param table (the primary representation); the raw JSON lives
   behind "Advanced". Values are textContent-inserted - never HTML. */
function fillParamTable(entries) {
  const tbody = $("apTable").querySelector("tbody");
  tbody.innerHTML = "";
  const interesting = entries.filter(([k]) => k !== "question");
  if (!interesting.length) {
    $("apTable").classList.add("hidden");
    return;
  }
  $("apTable").classList.remove("hidden");
  for (const [k, v] of interesting) {
    const tr = document.createElement("tr");
    const td1 = document.createElement("td");
    td1.className = "k";
    td1.textContent = k;
    const td2 = document.createElement("td");
    td2.textContent = v === null || v === undefined ? "" : String(v);
    tr.append(td1, td2);
    tbody.appendChild(tr);
  }
}

function hideApproval() {
  state.approvalId = null;
  $("approvalCard").classList.add("hidden");
}

function toggleEdit() {
  state.editing = !state.editing;
  if (state.editing) {
    $("apParams").contentEditable = "true";
    $("apEdit").textContent = "Save edits";
    $("apAdvanced").open = true;
    $("apParams").focus();
  } else {
    $("apParams").contentEditable = "false";
    $("apEdit").textContent = "Edit JSON";
    try { JSON.parse($("apParams").textContent); } catch {
      $("apParams").style.outline = "1px solid var(--red)";
      setTimeout(() => ($("apParams").style.outline = ""), 1200);
      state.editing = true; // stay in edit mode on invalid JSON
    }
  }
}

async function respond(choice) {
  if (!state.sessionId || !state.approvalId) return;
  const payload = { approval_id: state.approvalId, action: choice };
  if (choice === "reply") {
    // Question card: the reply textarea IS the answer; no fake approve/deny.
    const text = $("apReply").value.trim();
    if (!text) {
      $("statusLine").textContent = "Type a reply first (or Stop the task).";
      $("apReply").focus();
      return;
    }
    payload.reply = $("apReply").value;
  } else if (choice !== "cancel" && !$("apComment").value.trim()) {
    try {
      const edited = JSON.parse($("apParams").textContent);
      payload.params = edited;
    } catch { /* leave params untouched if unparseable */ }
    payload.comment = $("apComment").value.trim();
  }

  try {
    const res = await fetch(`/api/sessions/${state.sessionId}/approval`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    if (!res.ok) {
      const detail = (await res.json().catch(() => ({}))).detail || res.statusText;
      $("statusLine").textContent = `Approval failed: ${detail}`;
    }
  } catch (err) {
    $("statusLine").textContent = `Approval failed: ${err.message}`;
  }
  hideApproval();
}

/* Keyboard: A/D approve/deny an action card, R focuses the reply box on a
   question card. Only when the card is up and the user isn't typing. */
document.addEventListener("keydown", (e) => {
  if ($("approvalCard").classList.contains("hidden")) return;
  const t = e.target;
  const typing = t && (t.tagName === "INPUT" || t.tagName === "TEXTAREA" || t.isContentEditable);
  if (typing) return;
  if (e.key === "r" || e.key === "R") {
    if (state.cardKind === "question") { e.preventDefault(); $("apReply").focus(); }
  } else if (e.key === "a" || e.key === "A") {
    if (state.cardKind !== "question") { e.preventDefault(); respond("approve"); }
  } else if (e.key === "d" || e.key === "D") {
    if (state.cardKind !== "question") { e.preventDefault(); respond("deny"); }
  }
});
