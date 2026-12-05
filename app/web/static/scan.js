// Live scan (HANDOFF 9.3). Phone key: WebCrypto ECDSA P-256, private key NON-extractable, kept in
// IndexedDB. The bundle is canonical JSON (sorted keys, no spaces, integers only) so the server
// re-builds the exact bytes the phone signed. Photos only from the in-app camera (no file input).
(function () {
  const app = document.getElementById("scan-app");
  if (!app) return;
  const sid = app.dataset.shipment, kind = app.dataset.kind, user = app.dataset.user;
  const ttl = Number(app.dataset.ttl), demo = app.dataset.demo === "true";
  const simulated = app.dataset.simulated === "true";
  const st = { phone: null, code: null, logger: null, photo: null, photoSha: null, fixes: [] };
  const $ = (id) => document.getElementById(id);

  function setState(step, text, tone) {
    const el = document.querySelector("#" + step + " .st-state");
    if (!el) return;
    el.textContent = text;
    el.className = "st-state " + (tone === "good" ? "chip good" : tone === "bad" ? "chip crit" : "muted");
  }
  function ready() {
    const missing = [];
    if (!st.phone) missing.push("phone key (step 1)");
    if (!st.code) missing.push("one-time code (step 2)");
    if (!st.logger) missing.push("logger signature (step 3)");
    if (!st.photo) missing.push("photo (step 4)");
    if (!simulated && st.fixes.length < 3) missing.push("location: " + st.fixes.length + " of 3 GPS fixes (step 5)");
    $("btn-send").disabled = missing.length > 0;
    if ($("send-missing")) $("send-missing").textContent = missing.length ? "Still needed: " + missing.join(" · ") : "Ready to send.";
  }

  // --- canonical JSON (must match app/canonical.py byte for byte) ---------------------------
  function canon(v) {
    if (v === null) return "null";
    if (Array.isArray(v)) return "[" + v.map(canon).join(",") + "]";
    if (typeof v === "object") {
      return "{" + Object.keys(v).sort().map((k) => JSON.stringify(k) + ":" + canon(v[k])).join(",") + "}";
    }
    if (typeof v === "number") {
      if (!Number.isInteger(v)) throw new Error("float in bundle");
      return String(v);
    }
    if (typeof v === "boolean") return String(v);
    return JSON.stringify(v);
  }
  const hex = (buf) => Array.from(new Uint8Array(buf)).map((b) => b.toString(16).padStart(2, "0")).join("");
  const b64 = (buf) => btoa(String.fromCharCode(...new Uint8Array(buf)));

  async function api(path, body) {
    const r = await fetch(path, { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body), credentials: "same-origin" });
    const d = await r.json().catch(() => ({ detail: "HTTP " + r.status }));
    if (!r.ok) throw new Error(d.detail || ("HTTP " + r.status));
    return d;
  }

  // --- 1. phone key in IndexedDB ------------------------------------------------------------
  function idb() {
    return new Promise((res, rej) => {
      const r = indexedDB.open("coldproof", 1);
      r.onupgradeneeded = () => r.result.createObjectStore("keys");
      r.onsuccess = () => res(r.result);
      r.onerror = () => rej(r.error);
    });
  }
  async function kv(op, key, val) {
    const db = await idb();
    return new Promise((res, rej) => {
      const store = db.transaction("keys", op === "get" ? "readonly" : "readwrite").objectStore("keys");
      const q = op === "get" ? store.get(key) : store.put(val, key);
      q.onsuccess = () => res(q.result);
      q.onerror = () => rej(q.error);
    });
  }
  async function phoneKey() {
    const slot = "phone:" + user;
    let rec = await kv("get", slot);
    if (!rec) {
      const kp = await crypto.subtle.generateKey({ name: "ECDSA", namedCurve: "P-256" }, false, ["sign", "verify"]);
      rec = { privateKey: kp.privateKey, publicKey: kp.publicKey };
    }
    const jwk = await crypto.subtle.exportKey("jwk", rec.publicKey);
    const r = await api("/scanner-devices", { public_key_jwk: { kty: jwk.kty, crv: jwk.crv, x: jwk.x, y: jwk.y } });
    rec.id = r.scanner_device_id;
    await kv("put", slot, rec);
    return rec;
  }
  if (!window.isSecureContext || !crypto.subtle) {
    setState("st-key", "needs HTTPS", "bad");
    return;
  }
  phoneKey().then((rec) => { st.phone = rec; setState("st-key", "registered", "good"); ready(); })
    .catch((e) => setState("st-key", e.message, "bad"));

  // --- 2. one-time code ---------------------------------------------------------------------
  let timer = null;
  $("btn-code").addEventListener("click", async () => {
    try {
      const r = await api("/scans/challenge", { shipment_id: sid, kind });
      st.code = r.code; st.logger = null;
      $("code").textContent = r.code;
      let left = ttl;
      clearInterval(timer);
      timer = setInterval(() => {
        left -= 1;
        setState("st-code", left > 0 ? left + " s left" : "expired, get a new code", left > 0 ? "" : "bad");
        if (left <= 0) { clearInterval(timer); st.code = null; ready(); }
      }, 1000);
      if ($("btn-logger")) $("btn-logger").disabled = false;
      setState("st-logger", "waiting");
      ready();
    } catch (e) { setState("st-code", e.message, "bad"); }
  });

  // --- 3. logger signs the code (demo: server-side script logger) ---------------------------
  if ($("btn-logger")) $("btn-logger").addEventListener("click", async () => {
    try {
      st.logger = await api("/logger-sim/sign-challenge", { shipment_id: sid, code: st.code });
      setState("st-logger", "signed, seq " + st.logger.record.seq, "good");
      ready();
    } catch (e) { setState("st-logger", e.message, "bad"); }
  });

  // --- 4. in-app camera only ----------------------------------------------------------------
  let stream = null;
  $("btn-cam").addEventListener("click", async () => {
    try {
      stream = await navigator.mediaDevices.getUserMedia({ video: { facingMode: "environment" }, audio: false });
      const v = $("video");
      v.srcObject = stream; v.hidden = false; $("shot").hidden = true;
      await v.play();
      $("btn-shot").disabled = false;
      setState("st-photo", "camera on");
    } catch (e) { setState("st-photo", "camera: " + e.message, "bad"); }
  });
  $("btn-shot").addEventListener("click", () => {
    const v = $("video"), c = $("canvas");
    c.width = v.videoWidth; c.height = v.videoHeight;
    c.getContext("2d").drawImage(v, 0, 0);
    c.toBlob(async (blob) => {
      st.photo = blob;
      st.photoSha = hex(await crypto.subtle.digest("SHA-256", await blob.arrayBuffer()));
      $("shot").src = URL.createObjectURL(blob); $("shot").hidden = false; v.hidden = true;
      if (stream) stream.getTracks().forEach((t) => t.stop());
      setState("st-photo", "captured " + Math.round(blob.size / 1024) + " KB", "good");
      ready();
    }, "image/jpeg", 0.85);
  });

  // --- 5. live GPS trace --------------------------------------------------------------------
  if (simulated) setState("st-gps", "simulated (admin)", "good");
  ready();
  if ($("btn-gps")) $("btn-gps").addEventListener("click", () => {
    st.fixes = [];
    setState("st-gps", "listening…");
    const watch = navigator.geolocation.watchPosition((p) => {
      st.fixes.push({ lat_e7: Math.round(p.coords.latitude * 1e7), lng_e7: Math.round(p.coords.longitude * 1e7),
        accuracy_m: Math.round(p.coords.accuracy), t_ms: Math.round(p.timestamp) });
      setState("st-gps", st.fixes.length + " fixes, ±" + Math.round(p.coords.accuracy) + " m", st.fixes.length >= 3 ? "good" : "");
      ready();
    }, (e) => setState("st-gps", "GPS: " + e.message, "bad"), { enableHighAccuracy: true, maximumAge: 0, timeout: 20000 });
    setTimeout(() => {
      navigator.geolocation.clearWatch(watch);
      if (st.fixes.length < 3) setState("st-gps", "only " + st.fixes.length + " fix(es): tap Start GPS again near a window", "bad");
    }, 20000);
  });

  // --- 6. sign the bundle and send ----------------------------------------------------------
  $("btn-send").addEventListener("click", async () => {
    $("btn-send").disabled = true;
    try {
      const awb = $("awb") ? $("awb").value.trim() || null : null;
      const seal = $("seal") ? $("seal").value.trim() || null : null;
      const bundle = {
        shipment_id: sid, kind, code: st.code, photo_sha256: st.photoSha,
        scanner_device_id: st.phone.id,
        location: { source: simulated ? "simulated" : "device_gps", fixes: simulated ? [] : st.fixes.slice(-20) },
        logger: st.logger, awb_number: awb, seal_number: seal,
      };
      const text = canon(bundle);
      const sig = await crypto.subtle.sign({ name: "ECDSA", hash: "SHA-256" }, st.phone.privateKey,
        new TextEncoder().encode(text));
      const fd = new FormData();
      fd.append("bundle", text);
      fd.append("bundle_sig", b64(sig));
      fd.append("photo", st.photo, "scan.jpg");
      const r = await fetch("/scans", { method: "POST", body: fd, credentials: "same-origin" });
      const d = await r.json();
      if (!r.ok) throw new Error(d.detail || ("HTTP " + r.status));
      setState("st-send", "recorded", "good");
      const sig_rows = (d.integrity.signals || []).map((s) =>
        "<li><span class='chip " + (s.result === "pass" ? "good" : s.result === "flag" ? "warn" : "crit") + "'>" +
        s.code + "</span> " + s.reason.replace(/[<>&]/g, "") + "</li>").join("");
      $("result").innerHTML = "<p>Scan recorded. Chain seq " + d.chain_seq + ", geofence <b>" + d.geofence.result +
        "</b>, location integrity <b>" + d.integrity.result + "</b>.</p><ul class='sig-list'>" + sig_rows +
        "</ul><p><a class='btn' href='/shipments/" + encodeURIComponent(sid) + "'>Open shipment</a></p>";
    } catch (e) {
      setState("st-send", e.message, "bad");
      $("btn-send").disabled = false;
    }
  });
})();
