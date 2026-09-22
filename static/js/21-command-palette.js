/* ---------------------------------------------------- command palette --- */
/* Ctrl/Cmd+K opens a fuzzy command palette: navigation, new task, theme,
   retry-failed, raw log. One input + one list; ↑/↓ select, ↵ runs, esc
   closes. Scoring is plain substring/rank math - no dependencies. */
const pal = { open: false, sel: 0, items: [], query: "" };

const PALETTE_COMMANDS = [
  { glyph: "✎", label: "New task", hint: "focus task box", kw: "start create task",
    run: () => { routeTo("tasks"); $("taskInput").focus(); $("taskInput").select(); } },
  { glyph: "▤", label: "Go to Queue", hint: "#/queue", kw: "queue view open",
    run: () => routeTo("queue") },
  { glyph: "🕘", label: "Go to History", hint: "#/history", kw: "history sessions view",
    run: () => routeTo("history") },
  { glyph: "◈", label: "Go to Audit log", hint: "#/audit", kw: "audit decisions view",
    run: () => routeTo("audit") },
  { glyph: "⚙", label: "Go to Settings", hint: "#/settings", kw: "settings config view",
    run: () => routeTo("settings") },
  { glyph: "💾", label: "Save pending .env changes", hint: "Settings", kw: "save env settings config write",
    run: () => { routeTo("settings"); saveEnv(); } },
  { glyph: "✱", label: "Toggle dark / light theme", hint: "☾ / ☀", kw: "theme dark light mode",
    run: () => toggleTheme() },
  { glyph: "⚙", label: "Quick settings", hint: "validation, vision, desktop, step cap", kw: "quick settings steps vision desktop validation toggles",
    run: () => toggleQuickPanel(true) },
  { glyph: "⛨", label: "Toggle approval gate mode", hint: state.gateMode === "auto" ? "auto → supervised" : "supervised → auto",
    kw: "gate mode approval auto supervised permission annoying babysit",
    run: () => toggleGateMode() },
  { glyph: "↻", label: "Retry failed queue items", hint: "re-queue",
    kw: "retry failed requeue queue",
    run: () => retryAllFailed() },
  { glyph: "🕘", label: "New scheduled task", hint: "recurring task on a cadence",
    run: () => { routeTo("queue"); showSchedForm(true); } },
  { glyph: "✎", label: "Edit standing instructions", hint: "applied to every task",
    run: () => { routeTo("settings"); $("standingText").focus(); } },
  { glyph: "✕", label: "Clear finished/failed queue items", hint: "prune (newest few kept)",
    kw: "clear prune finished failed queue remove done cancelled",
    run: () => { routeTo("queue"); onQueuePrune(); } },
  { glyph: "📊", label: "Show success stats by site", hint: "History view", kw: "stats success rate site history instrument",
    run: () => { routeTo("history"); $("statsBox").open = true; refreshStats(); } },
  { glyph: "🗒", label: "Open raw log of the open session", hint: ".jsonl", kw: "raw log jsonl download",
    run: () => {
      if (!state.sessionId) { toast("No session open", "Start or open a session first.", "warn"); return; }
      window.open(`/api/sessions/${state.sessionId}/log`, "_blank");
    } },
  { glyph: "⤢", label: "Go to Tasks", hint: "#/tasks", kw: "tasks home view",
    run: () => routeTo("tasks") },
  { glyph: "?", label: "Go to Help", hint: "#/help", kw: "help shortcuts docs",
    run: () => routeTo("help") },
];

function paletteScore(cmd, q) {
  if (!q) return 1; // empty query: show everything in declared order
  const label = cmd.label.toLowerCase();
  let score = 0;
  if (label.startsWith(q)) score = 100;
  else if (label.includes(q)) score = 70;
  else {
    const words = (cmd.kw + " " + label).split(" ");
    const hits = words.filter((w) => w.includes(q)).length;
    if (hits) score = 30 + hits;
  }
  return score;
}

