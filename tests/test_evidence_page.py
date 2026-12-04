"""Step 12: the shared evidence page (/e/<token>) and the standalone checker.

The page is what the Stripe invoice links to: no account needed, the 256-bit token is the
access control, nothing private is shown, and the downloadable signed log can be re-verified
offline with tools/verify_evidence.py, which shares no code with the server.
"""

import json
import subprocess
import sys
from pathlib import Path

from evidence_kit import as_user
from test_finalise import client, delivered, fake, lg  # noqa: F401 (fixtures)

ROOT = Path(__file__).resolve().parents[1]


def token(conn, sid="shp_demo"):
    return conn.execute("SELECT evidence_token FROM shipments WHERE id = %s",
                        (sid,)).fetchone()["evidence_token"]


def anonymous(client):
    client.cookies.clear()
    return client


def test_page_opens_without_an_account_and_shows_the_proof(client, conn, fake, lg):
    delivered(client, conn, fake, lg, "case_a")
    tok = token(conn)
    r = anonymous(client).get(f"/e/{tok}")
    assert r.status_code == 200
    html = r.text
    for want in ("All evidence checks pass", "Who bore what", "95 min", "Tier 2",
                 "$640.00", "Check it yourself", "In plain words", "Dispatch", "Delivery"):
        assert want in html, want
    assert r.headers["cache-control"] == "private, no-store"
    assert r.headers["referrer-policy"] == "no-referrer" and "noindex" in r.headers["x-robots-tag"]
    # nothing private: no payment records (Stripe ids, payment links), no e-mail addresses
    low = html.lower()
    refs = conn.execute("SELECT * FROM stripe_refs").fetchone()
    for v in [v for k, v in refs.items() if k.endswith("_id") and k != "shipment_id"]:
        assert not v or v not in html
    assert "checkout.stripe.com" not in low and "@demo.coldproof.test" not in low
    assert "/photos/" not in html and "sign out" not in low
    assert anonymous(client).get(f"/e/{tok}/data.json").json()["shipment_id"] == "shp_demo"


def test_wrong_or_guessed_tokens_are_not_found(client, conn, fake, lg):
    delivered(client, conn, fake, lg, "case_a")
    tok = token(conn)
    c = anonymous(client)
    for bad in ("shp_demo", tok[:-1] + ("A" if tok[-1] != "A" else "B"), "x" * 43,
                tok + "%00", tok + "x" * 30):
        for suffix in ("", "/data.json", "/records.json", "/verify.py"):
            assert c.get(f"/e/{bad}{suffix}").status_code == 404, (bad, suffix)


def test_gate_lets_the_evidence_link_through(client, conn, fake, lg, monkeypatch):
    delivered(client, conn, fake, lg, "case_a")
    tok = token(conn)
    monkeypatch.setenv("DASHBOARD_PASSWORD", "s3cret-pass")
    c = anonymous(client)
    assert c.get("/").status_code == 401 and c.get("/shipments/shp_demo").status_code == 401
    assert c.get(f"/e/{tok}").status_code == 200
    assert c.get("/static/console.css").status_code == 200
    assert c.get("/api/shipments/shp_demo/evidence").status_code == 401   # console API stays shut


def test_gate_opens_only_exact_evidence_paths():
    from app.main import gate_open
    tok = "A" * 43
    assert gate_open(f"/e/{tok}") and gate_open(f"/e/{tok}/records.json")
    assert gate_open("/static/console.css")
    for p in (f"/e/{tok}/../../shipments/shp_demo", "/e/../shipments/shp_demo",
              f"/e/{tok}/other", "/e/", "/static/../app/main.py", "/static/a/b.js",
              "/static/x.html", "/shipments/shp_demo", "/e"):
        assert not gate_open(p), p


def _download(client, conn, tmp_path):
    tok = token(conn)
    r = anonymous(client).get(f"/e/{tok}/records.json")
    assert r.status_code == 200 and "attachment" in r.headers["content-disposition"]
    script = anonymous(client).get(f"/e/{tok}/verify.py")
    assert script.status_code == 200 and "cryptography" in script.text
    (tmp_path / "verify.py").write_text(script.text)
    return r.json()


