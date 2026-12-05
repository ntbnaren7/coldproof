// Geofence map: verified/unverified footprints + an interactive probe that calls the real
// geofence code path (/api/geofence/check) for a tapped GPS fix.
(function () {
  const el = document.getElementById("place-map");
  if (!el || !window.L) return;
  const map = L.map(el, { scrollWheelZoom: true });
  let tiles = null, fc = null, fcLayer = null, probeLayer = L.layerGroup().addTo(map), last = null;
  const byId = {};

  function setTiles() {
    if (tiles) map.removeLayer(tiles);
    el.classList.toggle("map-dark", cpIsDark());
    tiles = L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
      attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors',
      maxZoom: 19,
    }).addTo(map);
  }

  function drawPlaces() {
    if (fcLayer) map.removeLayer(fcLayer);
    const accent = cpToken("--accent"), muted = cpToken("--ink-3");
    fcLayer = L.geoJSON(fc, {
      style: (f) => f.properties.verified
        ? { color: accent, weight: 2, fillColor: accent, fillOpacity: 0.15 }
        : { color: muted, weight: 2, dashArray: "5 5", fillOpacity: 0.04 },
      onEachFeature: (f, layer) => {
        const p = f.properties;
        byId[p.id] = layer;
        layer.bindPopup("<strong>" + p.name + "</strong><br>" +
          (p.verified ? "Verified" : "Unverified: never used") + " · margin " + p.buffer_m + " m<br>" +
          "<span style='font-family:var(--mono);font-size:12px'>osm " + p.source_ref + "</span>");
      },
    }).addTo(map);
    // Clicks on polygons should still probe; popups open on the jump list instead.
    fcLayer.eachLayer((l) => l.on("click", (e) => {
      // In place mode, tapping a footprint selects that place before testing the fix.
      if (document.getElementById("probe-mode").value === "place") {
        document.getElementById("place-jump").value = l.feature.properties.id;
      }
      probe(e.latlng); L.DomEvent.stop(e);
    }));
  }

  function focus(id) {
    const l = byId[id];
    if (l) map.fitBounds(l.getBounds(), { maxZoom: 17, padding: [60, 60] });
  }

  const resEl = document.getElementById("probe-result");
  const acc = document.getElementById("probe-acc");
  const accVal = document.getElementById("acc-val");
  acc.addEventListener("input", () => { accVal.textContent = acc.value + " m"; if (last) probe(last); });
  const modeEl = document.getElementById("probe-mode");
  function syncMode() {
    document.querySelectorAll("[data-mode]").forEach((n) => { n.hidden = n.dataset.mode !== modeEl.value; });
  }
  modeEl.addEventListener("change", () => { syncMode(); if (last) probe(last); });
  syncMode();
  ["probe-kind", "probe-shipment", "probe-awb", "place-jump"].forEach((id) =>
    document.getElementById(id).addEventListener("change", () => last && probe(last)));

  function esc(s) { const d = document.createElement("div"); d.textContent = s; return d.innerHTML; }

  const tone = { pass: ["good", "Pass", "M20 6 9 17l-5-5"], flag: ["warn", "Flag for review", "M12 9v4M12 17h.01"], fail: ["crit", "Fail", "M18 6 6 18M6 6l12 12"] };

  function probe(latlng) {
    last = latlng;
    const byPlace = modeEl.value === "place";
    const body = {
      shipment_id: byPlace ? null : document.getElementById("probe-shipment").value,
      place_id: byPlace ? document.getElementById("place-jump").value : null,
      kind: document.getElementById("probe-kind").value,
      lat_e7: Math.round(latlng.lat * 1e7), lng_e7: Math.round(latlng.lng * 1e7),
      accuracy_m: parseInt(acc.value, 10),
      awb: document.getElementById("probe-awb").value || null,
    };
    fetch("/api/geofence/check", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) })
      .then((r) => r.json().then((j) => ({ ok: r.ok, j })))
      .then(({ ok, j }) => {
        probeLayer.clearLayers();
        resEl.classList.remove("is-empty");
        if (!ok) { resEl.innerHTML = "<div class='pr-head'><span class='chip crit'>Error</span></div><p class='pr-reason'>" + esc(JSON.stringify(j.detail || j)) + "</p>"; return; }
        const t = tone[j.result];
        const color = { pass: cpToken("--good"), flag: cpToken("--warn"), fail: cpToken("--crit") }[j.result];
        L.circle(latlng, { radius: body.accuracy_m, color, weight: 2, fillColor: color, fillOpacity: 0.18 }).addTo(probeLayer);
        L.circleMarker(latlng, { radius: 4, color: cpToken("--surface"), weight: 2, fillColor: color, fillOpacity: 1 }).addTo(probeLayer);
        const row = (k, v, cls) => "<div><dt>" + k + "</dt><dd class='" + cls + "'>" + v + "</dd></div>";
        resEl.innerHTML =
          "<div class='pr-head'><span class='chip " + t[0] + "'><svg viewBox='0 0 24 24' fill='none' stroke='currentColor' stroke-width='2' stroke-linecap='round'><path d='" + t[2] + "'/></svg>" + t[1] + "</span></div>" +
          "<p class='pr-reason'>" + esc(j.reason) + "</p>" +
          "<dl class='pr-rows'>" +
          row("Distance to footprint", j.distance_m == null ? "—" : j.distance_m + " m", "num") +
          row("Expected places", j.expected_places.length ? j.expected_places.map(esc).join("<br>") : "none verified", "mono") +
          row("Fix", latlng.lat.toFixed(6) + ", " + latlng.lng.toFixed(6) + " ±" + body.accuracy_m + " m", "mono") +
          "</dl>";
      })
      .catch((err) => {
        probeLayer.clearLayers();
        resEl.classList.remove("is-empty");
        resEl.innerHTML = "<div class='pr-head'><span class='chip crit'>Error</span></div><p class='pr-reason'>" +
          "The geofence check did not respond. Tap the map to try again.</p>";
        console.error("geofence probe failed", err);
      });
  }

  map.on("click", (e) => probe(e.latlng));
  document.getElementById("place-jump").addEventListener("change", (e) => focus(e.target.value));
  document.querySelectorAll("[data-place]").forEach((a) => a.addEventListener("click", (e) => {
    e.preventDefault(); focus(a.dataset.place); el.scrollIntoView({ behavior: "smooth", block: "center" });
  }));

  setTiles();
  fetch("/api/places").then((r) => r.json()).then((d) => {
    fc = d; drawPlaces(); focus(document.getElementById("place-jump").value);
  });
  document.addEventListener("cp:theme", () => { setTiles(); if (fc) drawPlaces(); });
})();
