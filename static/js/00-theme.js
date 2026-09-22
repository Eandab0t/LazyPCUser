/* ------------------------------------------------------------- theme */
/* Runs BEFORE first paint: without it a light-theme user gets a dark flash
   on every reload, because the stylesheet defaults to dark. Only "light" is
   ever written to the attribute - absence means dark (the original design).
   Choice: saved setting > OS preference. Phase 3's Settings page reuses
   localStorage.setItem("lpu_theme", ...). */
(function initTheme() {
  let saved = null;
  try { saved = localStorage.getItem("lpu_theme"); } catch { /* private mode */ }
  if (saved === "light" || (!saved && window.matchMedia
      && window.matchMedia("(prefers-color-scheme: light)").matches)) {
    document.documentElement.dataset.theme = "light";
  }
})();

const $ = (id) => document.getElementById(id);