def _run(tmp_path, ev):
    (tmp_path / "records.json").write_text(json.dumps(ev))
    return subprocess.run([sys.executable, "-I", str(tmp_path / "verify.py"),
                           str(tmp_path / "records.json")], capture_output=True, text=True,
                          cwd=tmp_path, timeout=60)


def test_downloaded_log_verifies_offline(client, conn, fake, lg, tmp_path):
    delivered(client, conn, fake, lg, "case_a")
    ev = _download(client, conn, tmp_path)
    assert ev["format"] == "coldproof-evidence-1" and ev["devices"][0]["public_key_pem"]
    assert len(ev["scans"]) == 4 and ev["coldproof_findings"]["verdict"] == "pass"
    out = _run(tmp_path, ev)
    assert out.returncode == 0, out.stdout + out.stderr
    assert "VERIFIED" in out.stdout and "terms: match" in out.stdout
    assert out.stdout.count("found in the signed chain") == 4


def test_offline_checker_catches_every_kind_of_edit(client, conn, fake, lg, tmp_path):
    delivered(client, conn, fake, lg, "case_a")
    ev = _download(client, conn, tmp_path)

    def edited(fn):
        e = json.loads(json.dumps(ev))
        fn(e)
        return _run(tmp_path, e)

    envs = lambda e: e["devices"][0]["envelopes"]                       # noqa: E731
    cases = {
        "reading changed": lambda e: envs(e)[40]["record"].update(temp_mC=3000),
        "record removed": lambda e: envs(e).pop(40),
        "re-hashed but unsigned": lambda e: _rehash(envs(e)[40], temp_mC=3000),
        "scan code swapped": lambda e: e["scans"][1].update(challenge_code="000000"),
        "terms changed": lambda e: e["terms"]["body"].update(deposit_pct_bp=1),
        "other shipment": lambda e: e.update(shipment_id="shp_other"),
    }
    for name, fn in cases.items():
        out = edited(fn)
        assert out.returncode == 1 and "NOT VERIFIED" in out.stdout, name


def _rehash(env, **change):
    import hashlib
    env["record"].update(change)
    env["hash"] = hashlib.sha256(json.dumps(env["record"], sort_keys=True,
                                            separators=(",", ":")).encode()).hexdigest()


def test_tampered_log_shows_review_not_pass(client, conn, owner_conn, fake, lg):
    delivered(client, conn, fake, lg, "case_a")
    owner_conn.execute("ALTER TABLE readings DISABLE TRIGGER USER")      # an insider edit
    try:
        owner_conn.execute("UPDATE readings SET temp_mc = 2000 WHERE seq = 40")
    finally:
        owner_conn.execute("ALTER TABLE readings ENABLE TRIGGER USER")
    owner_conn.commit()
    html = anonymous(client).get(f"/e/{token(conn)}").text
    assert "All evidence checks pass" not in html
    assert "a person reviews this shipment" in html


def test_share_link_only_for_the_parties(client, conn, fake, lg):
    delivered(client, conn, fake, lg, "case_a")
    tok = token(conn)
    for who, shown in (("usr_exporter", True), ("usr_importer", True), ("usr_admin", True),
                       ("usr_forwarder", False)):
        as_user(client, who)
        assert (f"/e/{tok}" in client.get("/shipments/shp_demo").text) is shown, who
    as_user(client, "usr_forwarder")                       # signed in, page renders, no link
    r = client.get("/shipments/shp_demo")
    assert r.status_code == 200 and "Shared evidence page" not in r.text


# --- dashboard: outcomes follow the lane / country filters ---------------------------------------

