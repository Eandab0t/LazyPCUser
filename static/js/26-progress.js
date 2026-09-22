/* --------------------------------------------- live-task progress bar --- */
/* Driven by the session feed's step events (n / max_steps sent by the
   runner) and cleared on run end. MAX_STEPS rides along on every step
   event, so a settings change mid-session stays honest for the next run
   without any extra state. _progressMax persists while no newer max has
   arrived, so a feed that predates a step (older rows) still gets a bar. */
let _progressMax = 0;

function renderProgress(step, maxSteps) {
  const wrap = $("progressWrap");
  if (!wrap) return;
  if (maxSteps) _progressMax = maxSteps;
  const max = _progressMax || 0;
  const pct = max ? Math.min(100, Math.round((step / max) * 100)) : 0;
  wrap.classList.remove("hidden");
  wrap.setAttribute("aria-valuemax", String(max));
  wrap.setAttribute("aria-valuenow", String(step));
  $("progressBar").style.width = pct + "%";
  $("progressText").textContent = max ? `step ${step} / ${max}` : `step ${step}`;
}

function clearProgress() {
  _progressMax = 0;
  const wrap = $("progressWrap");
  if (!wrap) return;
  wrap.classList.add("hidden");
  wrap.setAttribute("aria-valuenow", "0");
  $("progressBar").style.width = "0%";
  $("progressText").textContent = "";
}
