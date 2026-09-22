/* --------------------------------------------------- app shell (Phase 3) */
/* Hash router: #/tasks, #/queue, #/history, #/audit, #/settings, #/help.
   Deep links survive: /?session=<id> (tray toasts) migrates to
   #/tasks?session=<id>, and openSession() itself routes to Tasks. */
const VIEWS = ["tasks", "queue", "history", "audit", "settings", "help"];

function parseHash() {
  const h = location.hash.replace(/^#\/?/, "");
  const [path, query] = h.split("?");
  const parts = path.split("/").filter(Boolean);
  return { view: VIEWS.includes(parts[0]) ? parts[0] : "tasks",
           params: new URLSearchParams(query || "") };
}

function currentView() {
  return document.querySelector(".view:not(.hidden)");
}

function routeTo(view, params, replace) {
  let q = "";
  if (params) {
    const usp = params instanceof URLSearchParams
      ? params : new URLSearchParams(Object.entries(params));
    if (usp.toString()) q = "?" + usp.toString();
  }
  // location.pathname prefix: a bare "#/..." is a fragment-only URL and
  // would PRESERVE any query string (e.g. the legacy /?session= link).
  // replaceState takes a path; the hash SETTER takes a fragment only -
  // assigning a full path to location.hash makes the whole path the fragment.
  const frag = "#/" + view + q;
  if (replace) {
    history.replaceState(null, "", location.pathname + frag);
    renderRoute(); // replaceState fires no hashchange - render now
    return;
  }
  if (location.hash === frag) {
    renderRoute(); // same hash: the browser fires no hashchange
  } else {
    location.hash = frag; // fires hashchange -> renderRoute
    renderRoute(); // and render NOW: hashchange dispatch is async, and a
    // palette action (or fast user) should see the view land immediately.
    // renderRoute is idempotent, the double call is harmless.
  }
}

function renderRoute() {
  const { view, params } = parseHash();
  for (const el of document.querySelectorAll(".view")) {
    el.classList.toggle("hidden", el.id !== "view-" + view);
  }
  for (const a of document.querySelectorAll("#nav a")) {
    a.classList.toggle("on", a.dataset.view === view);
  }
  if (view === "history") histResetAndLoad();
  if (view === "audit") loadAudit();
  if (view === "queue") refreshQueue();
  if (view === "settings") {
    fillSettings();
    loadEnvForm();
    loadModelMgr();
    loadProfileMgr();
  }
  const sid = params.get("session");
  if (sid && view === "tasks" && state.sessionId !== sid) {
    history.replaceState(null, "", location.pathname + "#/tasks"); // clean the query after opening
    openSession(sid);
  }
}