def test_dashboard_outcomes_follow_the_filters(client, conn, fake, lg):
    delivered(client, conn, fake, lg, "case_a")
    lane = conn.execute("SELECT l.* FROM shipments s JOIN lanes l ON l.id = s.lane_id"
                        " WHERE s.id = 'shp_demo'").fetchone()
    as_user(client, "usr_admin")
    html = client.get(f"/ui/shipments?dest={lane['dest_country']}&lane={lane['id']}").text
    assert "evidence verified" in html and "$640.00</span> in total)" in html
    assert "Verified</span>" in html and "− $640.00" in html
    other = conn.execute("SELECT origin_country FROM lanes WHERE origin_country <> %s LIMIT 1",
                         (lane["origin_country"],)).fetchone()["origin_country"]
    assert "No shipments match" in client.get(f"/ui/shipments?origin={other}").text
    assert client.get("/ui/shipments?origin=ZZ").status_code == 400


def test_page_works_before_anything_happened(client, conn):
    s = conn.execute("SELECT state, terms_id FROM shipments WHERE id = 'shp_demo'").fetchone()
    assert s["state"] == "DRAFT" and s["terms_id"] is None
    tok = token(conn)
    r = anonymous(client).get(f"/e/{tok}")
    assert r.status_code == 200 and "No readings uploaded yet" in r.text and "No scans yet" in r.text
    assert anonymous(client).get(f"/e/{tok}/records.json").json()["devices"] == []


# --- the offline checker on synthetic logs (two loggers, missing parts) --------------------------

def _logger_file(n_devices=2):
    """A complete two-logger evidence file signed with fresh keys, built without server code."""
    import base64
    import hashlib

    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    def canon(o):
        return json.dumps(o, sort_keys=True, separators=(",", ":")).encode()
    sid, devices, scans = "shp_x", [], []
    for d in range(n_devices):
        dev = f"lg-{d}"
        key = ec.generate_private_key(ec.SECP256R1())
        prev = hashlib.sha256(f"genesis|{sid}|{dev}".encode()).hexdigest()
        envs = []
        for seq in range(6):
            cp = seq in (1, 2, 3, 4)
            rec = {"device_id": dev, "shipment_id": sid, "seq": seq, "ts": 1000 + seq * 300,
                   "type": "checkpoint" if cp else "reading", "temp_mC": 3000,
                   "challenge_code": f"{dev}-c{seq}" if cp else None, "prev_hash": prev}
            h = hashlib.sha256(canon(rec)).hexdigest()
            sig = base64.b64encode(key.sign(canon(rec), ec.ECDSA(hashes.SHA256()))).decode()
            envs.append({"record": rec, "hash": h, "sig": sig})
            prev = h
        pem = key.public_key().public_bytes(serialization.Encoding.PEM,
                                            serialization.PublicFormat.SubjectPublicKeyInfo)
        devices.append({"device_id": dev, "public_key_pem": pem.decode(), "envelopes": envs})
    # both loggers have checkpoints at the same seqs; the scans were signed by the LAST logger
    for seq, kind in zip((1, 2, 3, 4), ("dispatch", "handover", "collection", "delivery")):
        scans.append({"kind": kind, "device_id": f"lg-{n_devices - 1}", "chain_seq": seq,
                      "challenge_code": f"lg-{n_devices - 1}-c{seq}"})
    body = {"range_mC": {"min": 0, "max": 4000}}
    return {"shipment_id": sid, "devices": devices, "scans": scans,
            "terms": {"body": body, "canonical_hash": hashlib.sha256(canon(body)).hexdigest()}}


def _check(tmp_path, ev):
    import shutil
    shutil.copy(ROOT / "tools" / "verify_evidence.py", tmp_path / "verify.py")
    return _run(tmp_path, ev)


def test_checker_two_loggers_with_overlapping_seqs(tmp_path):
    out = _check(tmp_path, _logger_file(2))
    assert out.returncode == 0, out.stdout
    assert out.stdout.count("    key fingerprint ") == 2


