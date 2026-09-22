/* ------------------------------------------------------------------ stop */
async function onStopTask() {
  const id = state.sessionId;
  if (!id) return;
  try {
    await fetch(`/api/sessions/${id}/stop`, { method: "POST" });
    $("statusLine").textContent = "Stopping task…";
  } catch (err) {
    $("statusLine").textContent = `Could not stop: ${err.message}`;
  }
}
