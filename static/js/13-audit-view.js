/* ------------------------------------------------------------- audit view */
async function loadAudit() {
  if (AUDIT.loading) return;
  AUDIT.loading = true;
  try {
    const p = new URLSearchParams({ limit: 60 });
    if (AUDIT.kinds) p.set("kinds", AUDIT.kinds);
    if (AUDIT.q) p.set("q", AUDIT.q);
    const res = await fetch(`/api/audit?${p}`);
    if (!res.ok) throw new Error(res.status);
    const data = await res.json();
    AUDIT.entries = data.entries;
    AUDIT.total = data.total;
    renderAudit();
  } catch {
    /* server restarting */
  } finally {
    AUDIT.loading = false;
  }
}

function renderAudit() {
  const box = $("auditList");
  if (!box) return;
  box.innerHTML = "";
  $("auditCount").textContent = AUDIT.total
    ? `${AUDIT.total} decision${AUDIT.total === 1 ? "" : "s"}` : "";
  if (!AUDIT.entries.length) {
    box.innerHTML = '<div class="empty">No approvals, denials or questions recorded yet.</div>';
    return;
  }
  for (const r of AUDIT.entries) {
    const div = document.createElement("div");
    div.className = "audit-row";
    const when = r.ts ? new Date(r.ts).toLocaleString()
      : (r.created ? new Date(r.created * 1000).toLocaleString() : "");
    const cls = ["approve", "deny", "cancel", "reply", "comment", "pending", "auto"]
      .includes(r.kind) ? r.kind : "other";
    const what = r.question ? `❓ ${r.question}`
      : (r.action ? `${r.action}` : "—");
    div.innerHTML = `
      <span class="audit-kind kind-${cls}"></span>
      <span class="audit-main"><span class="audit-what"></span>
        <span class="audit-sub">${esc(r.task || "")} · ${when}${r.url ? " · " + esc(r.url) : ""}${r.edited ? " · edited" : ""}${r.comment ? " · “" + esc(r.comment) + "”" : ""}</span></span>`;
    div.querySelector(".audit-kind").textContent = r.kind;
    div.querySelector(".audit-what").textContent = what;
    div.addEventListener("click", () => openSession(r.session_id));
    box.appendChild(div);
  }
}