function paletteFiltered() {
  const q = pal.query.trim().toLowerCase();
  return PALETTE_COMMANDS
    .map((c) => ({ c, s: paletteScore(c, q) }))
    .filter((x) => x.s > 0)
    .sort((a, b) => b.s - a.s)
    .map((x) => x.c);
}

function renderPalette() {
  const list = $("paletteList");
  list.innerHTML = "";
  pal.items = paletteFiltered();
  if (!pal.items.length) {
    const d = document.createElement("div");
    d.className = "pal-empty";
    d.textContent = "No matching command.";
    list.appendChild(d);
    return;
  }
  if (pal.sel >= pal.items.length) pal.sel = pal.items.length - 1;
  pal.items.forEach((c, i) => {
    const el = document.createElement("div");
    el.className = "pal-item" + (i === pal.sel ? " sel" : "");
    el.setAttribute("role", "option");
    const g = document.createElement("span");
    g.className = "pal-glyph";
    g.textContent = c.glyph;
    const l = document.createElement("span");
    l.textContent = c.label;
    const h = document.createElement("span");
    h.className = "pal-hint";
    h.textContent = c.hint || "";
    el.append(g, l, h);
    el.addEventListener("click", () => runPaletteCommand(c));
    el.addEventListener("mousemove", () => {
      if (pal.sel !== i) { pal.sel = i; renderPalette(); }
    });
    list.appendChild(el);
  });
  const sel = list.querySelector(".pal-item.sel");
  if (sel) sel.scrollIntoView({ block: "nearest" });
}

function openPalette() {
  pal.open = true;
  pal.sel = 0;
  pal.query = "";
  $("paletteInput").value = "";
  $("palette").classList.remove("hidden");
  renderPalette();
  $("paletteInput").focus();
}

function closePalette() {
  pal.open = false;
  $("palette").classList.add("hidden");
}

function runPaletteCommand(cmd) {
  closePalette();
  try { cmd.run(); }
  catch (err) { console.error("palette command failed", err); }
}

function initPalette() {
  document.addEventListener("keydown", (e) => {
    if ((e.ctrlKey || e.metaKey) && (e.key === "k" || e.key === "K")) {
      e.preventDefault();
      if (pal.open) closePalette(); else openPalette();
      return;
    }
    // "/" focuses the task input (documented in Help) - but never while the
    // palette is open or the user is typing somewhere else.
    if (e.key === "/" && !pal.open) {
      const t = e.target;
      const typing = t && (t.tagName === "INPUT" || t.tagName === "TEXTAREA" || t.isContentEditable);
      if (!typing) {
        e.preventDefault();
        routeTo("tasks");
        $("taskInput").focus();
        return;
      }
    }
    if (e.key === "s" && !pal.open) {
      const t = e.target;
      const typing = t && (t.tagName === "INPUT" || t.tagName === "TEXTAREA" || t.isContentEditable);
      const v = currentView();
      if (!typing && v && v.id === "view-settings") {
        e.preventDefault();
        saveEnv();
        return;
      }
    }
    if (!pal.open) return;
    if (e.key === "Escape") { e.preventDefault(); closePalette(); }
    else if (e.key === "ArrowDown") {
      e.preventDefault();
      pal.sel = Math.min(pal.sel + 1, pal.items.length - 1);
      renderPalette();
    } else if (e.key === "ArrowUp") {
      e.preventDefault();
      pal.sel = Math.max(pal.sel - 1, 0);
      renderPalette();
    } else if (e.key === "Enter") {
      e.preventDefault();
      if (pal.items[pal.sel]) runPaletteCommand(pal.items[pal.sel]);
    }
  });
  $("paletteInput").addEventListener("input", () => {
    pal.query = $("paletteInput").value;
    pal.sel = 0;
    renderPalette();
  });
  $("palette").addEventListener("mousedown", (e) => {
    if (e.target === $("palette")) closePalette(); // click outside = close
  });
  // The palette header button (a "⌘K" pill in the header) if present.
  const btn = $("paletteBtn");
  if (btn) btn.addEventListener("click", openPalette);
}
