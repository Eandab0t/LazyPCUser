/* --------------------------------------------------------- downloads card */
/* Agent-written files: create_spreadsheet (and future file-writing tools)
   land ONLY in the project's Downloads folder, so this card is a safe,
   curated window onto what the agent produced — not a general file browser.
   Updates live via the global event stream (downloads_changed); the refresh
   button is a manual fallback, not a poller. */

async function refreshDownloads() {
  const list = $("downloadsList");
  if (!list) return;
  let data;
  try {
    data = await (await fetch("/api/downloads")).json();
  } catch (e) {
    return; // server hiccup: keep the last render
  }
  const card = $("downloadsCard");
  if (card && data.dir) card.title = data.dir; // hover shows where this lives
  const items = data.items || [];
  $("downloadsEmpty").classList.toggle("hidden", items.length > 0);
  list.classList.toggle("hidden", items.length === 0);
  list.textContent = "";
  for (const it of items.slice(0, 50)) {
    const row = document.createElement("div");
    row.className = "dl-row";
    const icon = document.createElement("span");
    icon.className = "dl-icon";
    icon.textContent = it.name.toLowerCase().endsWith(".csv") ? "🧾" : "📊";
    const name = document.createElement("span");
    name.className = "dl-name";
    name.textContent = it.name;
    name.title = `${it.name} — ${fmtBytes(it.size)}`;
    const size = document.createElement("span");
    size.className = "dl-size";
    size.textContent = fmtBytes(it.size);
    const open = document.createElement("button");
    open.textContent = "Open";
    open.title = "Open with its default Windows app";
    open.addEventListener("click", () => dlAction(it.name, "open"));
    const reveal = document.createElement("button");
    reveal.textContent = "Reveal";
    reveal.title = "Show it selected in Explorer";
    reveal.addEventListener("click", () => dlAction(it.name, "reveal"));
    row.append(icon, name, size, open, reveal);
    list.append(row);
  }
}

function fmtBytes(n) {
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / (1024 * 1024)).toFixed(1)} MB`;
}

async function dlAction(name, action) {
  try {
    const res = await fetch(`/api/downloads/${action}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name }),
    });
    if (!res.ok) {
      let detail = res.statusText;
      try { detail = (await res.json()).detail || detail; } catch (e) {}
      toast("Downloads", detail, "warn");
    }
  } catch (e) {
    toast("Downloads", String(e), "warn");
  }
}

document.addEventListener("DOMContentLoaded", () => {
  if ($("dlRefresh")) {
    $("dlRefresh").addEventListener("click", refreshDownloads);
    refreshDownloads();
  }
});
