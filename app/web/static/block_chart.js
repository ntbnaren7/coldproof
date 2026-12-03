// Floating range bars: accepted block-time window per route, with a tick at the typical time.
// One measure, one axis (hours). Researched = filled accent; estimate = outline only (texture-free
// secondary encoding + legend + table view), so identity never rests on colour alone.
(function () {
  const canvas = document.getElementById("block-chart");
  if (!canvas) return;
  let chart = null, data = null;

  function build() {
    if (chart) chart.destroy();
    const ink = cpToken("--ink"), ink2 = cpToken("--ink-2"), ink3 = cpToken("--ink-3");
    const hair = cpToken("--hair"), axis = cpToken("--axis"), accent = cpToken("--accent");
    const lanes = data.lanes.filter((l) => l.min_block_s);
    const labels = lanes.map((l) => l.origin_iata + " → " + l.dest_iata);
    const h = (s) => s / 3600;
    chart = new Chart(canvas, {
      type: "bar",
      data: {
        labels,
        datasets: [
          {
            label: "Accepted window",
            data: lanes.map((l) => [h(l.min_block_s), h(l.max_block_s)]),
            backgroundColor: lanes.map((l) => (l.route_verified ? accent : "transparent")),
            borderColor: lanes.map((l) => (l.route_verified ? accent : ink3)),
            borderWidth: 2, borderRadius: 4, borderSkipped: false,
            barThickness: 14, grouped: false,
          },
          {
            type: "scatter", label: "Typical",
            data: lanes.map((l, i) => ({ x: h(l.typical_block_s), y: labels[i] })),
            pointStyle: "line", rotation: 90, radius: 9, hoverRadius: 11,
            borderColor: ink, borderWidth: 2,
          },
        ],
      },
      options: {
        indexAxis: "y", maintainAspectRatio: false, animation: false,
        interaction: { mode: "nearest", axis: "y", intersect: false },
        plugins: {
          legend: { display: false },
          tooltip: {
            callbacks: {
              title: (items) => labels[items[0].dataIndex],
              label: (ctx) => {
                const l = lanes[ctx.dataIndex];
                if (ctx.dataset.type === "scatter") return "Typical " + cpDuration(l.typical_block_s);
                return "Window " + cpDuration(l.min_block_s) + " – " + cpDuration(l.max_block_s) +
                  (l.route_verified ? " (researched)" : " (estimate)");
              },
            },
          },
        },
        scales: {
          x: {
            type: "linear", min: 0, title: { display: true, text: "Block time (hours)", color: ink2 },
            grid: { color: hair }, border: { color: axis }, ticks: { color: ink2 },
          },
          y: { type: "category", labels, grid: { display: false }, border: { color: axis },
               ticks: { color: ink, font: { family: cpToken("--mono"), size: 12 } } },
        },
      },
    });
  }

  fetch("/api/network").then((r) => r.json()).then((d) => { data = d; build(); });
  document.addEventListener("cp:theme", () => data && build());
})();
