// Shared portal helpers: theme toggle (auto -> light -> dark) and CSS-token access for charts/maps.
(function () {
  const btn = document.getElementById("theme-toggle");
  const order = ["auto", "light", "dark"];
  function current() {
    return document.documentElement.dataset.theme || "auto";
  }
  function label() {
    if (btn) btn.textContent = "Theme: " + current();
  }
  if (btn) {
    label();
    btn.addEventListener("click", function () {
      const next = order[(order.indexOf(current()) + 1) % order.length];
      try {
        if (next === "auto") localStorage.removeItem("cp-theme");
        else localStorage.setItem("cp-theme", next);
      } catch (e) {}
      if (next === "auto") delete document.documentElement.dataset.theme;
      else document.documentElement.dataset.theme = next;
      label();
      document.dispatchEvent(new CustomEvent("cp:theme"));
    });
  }
  window.cpToken = function (name) {
    return getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  };
  window.cpIsDark = function () {
    const t = document.documentElement.dataset.theme;
    if (t) return t === "dark";
    return window.matchMedia("(prefers-color-scheme: dark)").matches;
  };
  window.cpDuration = function (s) {
    const m = Math.round(s / 60);
    return Math.floor(m / 60) + "h " + String(m % 60).padStart(2, "0") + "m";
  };
})();
