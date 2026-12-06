// Light, dark or the system's choice (the default). Loaded in <head>, before the page is drawn, so a
// chosen theme shows from the first paint. The choice is kept in this browser only (localStorage).
// <html data-theme> picks the CSS colours (app.css: color-scheme); <html class="dark"> says which
// one is showing, for what CSS cannot tell from color-scheme (MapLibre's icons) and for app.js.
(() => {
  const KEY = "geofed-theme", root = document.documentElement;
  const system = matchMedia("(prefers-color-scheme: dark)");
  const listeners = [];
  let choice = "system";
  try { const t = localStorage.getItem(KEY); if (t === "light" || t === "dark") choice = t; } catch (e) { /* storage off */ }

  const isDark = () => choice === "dark" || (choice === "system" && system.matches);
  const apply = () => {
    if (choice === "system") delete root.dataset.theme; else root.dataset.theme = choice;
    root.classList.toggle("dark", isDark());
  };
  const changed = () => { apply(); for (const f of listeners) f(isDark()); };

  apply();
  system.addEventListener("change", () => { if (choice === "system") changed(); });
  window.geofedTheme = {
    choice: () => choice,
    isDark,
    set(t) {
      choice = t === "light" || t === "dark" ? t : "system";
      try { if (choice === "system") localStorage.removeItem(KEY); else localStorage.setItem(KEY, choice); } catch (e) { /* storage off */ }
      changed();
    },
    onChange: f => { listeners.push(f); },
  };
})();
