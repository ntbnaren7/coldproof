// Trade-lane map: airports + great-circle arcs. Solid = payments enabled, dashed = evidence only.
(function () {
  const el = document.getElementById("lane-map");
  if (!el || !window.L) return;

  const map = L.map(el, { scrollWheelZoom: false, worldCopyJump: true, attributionControl: true });
  let tiles = null;
  function setTiles() {
    if (tiles) map.removeLayer(tiles);
    el.classList.toggle("map-dark", cpIsDark());
    tiles = L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
      attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors',
      maxZoom: 19,
    }).addTo(map);
  }

  function arc(a, b, n) {
    // Spherical interpolation between two lat/lng points.
    const r = Math.PI / 180;
    const p1 = [a[0] * r, a[1] * r], p2 = [b[0] * r, b[1] * r];
    const v = (p) => [Math.cos(p[0]) * Math.cos(p[1]), Math.cos(p[0]) * Math.sin(p[1]), Math.sin(p[0])];
    const A = v(p1), B = v(p2);
    const d = Math.acos(Math.min(1, A[0] * B[0] + A[1] * B[1] + A[2] * B[2]));
    const pts = [];
    for (let i = 0; i <= n; i++) {
      const t = i / n, s1 = Math.sin((1 - t) * d) / Math.sin(d), s2 = Math.sin(t * d) / Math.sin(d);
      const x = s1 * A[0] + s2 * B[0], y = s1 * A[1] + s2 * B[1], z = s1 * A[2] + s2 * B[2];
      pts.push([Math.atan2(z, Math.hypot(x, y)) / r, Math.atan2(y, x) / r]);
    }
    return pts;
  }

  // Label placement for airports that sit close together at world zoom.
  const LABEL = {
    _: { direction: "right", offset: [6, 0] },
    AMS: { direction: "top", offset: [0, -6] }, LHR: { direction: "left", offset: [-6, 0] },
    COK: { direction: "left", offset: [-6, 0] }, BLR: { direction: "right", offset: [6, 0] },
    DXB: { direction: "left", offset: [-6, 0] },
  };
  let layer = L.layerGroup().addTo(map);
  let data = null;
  function draw() {
    layer.clearLayers();
    const accent = cpToken("--accent"), muted = cpToken("--ink-3"), surface = cpToken("--surface");
    const ap = {}, bounds = [];
    data.airports.forEach((a) => (ap[a.iata] = [a.lat_e7 / 1e7, a.lng_e7 / 1e7, a]));
    const used = new Set();
    data.lanes.forEach((l) => {
      const a = ap[l.origin_iata], b = ap[l.dest_iata];
      if (!a || !b) return;
      used.add(l.origin_iata); used.add(l.dest_iata);
      const pts = arc(a, b, 64);
      pts.forEach((pt) => bounds.push(pt));
      const line = L.polyline(pts, {
        color: l.payments_enabled ? accent : muted, weight: 2,
        dashArray: l.payments_enabled ? null : "6 6", opacity: 0.95,
      }).addTo(layer);
      // Wide invisible line = generous hover/tap target.
      L.polyline(arc(a, b, 64), { color: "#000", opacity: 0, weight: 16 })
        .bindTooltip(
          "<strong>" + l.origin_iata + " → " + l.dest_iata + "</strong><br>" +
          l.product.replace("_", " ") + "<br>" +
          (l.typical_block_s ? "Typical flight " + cpDuration(l.typical_block_s) +
            (l.route_verified ? " (researched)" : " (estimate)") + "<br>" : "") +
          (l.payments_enabled ? "Payments enabled" : "Evidence only"), { sticky: true })
        .on("mouseover", () => line.setStyle({ weight: 4 }))
        .on("mouseout", () => line.setStyle({ weight: 2 }))
        .addTo(layer);
    });
    Object.keys(ap).forEach((k) => {
      if (!used.has(k)) return;
      const [lat, lng, a] = ap[k];
      bounds.push([lat, lng]);
      L.circleMarker([lat, lng], { radius: 5, color: surface, weight: 2, fillColor: cpToken("--ink"), fillOpacity: 1 })
        .bindTooltip(k, Object.assign({ permanent: true, className: "iata-label" }, LABEL[k] || LABEL._))
        .bindPopup("<strong>" + a.name + "</strong><br>" + a.city + ", " + a.country)
        .addTo(layer);
    });
    if (bounds.length) map.fitBounds(bounds, { padding: [24, 24] });
  }

  setTiles();
  fetch("/api/network").then((r) => r.json()).then((d) => { data = d; draw(); });
  document.addEventListener("cp:theme", () => { setTiles(); if (data) draw(); });
})();
