/* -------------------------------------------------------- success stats -- */
/* /api/stats aggregates finished runs into per-site x per-status rows so the
   History view shows WHERE the agent struggles (ebay 1/2, duckduckgo 3/6)
   instead of one overall number. The toggle (expand/collapse) drives the
   fetch - no polling timer; SSE has nothing to say about past aggregates. */

let statsLoaded = false;

async function refreshStats() {
  try {
    const data = await (await fetch("/api/stats?window_days=30&top=12")).json();
    const t = data.totals || {};
    const rows = data.sites || [];
    let html = "<div class='stats-head'>"
      + "<b>" + (t.all || 0) + "</b> finished runs &middot; "
      + "<b>" + Math.round((t.success_rate_all || 0) * 100) + "%</b> done overall"
      + " <span class='meta-info'>(last 30d: " + (t.recent || 0)
      + " runs, " + Math.round((t.success_rate_recent || 0) * 100) + "% done)</span>"
      + "</div>";
    if (rows.length) {
      html += "<table class='stats-table'><tr><th>site</th><th>runs</th>"
        + "<th>done</th><th>rate</th><th>breakdown</th></tr>";
      for (const r of rows) {
        const rate = Math.round((r.success_rate || 0) * 100);
        const cls = rate >= 80 ? "ok" : (rate >= 50 ? "warn" : "danger");
        const breakdown = Object.entries(r.by_status || {})
          .filter(([s]) => s !== "done")
          .map(([s, n]) => s + ":" + n).join(" ") || "-";
        html += "<tr><td>" + r.site + "</td><td>" + r.total + "</td><td>"
          + r.done + "</td><td class='" + cls + "'>" + rate + "%</td><td>"
          + breakdown + "</td></tr>";
      }
      html += "</table>";
    } else {
      html += "<div class='empty'>No finished runs yet</div>";
    }
    $("statsBody").innerHTML = html;
    statsLoaded = true;
  } catch (e) {
    $("statsBody").innerHTML = "<div class='empty'>stats unavailable</div>";
  }
}

/* Boot fill: the card ships open in index.html, so it must load WITHOUT a
   toggle event - a born-open <details> never fires one and the card sat on
   "Loading…" forever. A later user toggle re-runs this through the same
   statsLoaded latch; a failed first attempt leaves statsLoaded false, so
   toggling still retries. */
refreshStats();
