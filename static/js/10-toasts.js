/* ------------------------------------------------------------- toasts --- */
/* Debounced refreshes: bursts of bus events (a 20-item queue starting, or
   task_started/claimed/released per step) must refetch history / pool health
   once per burst, not once per event. Timers only run after a burst - there
   is no polling anywhere. */
let _histTimer = null;
function scheduleHistoryRefresh() {
  if (_histTimer) return;
  _histTimer = setTimeout(() => { _histTimer = null; histResetAndLoad(); }, 250);
}

let _poolTimer = null;
function schedulePoolRefresh() {
  if (_poolTimer) return;
  _poolTimer = setTimeout(() => { _poolTimer = null; refreshPoolHealth(); }, 400);
}

function toast(title, body, cls, onClick, ms) {
  const box = $("toasts");
  // Cap the stack: a pool-recovery storm must not cover the viewport. Oldest
  // toasts beyond 4 are dropped first.
  while (box.children.length >= 4) box.firstElementChild.remove();
  const el = document.createElement("div");
  el.className = "toast" + (cls ? " " + cls : "");
  el.setAttribute("role", "status");
  const b = document.createElement("b");
  b.textContent = title;
  const s = document.createElement("span");
  s.className = "t-body";
  s.textContent = body || "";
  el.append(b, s);
  if (onClick) {
    el.addEventListener("click", () => { onClick(); el.remove(); });
  }
  box.appendChild(el);
  setTimeout(() => el.remove(), ms || 6000);
}
