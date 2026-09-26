/* ------------------------------------------------------------- task coach */
/* Checks the brief for the golden-rule components (GUIDE.md): a goal with a
   site/target, the exact output to report, and what's off-limits. Pure local
   heuristics — no LLM call, updates as you type. Misses hint, never block. */
const COACH = {
  goal: {
    el: "coach_goal", label: "where", miss: "name the site or app — “where” comes first",
    check: (t) => /\b(site|portal|ebay|amazon|wikipedia|google|gmail|outlook|email|inbox|calendar|drive|docs|canvas|blackboard|github|youtube|reddit|notion|slack|teams|discord|steam|shop|store|website|web page|page|url|\.com|\.org|\.edu|\.net)\b/i.test(t) || /https?:\/\//i.test(t),
  },
  output: {
    el: "coach_output", label: "what to report", miss: "say what to report back — a list, a price, a file, a yes/no",
    check: (t) => /\b(list|report|tell me|show me|summar(y|ize)|table|shortlist|rank|compare|export|download|save (it|the|my)|write|extract|find me|give me|count|how many|price|dates?|names?|emails?|filenames?)\b/i.test(t),
  },
  limits: {
    el: "coach_limits", label: "limits", miss: "add one fence: “do not buy/contact/delete…” or “research only”",
    check: (t) => /\b(do not|don't|never|without my|only (research|report|read|look)|no (buying|purchases|payments|signups|deletions?|downloads)|research only|read.only|just (report|check|look|read)|don.?t (buy|pay|submit|delete|contact|sign|post|send|install|click))\b/i.test(t),
  },
};

const SECRET_RE = /\b(my |the )?(password|credentials|card number|credit card|cvv|ssn|bank account|2fa|otp|one-time code)\b/i;

function coachCheck() {
  const box = $("coach");
  const input = $("taskInput");
  const trimmed = (input ? input.value : "").trim();
  if (!trimmed) { box.classList.add("hidden"); return; }
  box.classList.remove("hidden");
  const misses = [];
  for (const key of Object.keys(COACH)) {
    const spec = COACH[key];
    const el = $(spec.el);
    const ok = spec.check(trimmed);
    el.textContent = (ok ? "● " : "○ ") + (spec.label || key);
    el.title = ok ? "" : spec.miss;
    el.className = "coach-item " + (ok ? "ok" : "miss");
    if (!ok) misses.push(spec.miss);
  }
  const secret = SECRET_RE.test(trimmed);
  const tip = $("coachTip");
  if (secret) {
    tip.textContent = "⚠ involves a password/secret — the agent will ask, and you type it";
    tip.className = "coach-tip";
  } else if (misses.length === 0) {
    tip.textContent = "solid brief — start when ready";
    tip.className = "coach-tip ok";
  } else {
    tip.textContent = misses[0] + (misses.length > 1 ? ` (+${misses.length - 1} more)` : "");
    tip.className = "coach-tip";
  }
}

function _makeChip({ label, title, mine = false, onDelete = null }) {
  const b = document.createElement("button");
  b.type = "button";
  b.className = "chip" + (mine ? " mine" : "");
  b.title = title;
  b.appendChild(document.createTextNode(label));
  b.addEventListener("click", () => {
    $("taskInput").value = title;
    coachCheck();
    $("taskInput").focus();
  });
  if (mine && onDelete) {
    const x = document.createElement("span");
    x.className = "x";
    x.textContent = "✕";
    x.title = "Delete this chip";
    x.addEventListener("click", (ev) => {
      ev.stopPropagation();
      onDelete();
    });
    b.appendChild(x);
  }
  return b;
}

function renderExamples() {
  const row = $("exampleRow");
  if (!row) return;
  for (const ex of EXAMPLE_TASKS) {
    const cat = document.createElement("span");
    cat.className = "cat";
    cat.textContent = ex.cat;
    const b = _makeChip({ label: "", title: ex.text });
    b.insertBefore(cat, b.firstChild);
    b.appendChild(document.createTextNode(ex.label));
    row.appendChild(b);
  }
  refreshCustomChips();
}

async function refreshCustomChips() {
  const row = $("customRow");
  if (!row) return;
  let chips = [];
  try {
    chips = (await (await fetch("/api/chips")).json()).chips || [];
  } catch {/* server older than the chips API; hide the row */}
  row.innerHTML = "";
  row.classList.toggle("hidden", chips.length === 0);
  for (const c of chips) {
    row.appendChild(_makeChip({
      label: c.label,
      title: c.text,
      mine: true,
      onDelete: () => deleteChip(c.id),
    }));
  }
}

async function deleteChip(id) {
  try {
    await fetch(`/api/chips/${id}`, { method: "DELETE" });
  } catch {/* leave the chip; the row refreshes on next load */}
  refreshCustomChips();
}

async function saveChip() {
  const input = $("taskInput");
  const text = (input ? input.value : "").trim();
  const hint = $("saveHint");
  if (text.length < 3) {
    hint.textContent = "type a task first, then save it as a chip";
    return;
  }
  const label = ($("chipLabel").value || "").trim() || text.slice(0, 24) + (text.length > 24 ? "…" : "");
  try {
    const res = await fetch("/api/chips", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ label, text }),
    });
    if (!res.ok) {
      const detail = await res.json().catch(() => ({}));
      hint.textContent = detail.detail || "could not save chip";
      return;
    }
  } catch {
    hint.textContent = "could not reach the server";
    return;
  }
  $("chipLabel").value = "";
  input.value = "";
  coachCheck();
  hint.textContent = "";
  $("saveForm").classList.add("hidden");
  refreshCustomChips();
}
