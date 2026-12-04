// Logger temperature over time. One measure, one axis (°C). Each logger is one series (accent,
// then series-2), 2px lines, no point markers until hover. The agreed range is a band drawn only
// when terms are frozen. Scans are dashed verticals with their names, so legs read left to right.
// Gaps longer than 1.5 intervals break the line instead of being drawn across.
(function () {
  const canvas = document.getElementById("temp-chart");
  if (!canvas) return;
  const sid = canvas.dataset.shipment;
  let chart = null, data = null;

  const pad = (n) => String(n).padStart(2, "0");
  function fmtTime(ms, withDate) {
    const d = new Date(ms);
    const t = pad(d.getUTCHours()) + ":" + pad(d.getUTCMinutes());
    return withDate ? d.getUTCFullYear() + "-" + pad(d.getUTCMonth() + 1) + "-" + pad(d.getUTCDate()) + " " + t : t;
  }
  const c = (mC) => (mC / 1000).toFixed(1);

  function markers() {
    // Prefer recorded scans; before step 7 scans exist, show the logger's own checkpoint records.
    if (data.scans.length) {
      return data.scans.map((s) => ({ ts: s.logger_ts, label: s.kind[0].toUpperCase() + s.kind.slice(1) }));
    }
    const dev = data.devices[0];
    return (dev ? dev.checkpoints : []).map((k) => {
      const m = /^OFFLINE-([A-Z]+)$/.exec(k.code || "");
      const name = m ? m[1][0] + m[1].slice(1).toLowerCase() : "Checkpoint";
      return { ts: k.ts, label: name + (m ? " (offline)" : "") };
    });
  }

  function series(dev) {
    const out = [], gapMs = data.interval_s * 1500;
    let prev = null;
    for (const [ts, t, seq] of dev.readings) {
      const x = ts * 1000;
      if (prev !== null && x - prev > gapMs) out.push({ x: (x + prev) / 2, y: null });
      out.push({ x, y: t / 1000, seq });
      prev = x;
    }
    return out;
  }

  function stats() {
    const el = document.getElementById("temp-stats");
    const all = data.devices.flatMap((d) => d.readings);
    if (!el || !all.length) return;
    const temps = all.map((r) => r[1]);
    const items = [
      ["Readings", all.length.toLocaleString()],
      ["Min", c(Math.min(...temps)) + " °C"],
      ["Max", c(Math.max(...temps)) + " °C"],
    ];
    const rng = data.range_mC;
    if (rng) {
      const dev = data.devices[0];
      let above = 0;
      for (let i = 0; i + 1 < dev.readings.length; i++) {
        const [t0, v] = dev.readings[i], dt = dev.readings[i + 1][0] - t0;
        if ((v > rng.max || v < rng.min) && dt <= data.interval_s * 1.5) above += dt;
      }
      items.push(["Outside range", Math.round(above / 60) + " min"]);
    }
    const w = data.report.window;
    if (w.start_ts && w.end_ts) items.push(["Window", cpDuration(w.end_ts - w.start_ts)]);
    el.innerHTML = items.map(([k, v]) => "<div>" + k + "<b>" + v + "</b></div>").join("");
  }

  const scanLines = {
    id: "scanLines",
    afterDatasetsDraw(ch) {
      const { ctx, chartArea: a, scales: { x } } = ch;
      const ms = markers();
      ctx.save();
      ctx.font = "11px " + cpToken("--font");
      ctx.textBaseline = "top";
      ms.forEach((m, i) => {
        const px = x.getPixelForValue(m.ts * 1000);
        if (px < a.left - 1 || px > a.right + 1) return;
        ctx.strokeStyle = cpToken("--ink-3");
        ctx.setLineDash([4, 4]);
        ctx.lineWidth = 1;
        ctx.beginPath(); ctx.moveTo(px, a.top); ctx.lineTo(px, a.bottom); ctx.stroke();
        ctx.setLineDash([]);
        ctx.fillStyle = cpToken("--ink-2");
        const w = ctx.measureText(m.label).width;
        let tx = px + 4;
        if (tx + w > a.right) tx = px - 4 - w;
        ctx.fillText(m.label, tx, a.top + 4 + (i % 2) * 14);
      });
      ctx.restore();
    },
  };

  const rangeBand = {
    id: "rangeBand",
    beforeDatasetsDraw(ch) {
      const rng = data.range_mC;
      if (!rng) return;
      const { ctx, chartArea: a, scales: { y } } = ch;
      const top = Math.max(a.top, y.getPixelForValue(rng.max / 1000));
      const bot = Math.min(a.bottom, y.getPixelForValue(rng.min / 1000));
      ctx.save();
      ctx.fillStyle = cpToken("--good-wash");
      ctx.fillRect(a.left, top, a.right - a.left, bot - top);
      ctx.fillStyle = cpToken("--good-ink");
      ctx.font = "11px " + cpToken("--font");
      ctx.textBaseline = "bottom";
      ctx.fillText("Agreed range " + c(rng.min) + "–" + c(rng.max) + " °C", a.left + 6, bot - 4);
      ctx.restore();
    },
  };

  function build() {
    if (chart) chart.destroy();
    const ink2 = cpToken("--ink-2"), hair = cpToken("--hair"),
      axis = cpToken("--axis"), crit = cpToken("--crit");
    const colors = [cpToken("--accent"), cpToken("--series-2")];
    const rng = data.range_mC;
    const datasets = data.devices.map((d, i) => ({
      label: d.device_id + " (" + d.position + ")",
      data: series(d),
      borderColor: colors[i % 2], backgroundColor: colors[i % 2],
      borderWidth: 2, pointRadius: 0, pointHoverRadius: 4, pointHitRadius: 8,
      tension: 0, spanGaps: false,
      segment: rng ? {
        borderColor: (s) => (s.p0.parsed.y * 1000 > rng.max || s.p0.parsed.y * 1000 < rng.min) ? crit : undefined,
      } : undefined,
    }));
    // Axis on whole hours around the data, ticks every 1/2/3/6 h depending on the span.
    const xs = datasets.flatMap((d) => d.data.map((p) => p.x));
    const H = 3600000;
    const xmin = Math.floor(Math.min(...xs) / H) * H, xmax = Math.ceil(Math.max(...xs) / H) * H;
    const spanH = (xmax - xmin) / H;
    const step = (spanH <= 8 ? 1 : spanH <= 16 ? 2 : spanH <= 30 ? 3 : 6) * H;
    chart = new Chart(canvas, {
      type: "line",
      data: { datasets },
      options: {
        maintainAspectRatio: false, animation: false, parsing: false, normalized: true,
        interaction: { mode: "nearest", axis: "x", intersect: false },
        plugins: {
          legend: { display: datasets.length > 1, position: "top", align: "end",
            labels: { color: ink2, boxWidth: 12, boxHeight: 2, font: { size: 12 } } },
          tooltip: {
            callbacks: {
              title: (items) => fmtTime(items[0].parsed.x, true) + " UTC",
              label: (ctx) => {
                const p = ctx.raw;
                let s = " " + ctx.dataset.label + ": " + p.y.toFixed(1) + " °C · seq " + p.seq;
                if (rng && (p.y * 1000 > rng.max || p.y * 1000 < rng.min)) s += " · outside range";
                return s;
              },
            },
          },
        },
        scales: {
          x: {
            type: "linear", min: xmin, max: xmax, grid: { color: hair }, border: { color: axis },
            // Explicit ticks on whole hours; fewer on narrow screens.
            afterBuildTicks: (ax) => {
              let st = step;
              while ((xmax - xmin) / st > Math.max(3, ax.width / 70)) st *= 2;
              ax.ticks = [];
              for (let t = xmin; t <= xmax; t += st) ax.ticks.push({ value: t });
            },
            ticks: { color: ink2, maxRotation: 0, autoSkip: false,
              callback: (v) => fmtTime(v, false) },
            title: { display: true, text: "Logger time (UTC)", color: ink2 },
          },
          y: {
            grid: { color: hair }, border: { color: axis },
            ticks: { color: ink2, callback: (v) => v + " °C" },
            suggestedMin: rng ? rng.min / 1000 - 1 : undefined,
            suggestedMax: rng ? rng.max / 1000 + 3 : undefined,
          },
        },
      },
      plugins: [rangeBand, scanLines],
    });
    canvas.setAttribute("aria-label", "Logger temperature over time; " +
      data.devices.map((d) => d.readings.length + " readings from " + d.device_id).join(", "));
  }

  function table() {
    const host = document.getElementById("temp-table");
    if (!host || host.dataset.built) return;
    const rows = data.devices.flatMap((d) => d.readings.map((r) => [d.device_id, ...r]));
    rows.sort((a, b) => a[1] - b[1] || a[0].localeCompare(b[0]));
    const rng = data.range_mC;
    host.innerHTML = "<table><thead><tr><th>Logger time (UTC)</th><th>Logger</th><th class='r'>Seq</th><th class='r'>°C</th></tr></thead><tbody>" +
      rows.map(([dev, ts, t, seq]) => {
        const out = rng && (t > rng.max || t < rng.min);
        return "<tr><td class='num nowrap'>" + fmtTime(ts * 1000, true) + "</td><td class='mono'>" + dev +
          "</td><td class='r num'>" + seq + "</td><td class='r num'>" + c(t) + (out ? " <span class='chip crit'>outside</span>" : "") + "</td></tr>";
      }).join("") + "</tbody></table>";
    host.dataset.built = "1";
  }

  fetch(canvas.dataset.src || "/api/shipments/" + encodeURIComponent(sid) + "/evidence")
    .then((r) => { if (!r.ok) throw new Error("HTTP " + r.status); return r.json(); })
    .then((d) => {
      if (!d.devices.some((x) => x.readings.length)) throw new Error("no readings");
      data = d;
      stats();
      build();
      const tog = document.getElementById("temp-table-toggle");
      if (tog) tog.addEventListener("toggle", () => tog.open && table());
    })
    .catch((e) => {
      const note = document.getElementById("temp-note");
      if (note) note.textContent = "Could not load the readings (" + e.message + "). Reload to try again.";
    });
  document.addEventListener("cp:theme", () => data && build());
})();
