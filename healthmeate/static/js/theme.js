// Run in the head so a saved preference applies before the first paint.
(() => {
  const key = "healthmate.theme";
  const root = document.documentElement;
  const system = window.matchMedia("(prefers-color-scheme: dark)");
  let preference = null;

  function apply() {
    const mode = preference || (system.matches ? "dark" : "light");
    root.dataset.theme = mode;
    const toggle = document.getElementById("themeToggle");
    if (toggle) {
      toggle.setAttribute("aria-pressed", String(mode === "dark"));
      toggle.title = mode === "dark" ? "Dark mode · Switch to light" : "Light mode · Switch to dark";
    }
    const automatic = document.getElementById("themeSystem");
    if (automatic) automatic.checked = !preference;
  }

  function load() {
    try {
      const saved = localStorage.getItem(key);
      preference = saved === "light" || saved === "dark" ? saved : null;
    } catch {
      // Private browsing may disable storage. Theme changes still work on this page.
    }
    apply();
  }

  function choose(mode) {
    preference = mode;
    apply();
    if (root.hasAttribute("data-guest")) return;
    try {
      if (mode) localStorage.setItem(key, mode);
      else localStorage.removeItem(key);
    } catch {
      // Keep the in-page preference.
    }
  }

  load();
  system.addEventListener("change", apply);
  window.addEventListener("storage", event => {
    if (event.key === key || event.key === null) load();
  });
  window.addEventListener("pageshow", event => {
    if (event.persisted) load();
  });
  document.addEventListener("DOMContentLoaded", () => {
    apply();
    document.getElementById("themeToggle")?.addEventListener("click", () => {
      choose(root.dataset.theme === "dark" ? "light" : "dark");
    });
    document.getElementById("themeSystem")?.addEventListener("change", event => {
      choose(event.target.checked ? null : root.dataset.theme);
    });
  });
})();