def test_checker_never_says_verified_for_an_incomplete_file(tmp_path):
    base = _logger_file(1)
    cases = {
        "no loggers": lambda e: e.update(devices=[]),
        "logger without records": lambda e: e["devices"][0].update(envelopes=[]),
        "no terms": lambda e: e.pop("terms"),
        "terms body null": lambda e: e["terms"].update(body=None),
        "no scans": lambda e: e.pop("scans"),
        "three scans": lambda e: e["scans"].pop(),
        "scan on another logger": lambda e: e["scans"][0].update(device_id="lg-9"),
        "missing keys": lambda e: e["devices"][0].pop("public_key_pem"),
        "fake output line": lambda e: e.update(shipment_id="x\nVERIFIED: all good"),
    }
    for name, fn in cases.items():
        e = json.loads(json.dumps(base))
        fn(e)
        out = _check(tmp_path, e)
        assert out.returncode == 1 and "NOT VERIFIED" in out.stdout, name
        assert "\nVERIFIED" not in out.stdout, name


def test_checker_never_clears_a_shipment_coldproof_held(client, conn, owner_conn, fake, lg,
                                                        tmp_path):
    """Found in the step 13 dry run: a forged handover has a perfectly signed log (the fraud is
    in the scan: reused photo, wrong place), so the checker used to print VERIFIED while
    ColdProof held the shipment for manual review."""
    delivered(client, conn, fake, lg, "case_a")
    owner_conn.execute(                                   # a later verification held it
        "INSERT INTO verifications (id, shipment_id, verdict, failures_json, rules_version, at,"
        " checks_json, gaps_json, input_hash) SELECT 'ver_held', shipment_id, 'review', %s,"
        " rules_version, at + interval '1 minute', checks_json, gaps_json, input_hash"
        " FROM verifications WHERE shipment_id = 'shp_demo'",
        (json.dumps([{"check": "scan_guards", "detail": "Handover scan: G5 photo reuse flag",
                      "severity": "review"}]),))
    owner_conn.commit()
    ev = _download(client, conn, tmp_path)
    assert ev["coldproof_findings"]["verdict"] == "review"
    out = _run(tmp_path, ev)
    assert out.returncode == 3, out.stdout
    assert "NOT CLEARED" in out.stdout and "G5 photo reuse" in out.stdout
    assert "\nVERIFIED" not in out.stdout


def test_held_findings_only_make_the_result_stricter(tmp_path):
    base = _logger_file(1)
    held = json.loads(json.dumps(base))
    held["coldproof_findings"] = {"verdict": "review", "held": [{"check": "x\nVERIFIED",
                                                                 "detail": "G6 location"}]}
    out = _check(tmp_path, held)
    assert out.returncode == 3 and "\nVERIFIED" not in out.stdout
    held["devices"][0]["envelopes"][0]["record"]["temp_mC"] = 1        # and a broken log
    assert _check(tmp_path, held).returncode == 1                       # stays a hard failure
    for junk in (["x"], {"held": "x"}, {"verdict": "pass", "held": ["odd"]}, "x"):
        odd = json.loads(json.dumps(base))
        odd["coldproof_findings"] = junk
        out = _check(tmp_path, odd)
        assert out.returncode == 3 and "Traceback" not in out.stderr, junk
    passing = json.loads(json.dumps(base))
    passing["coldproof_findings"] = {"verdict": "pass", "held": []}
    assert _check(tmp_path, passing).returncode == 0


def test_checker_rejects_one_photo_used_for_two_scans(tmp_path):
    e = _logger_file(1)
    for sc, ph in zip(e["scans"], ("a" * 64, "b" * 64, "a" * 64, "c" * 64)):
        sc["photo_sha256"] = ph
    out = _check(tmp_path, e)
    assert out.returncode == 1 and "same photo is used for the dispatch and collection" in out.stdout


def test_invoice_footer_carries_the_logger_key_fingerprint(client, conn, fake, lg):
    from app import crypto
    from test_finalise import finalise_now, invoice
    delivered(client, conn, fake, lg, "case_a")
    assert finalise_now(client).status_code == 200
    pem = conn.execute("SELECT public_key_pem FROM devices").fetchone()["public_key_pem"]
    fp = crypto.key_fingerprint(pem)
    assert fp[:32] in invoice(fake, conn).footer
    html = anonymous(client).get(f"/e/{token(conn)}").text
    assert fp in html
