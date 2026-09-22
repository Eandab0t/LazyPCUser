"""Build scripts/ui_preview.html: the real UI + a stubbed backend for visual checks.

Inlines static/index.html and static/app.js, shims fetch() and EventSource with a
scripted demo backend (start -> click approval -> question -> done), so the page
can be opened without the Python server. Regenerate after UI changes:

    .venv/Scripts/python scripts/build_ui_preview.py
"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "scripts" / "ui_preview.html"

STUB = """
<script>
/* ---- stub backend: fetch() + EventSource shim with a scripted demo ---- */
(function () {
  const events = [];
  let cursor = 0;
  const waiters = [];
  function push(ev) { events.push(ev); waiters.forEach(w => w()); }
  const clicks = [
    { kind: 'approval_request', seq: 1, approval_id: 'demo-click-1', action: 'click',
      params: { index: 12 }, risk: 'medium',
      reasons: ['clicking can navigate, submit, or purchase'],
      url: 'https://www.ebay.com/sch/i.html?nkw=thinkpad' },
    { kind: 'question', seq: 2, approval_id: 'demo-q-1', action: 'ask_user',
      question: 'The portal wants a 2FA code - please grab it from your email.' },
    { kind: 'done', seq: 3, result: 'Found 3 listings under $50 and saved the shortlist.' },
  ];
  let next = 0;
  const origFetch = window.fetch;
  window.fetch = async function (url, opts) {
    url = String(url);
    if (url === '/api/config') {
      return { ok: true, status: 200, json: async () => ({
        model: 'qwen2.5:14b', base_url: 'http://localhost:11434/v1', headless: false }) };
    }
    if (url === '/api/ollama/status') {
      return { ok: true, status: 200, json: async () => ({ ok: true,
        models: ['qwen2.5:14b', 'llama3.1:8b'] }) };
    }
    if (url === '/api/sessions' && (!opts || opts.method !== 'POST')) {
      return { ok: true, status: 200, json: async () => ({ active: [], history: [
        { id: 'abc123', task: 'Search eBay for a used ThinkPad T480 under $50',
          status: 'done', created: Date.now() / 1000 - 86400 } ] }) };
    }
    if (url === '/api/sessions' && opts && opts.method === 'POST') {
      return { ok: true, status: 200, json: async () => ({ id: 'demo123', status: 'starting' }) };
    }
    if (url.startsWith('/api/sessions/demo123/approval')) {
      const body = JSON.parse(opts.body);
      push({ kind: 'approval_result', seq: events.length, approval_id: body.approval_id,
             decision: body.action });
      // after answering the click approval, surface the question; after the
      // question, finish the run
      if (body.approval_id === 'demo-click-1') { setTimeout(() => push(clicks[1]), 400); }
      if (body.approval_id === 'demo-q-1') { setTimeout(() => push(clicks[2]), 400); }
      return { ok: true, status: 200, json: async () => ({ ok: true }) };
    }
    return { ok: false, status: 404, json: async () => ({ detail: 'stub' }) };
  };
  window.EventSource = class {
    constructor(u) { this.url = u; this._pump(); }
    _pump() {
      const tick = () => {
        while (cursor < events.length) { this.onmessage({ data: JSON.stringify(events[cursor]) }); cursor++; }
        setTimeout(tick, 300);
      };
      setTimeout(tick, 300);
      // initial demo events
      setTimeout(() => push({ kind: 'status', seq: events.length, status: 'running' }), 500);
      setTimeout(() => push({ kind: 'step', seq: events.length, n: 1, url: '' }), 900);
      setTimeout(() => push(clicks[0]), 1400);
    }
    addEventListener(name, fn) { if (name === 'end') this._end = fn; }
    close() {}
  };
})();
</script>
"""

html = (ROOT / "static" / "index.html").read_text(encoding="utf-8")

# Frontend lives in static/js/*.js sections (served concatenated in production);
# the preview inlines style.css + the stub + all sections in the same order.
css = (ROOT / "static" / "style.css").read_text(encoding="utf-8")
html = html.replace('<link rel="stylesheet" href="/static/style.css">',
                    "<style>\n" + css + "</style>")
jsdir = ROOT / "static" / "js"
js = "\n".join(p.read_text(encoding="utf-8") for p in sorted(jsdir.glob("*.js")))

assert '<script src="/static/app.js"></script>' in html, "app.js script tag missing"
html = html.replace(
    '<script src="/static/app.js"></script>',
    STUB + "<script>\n" + js + "\n</script>",
)
OUT.write_text(html, encoding="utf-8")
print(f"wrote {OUT} ({OUT.stat().st_size} bytes)")
