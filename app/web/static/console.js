// Console UI: accessible tabs (URL hash aware, arrow keys) and copy-to-clipboard for fingerprints.
(function () {
  const list = document.querySelector(".cx-tabs");
  if (list) {
    const tabs = Array.from(list.querySelectorAll("[role=tab]"));
    const alias = { scans: "scans", invoice: "invoice", proof: "proof", agreement: "agreement",
      temperature: "temperature", activity: "activity" };
    function show(key, focus) {
      if (!tabs.some((t) => t.dataset.tab === key)) key = list.dataset.default || "agreement";
      tabs.forEach((t) => {
        const on = t.dataset.tab === key;
        t.setAttribute("aria-selected", on ? "true" : "false");
        t.tabIndex = on ? 0 : -1;
        document.getElementById("panel-" + t.dataset.tab).hidden = !on;
        if (on && focus) t.focus();
      });
      // Chart.js measures on resize; nudge it when its tab becomes visible.
      if (key === "temperature") window.dispatchEvent(new Event("resize"));
    }
    tabs.forEach((t, i) => {
      t.addEventListener("click", () => { show(t.dataset.tab); history.replaceState(null, "", "#" + t.dataset.tab); });
      t.addEventListener("keydown", (e) => {
        const d = e.key === "ArrowRight" ? 1 : e.key === "ArrowLeft" ? -1 : 0;
        if (d) { e.preventDefault(); const n = tabs[(i + d + tabs.length) % tabs.length]; show(n.dataset.tab, true); }
      });
    });
    document.querySelectorAll("[data-tab-link]").forEach((a) => a.addEventListener("click", (e) => {
      e.preventDefault(); show(a.dataset.tabLink); history.replaceState(null, "", "#" + a.dataset.tabLink);
      list.scrollIntoView({ behavior: "smooth", block: "start" });
    }));
    show(alias[location.hash.slice(1)] || list.dataset.default);
  }
  document.querySelectorAll(".cx-copy").forEach((b) => b.addEventListener("click", async () => {
    const label = b.textContent, v = b.dataset.copy;     // a path is copied as a full link
    try { await navigator.clipboard.writeText(v.startsWith("/") ? location.origin + v : v); b.textContent = "Copied"; }
    catch (e) { b.textContent = "Select"; }
    setTimeout(() => { b.textContent = label; }, 1400);
  }));
})();
