// Discount rules page: a steady-spell calculator using the same tiers, tolerance and cap the
// server rendered from the demo terms (app/rules/terms.py). The engine itself works from every
// logged reading; this only illustrates one even spell on the exporter's leg.
(function () {
  const box = document.getElementById("calc");
  if (!box) return;
  let cfg;
  try { cfg = JSON.parse(box.dataset.config); } catch (e) { return; }
  const $ = (id) => document.getElementById(id);
  const usd = (n) => "USD " + Math.round(n).toLocaleString("en-US");
  function update() {
    const over = Math.max(0, parseFloat($("calc-over").value) || 0);
    const mins = Math.max(0, parseInt($("calc-min").value, 10) || 0);
    const goods = Math.max(0, parseFloat($("calc-goods").value) || 0);
    const counted = over > 0 && mins >= cfg.tol_min;
    const dm = counted ? Math.round(over * mins * 10) / 10 : 0;
    let tier = cfg.tiers[0];
    for (const t of cfg.tiers) if (dm >= t.from_dm) tier = t;
    const pct = Math.min(tier.pct, cfg.cap);
    $("calc-out").textContent = !counted
      ? (over > 0 ? "Under " + cfg.tol_min + " minutes: counts as zero. No discount." : "In range: no discount.")
      : dm.toLocaleString("en-US") + " degree-minutes → " + pct + "% → " + usd(goods * pct / 100) + " off " + usd(goods) + ".";
  }
  ["calc-over", "calc-min", "calc-goods"].forEach((id) => $(id).addEventListener("input", update));
  update();
})();
