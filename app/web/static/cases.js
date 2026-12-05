// Real cases: each tile opens its case as a sheet over the page (native <dialog>, blurred backdrop).
// Esc, the close button or a click outside the sheet closes it; #<case-id> in the URL opens it.
(function () {
  const open = (id, push) => {
    const d = document.getElementById("dlg-" + id);
    if (!d || d.open) return;
    d.showModal();
    document.documentElement.classList.add("sheet-open");
    if (push) history.replaceState(null, "", "#" + id);
  };
  document.querySelectorAll(".ct-open").forEach((b) => b.addEventListener("click", () => open(b.dataset.case, true)));
  document.querySelectorAll("dialog.case-sheet").forEach((d) => {
    d.addEventListener("click", (e) => { if (e.target === d || e.target.closest("[data-close]")) d.close(); });
    d.addEventListener("close", () => {
      document.documentElement.classList.remove("sheet-open");
      history.replaceState(null, "", location.pathname + location.search);
      const t = document.querySelector('.ct-open[data-case="' + d.id.slice(4) + '"]');
      if (t) t.focus({ preventScroll: true });
    });
  });
  const fromHash = () => {
    if (location.hash.length < 2) return;
    let id;
    try { id = decodeURIComponent(location.hash.slice(1)); } catch (e) { return; }   // malformed hash, e.g. #%E0
    open(id, false);
  };
  window.addEventListener("hashchange", fromHash);
  fromHash();
})();
