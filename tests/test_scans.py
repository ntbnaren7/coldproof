"""Step 7: live scans (G1-G4, G6, G11, G13) through HTTP + the database.

Acceptance (HANDOFF 17 step 4): reused code rejected; code older than 120 s rejected; wrong
party rejected; server time stored regardless of the phone clock. Plus the bundle, phone key,
logger binding, photo, AWB, simulation and sign-in rules.
"""

import base64
import hashlib
import os
import time

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from fastapi.testclient import TestClient

from app import auth, demo_location, reference
from app.canonical import canonical
from app.ingest import readings as ing
from app.main import app
from evidence_kit import as_user, camera_jpeg
from logger_sim.device import Logger
from test_ingest import count

PARTY = {"dispatch": "usr_exporter", "handover": "usr_forwarder",
         "collection": "usr_importer", "delivery": "usr_importer"}
AWB = "176-12345675"


class Phone:
    """A phone: P-256 key, public JWK, WebCrypto-style (r||s) signatures."""

    def __init__(self):
        self.key = ec.generate_private_key(ec.SECP256R1())
        n = self.key.public_key().public_numbers()
        b = lambda i: base64.urlsafe_b64encode(i.to_bytes(32, "big")).rstrip(b"=").decode()  # noqa
        self.jwk = {"kty": "EC", "crv": "P-256", "x": b(n.x), "y": b(n.y)}
        self.id = None

    def sign(self, data: bytes) -> str:
        r, s = decode_dss_signature(self.key.sign(data, ec.ECDSA(hashes.SHA256())))
        return base64.b64encode(r.to_bytes(32, "big") + s.to_bytes(32, "big")).decode()


@pytest.fixture
def world(conn, tmp_path, monkeypatch):
    """Demo shipment with a paired logger that has been logging, deposit paid."""
    monkeypatch.setenv("LOGGER_HOME", str(tmp_path))
    monkeypatch.setenv("PHOTO_DIR", str(tmp_path / "photos"))
    lg = Logger("lg-0007", base=tmp_path)
    lg.init()
    ing.register_device(conn, "lg-0007", lg.public_key(), "test")
    ing.pair_device(conn, "shp_demo", "lg-0007", "core", "test")
    lg.start("shp_demo")
    now = int(time.time())
    for i in range(6):
        lg.read("shp_demo", 2500 + i * 20, now - 1800 + i * 300)
    ing.ingest(conn, "shp_demo", "lg-0007", lg.envelopes("shp_demo"))
    conn.execute("UPDATE shipments SET state = 'DEPOSIT_PAID' WHERE id = 'shp_demo'")
    conn.commit()
    return {"lg": lg, "client": TestClient(app), "phones": {}}


def phone_for(world, user_id):
    c = as_user(world["client"], user_id)
    if user_id not in world["phones"]:
        p = Phone()
        r = c.post("/scanner-devices", json={"public_key_jwk": p.jwk})
        assert r.status_code == 200, r.text
        p.id = r.json()["scanner_device_id"]
        world["phones"][user_id] = p
    return c, world["phones"][user_id]


def fixes_at(conn, kind, *, t_end_ms=None, awb=None):
    s = conn.execute("SELECT * FROM shipments WHERE id = 'shp_demo'").fetchone()
    place = reference.expected_places(conn, s, kind, awb or s["awb_number"])[0]
    return demo_location.trace(place, t_end_ms or int(time.time() * 1000) - 500, seed=3)


def scan(world, conn, kind, *, user=None, code=None, sign_code=None, photo=None, fixes=None,
         source="device_gps", awb=AWB, tamper=None, sig_override=None, phone_user=None):
    user = user or PARTY[kind]
    c, phone = phone_for(world, phone_user or user)
    as_user(c, user)
    if code is None:
        r = c.post("/scans/challenge", json={"shipment_id": "shp_demo", "kind": kind})
        assert r.status_code == 200, r.text
        code = r.json()["code"]
    env = world["lg"].sign_challenge("shp_demo", sign_code or code, int(time.time()))
    photo = photo if photo is not None else camera_jpeg()
    bundle = {
        "shipment_id": "shp_demo", "kind": kind, "code": code,
        "photo_sha256": hashlib.sha256(photo).hexdigest(), "scanner_device_id": phone.id,
        "location": {"source": source,
                     "fixes": [] if source == "simulated" else
                     (fixes if fixes is not None else fixes_at(conn, kind, awb=awb))},
        "logger": env, "awb_number": awb if kind == "handover" else None, "seal_number": None,
    }
    if tamper:
        tamper(bundle)
    text = canonical(bundle).decode()
    sig = sig_override or phone.sign(canonical(bundle))
    r = c.post("/scans", data={"bundle": text, "bundle_sig": sig},
               files={"photo": ("scan.jpg", photo, "image/jpeg")})
    return r, code


def state(conn):
    return conn.execute("SELECT state FROM shipments WHERE id='shp_demo'").fetchone()["state"]


# --- the happy path --------------------------------------------------------------------------

def test_four_live_scans_move_the_shipment_to_delivered(world, conn):
    for kind, after in [("dispatch", "IN_EXPORTER_LEG"), ("handover", "IN_CARRIER_LEG"),
                        ("collection", "IN_IMPORTER_LEG"), ("delivery", "DELIVERED")]:
        r, _ = scan(world, conn, kind)
        assert r.status_code == 200, (kind, r.text)
        assert r.json()["geofence"]["result"] == "pass", (kind, r.json()["geofence"])
        assert state(conn) == after
    cps = {c["kind"]: c for c in conn.execute("SELECT * FROM checkpoints")}
    assert set(cps) == {"dispatch", "handover", "collection", "delivery"}
    assert cps["handover"]["awb_number"] == AWB
    assert conn.execute("SELECT awb_number FROM shipments").fetchone()["awb_number"] == AWB
    assert all(c["location_source"] == "device_gps" for c in cps.values())
    # Logger checkpoint records were ingested into the chain with the scans.
    assert count(conn, "readings", "type = 'checkpoint'") == 4
    # G11: both parties got every head at once.
    assert count(conn, "outbox", "kind = 'scan_head'") == 8
    mail = conn.execute("SELECT body FROM outbox WHERE to_party = 'importer'"
                        " ORDER BY at LIMIT 1").fetchone()["body"]
    assert cps["dispatch"]["chain_head"] in mail
    assert count(conn, "guardrail_results", "guardrail = 'G1' AND result = 'pass'") == 4
    assert count(conn, "audit_log", "action = 'scan.recorded'") == 4


# --- G1 one-time code -------------------------------------------------------------------------

def test_reused_code_is_rejected(world, conn):
    r, code = scan(world, conn, "dispatch")
    assert r.status_code == 200
    conn.execute("UPDATE shipments SET state = 'DEPOSIT_PAID'")       # try to scan again
    conn.commit()
    r2, _ = scan(world, conn, "dispatch", code=code)
    assert r2.status_code == 409 and r2.json()["code"] == "code_used"
    assert count(conn, "audit_log", "action = 'scan.rejected'") == 1


def test_code_older_than_120_seconds_is_rejected(world, conn, owner_conn):
    c, _ = phone_for(world, "usr_exporter")
    code = c.post("/scans/challenge", json={"shipment_id": "shp_demo",
                                            "kind": "dispatch"}).json()["code"]
    owner_conn.execute("UPDATE scan_challenges SET issued_at = now() - interval '10 minutes',"
                       " expires_at = now() - interval '8 minutes' WHERE code = %s", (code,))
    r, _ = scan(world, conn, "dispatch", code=code)
    assert r.status_code == 410 and r.json()["code"] == "code_expired"
    assert state(conn) == "DEPOSIT_PAID" and count(conn, "checkpoints") == 0


def test_code_issued_to_someone_else_is_rejected(world, conn):
    c, _ = phone_for(world, "usr_exporter")
    code = c.post("/scans/challenge", json={"shipment_id": "shp_demo",
                                            "kind": "dispatch"}).json()["code"]
    # A second exporter account would be needed for the same party; use the code for another
    # kind instead: still not issued for this scan.
    conn.execute("UPDATE shipments SET state = 'IN_EXPORTER_LEG'")
    conn.commit()
    r, _ = scan(world, conn, "handover", code=code)
    assert r.status_code == 403 and r.json()["code"] == "code_not_yours"


# --- G13 party --------------------------------------------------------------------------------

@pytest.mark.parametrize("kind, wrong", [("dispatch", "usr_importer"),
                                         ("dispatch", "usr_forwarder"),
                                         ("handover", "usr_exporter")])
def test_wrong_party_cannot_get_a_code(world, conn, kind, wrong):
    if kind == "handover":
        conn.execute("UPDATE shipments SET state = 'IN_EXPORTER_LEG'")
        conn.commit()
    c, _ = phone_for(world, wrong)
    r = c.post("/scans/challenge", json={"shipment_id": "shp_demo", "kind": kind})
    assert r.status_code == 403 and r.json()["code"] == "wrong_party"


def test_wrong_party_cannot_submit_with_someone_elses_code(world, conn):
    c, _ = phone_for(world, "usr_exporter")
    code = c.post("/scans/challenge", json={"shipment_id": "shp_demo",
                                            "kind": "dispatch"}).json()["code"]
    r, _ = scan(world, conn, "dispatch", user="usr_importer", code=code)
    assert r.status_code == 403 and r.json()["code"] == "wrong_party"


def test_scan_not_due_yet(world, conn):
    c, _ = phone_for(world, "usr_importer")
    r = c.post("/scans/challenge", json={"shipment_id": "shp_demo", "kind": "delivery"})
    assert r.status_code == 409 and r.json()["code"] == "wrong_state"


def test_signed_out_cannot_scan(world, conn):
    anon = TestClient(app)
    assert anon.post("/scans/challenge", json={"shipment_id": "shp_demo",
                                               "kind": "dispatch"}).status_code == 401


# --- G3 server time ---------------------------------------------------------------------------

def test_server_time_is_stored_whatever_the_phone_clock_says(world, conn):
    day_ago = int(time.time() * 1000) - 86_400_000
    r, _ = scan(world, conn, "dispatch", fixes=fixes_at(conn, "dispatch", t_end_ms=day_ago))
    assert r.status_code == 200
    cp = conn.execute("SELECT server_received_at, integrity_json FROM checkpoints").fetchone()
    assert abs(cp["server_received_at"].timestamp() - time.time()) < 60
    s5 = next(s for s in cp["integrity_json"]["signals"] if s["code"] == "S5")
    assert s5["result"] == "fail"                    # stale trace: flagged, never trusted


# --- bundle, phone key, logger binding, photo -------------------------------------------------

def test_bundle_signature_must_verify(world, conn):
    other = Phone()
    r, _ = scan(world, conn, "dispatch", sig_override=other.sign(b"something else"))
    assert r.status_code == 403 and r.json()["code"] == "bad_bundle_sig"


def test_photo_must_be_the_one_signed(world, conn):
    r, _ = scan(world, conn, "dispatch",
                tamper=lambda b: b.update(photo_sha256="0" * 64))
    assert r.status_code == 422 and r.json()["code"] == "photo_mismatch"
    r, _ = scan(world, conn, "dispatch", photo=b"GIF89a" + os.urandom(100))
    assert r.status_code == 422 and r.json()["code"] == "bad_photo"


def test_logger_must_sign_this_scans_code(world, conn):
    r, _ = scan(world, conn, "dispatch", sign_code="ZZZZZZ")
    assert r.status_code == 422 and r.json()["code"] == "logger_code"


def test_altered_logger_record_is_refused(world, conn):
    r, _ = scan(world, conn, "dispatch",
                tamper=lambda b: b["logger"]["record"].update(temp_mC=1000))
    assert r.status_code == 422 and r.json()["code"] == "logger_bad"


def test_phone_key_must_be_yours(world, conn):
    phone_for(world, "usr_exporter")
    r, _ = scan(world, conn, "dispatch", user="usr_exporter", phone_user="usr_importer")
    assert r.status_code == 403 and r.json()["code"] == "bad_phone"


def test_private_jwk_and_foreign_keys_refused(world, conn):
    c, p = phone_for(world, "usr_exporter")
    d = p.key.private_numbers().private_value.to_bytes(32, "big")
    r = c.post("/scanner-devices", json={"public_key_jwk": {
        **p.jwk, "d": base64.urlsafe_b64encode(d).rstrip(b"=").decode()}})
    assert r.status_code == 422 and "PRIVATE" in r.json()["detail"]
    as_user(c, "usr_importer")                          # same key, another user
    assert c.post("/scanner-devices", json={"public_key_jwk": p.jwk}).status_code == 409
    assert c.post("/scanner-devices", json={"public_key_jwk": {**p.jwk, "crv": "P-384"}}
                  ).status_code == 422


def test_handover_needs_a_valid_awb(world, conn):
    scan(world, conn, "dispatch")
    at_cok = fixes_at(conn, "handover", awb=AWB)
    r, _ = scan(world, conn, "handover", awb="176-12345674", fixes=at_cok)   # bad check digit
    assert r.status_code == 422 and r.json()["code"] == "bad_awb"
    r, _ = scan(world, conn, "handover", awb=None, fixes=at_cok)
    assert r.status_code == 422 and r.json()["code"] == "bad_awb"


def test_exact_photo_reuse_is_flagged(world, conn):
    photo = camera_jpeg()
    assert scan(world, conn, "dispatch", photo=photo)[0].status_code == 200
    r, _ = scan(world, conn, "handover", photo=photo)
    assert r.status_code == 200 and r.json()["photo_reused"] is True
    assert count(conn, "guardrail_results", "guardrail = 'G5' AND result = 'flag'") == 1


def test_too_fast_between_ground_scans_fails_s7(world, conn):
    scan(world, conn, "dispatch")                       # packhouse in Aroor
    r, _ = scan(world, conn, "handover")               # COK cargo seconds later
    s7 = next(s for s in r.json()["integrity"]["signals"] if s["code"] == "S7")
    assert s7["result"] == "fail"
    assert count(conn, "guardrail_results", "guardrail = 'G6' AND result = 'fail'") == 1


def test_off_site_scan_is_geofence_fail_not_rejected(world, conn):
    far = [{"lat_e7": 285_562_000 + i * 30, "lng_e7": 772_100_000 + i * 20, "accuracy_m": 9 + i,
            "t_ms": int(time.time() * 1000) - 6000 + i * 1500} for i in range(5)]   # Delhi
    r, _ = scan(world, conn, "dispatch", fixes=far)
    assert r.status_code == 200 and r.json()["geofence"]["result"] == "fail"


# --- demo simulation ------------------------------------------------------------------------

def test_simulated_location_needs_an_admin_armed_grant(world, conn, monkeypatch):
    import dataclasses

    from app.scans import service
    monkeypatch.setattr(service, "settings", dataclasses.replace(service.settings, demo_mode=True))
    r, _ = scan(world, conn, "dispatch", source="simulated")
    assert r.status_code == 403 and r.json()["code"] == "simulation_refused"
    c = as_user(world["client"], "usr_exporter")
    assert c.post("/admin/simulation", data={"shipment_id": "shp_demo", "kind": "dispatch"},
                  follow_redirects=False).status_code == 403             # not an admin
    as_user(c, "usr_admin")
    assert c.post("/admin/simulation", data={"shipment_id": "shp_demo", "kind": "dispatch"},
                  follow_redirects=False).status_code == 303
    r, _ = scan(world, conn, "dispatch", source="simulated")             # the exporter scans
    assert r.status_code == 200, r.text
    assert r.json()["integrity"]["simulated"] is True
    cp = conn.execute("SELECT * FROM checkpoints").fetchone()
    assert cp["location_source"] == "simulated" and cp["simulation_grant_id"]
    assert cp["user_id"] == "usr_exporter"                               # right party (G13)
    assert count(conn, "simulation_grants", "used_at IS NOT NULL") == 1


def test_simulation_cannot_be_armed_outside_demo(world, conn, owner_conn):
    c = as_user(world["client"], "usr_admin")
    r = c.post("/admin/simulation", data={"shipment_id": "shp_demo", "kind": "dispatch"},
               follow_redirects=False)
    assert "err=" in r.headers["location"]                               # DEMO_MODE off
    import psycopg
    from app.models.shipments import create_shipment
    create_shipment(conn, exporter_id="exp_demo", importer_id="imp_demo", goods_value_minor=1,
                    currency="usd", actor="t", shipment_id="shp_real")
    conn.commit()
    with pytest.raises(psycopg.errors.RaiseException):                   # the DB refuses too
        owner_conn.execute("INSERT INTO simulation_grants (id, shipment_id, kind, place_id,"
                           " granted_by, expires_at) VALUES ('x', 'shp_real', 'dispatch',"
                           " 'plc_demo_packhouse', 'usr_admin', now())")


# --- sign-in --------------------------------------------------------------------------------

def test_login_logout_and_tampered_session(conn):
    c = TestClient(app)
    r = c.post("/login", data={"email": "exporter@demo.coldproof.test", "password": "wrong"},
               follow_redirects=False)
    assert r.status_code == 200 and "wrong" in r.text and auth.COOKIE not in r.cookies
    r = c.post("/login", data={"email": "EXPORTER@demo.coldproof.test",
                               "password": "demo-pass-for-tests", "next": "//evil.example/x"},
               follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/scan"   # no open redirect
    assert "httponly" in r.headers["set-cookie"].lower()
    assert "Signed in as" in c.get("/scan").text
    uid, exp, sig = c.cookies.get(auth.COOKIE).rsplit(".", 2)
    c.cookies.clear()                      # replace, not add: send only the forged cookie
    c.cookies.set(auth.COOKIE, f"usr_admin.{exp}.{sig}")                # forged user id
    assert c.get("/scan", follow_redirects=False).status_code == 303
    assert auth.read_session(auth.make_session("usr_x", now=1), now=10**10) is None   # expired


def test_scan_page_renders_for_the_party(world, conn):
    c, _ = phone_for(world, "usr_exporter")
    html = c.get("/scan/shp_demo").text
    assert "Dispatch scan" in html and 'id="scan-app"' in html and 'type="file"' not in html
    assert "shp_demo" in c.get("/scan").text


def test_awb_with_unknown_airline_prefix_is_refused(world, conn):
    """123-12345675 passes the mod-7 check (serial only) but 123 is no known airline."""
    scan(world, conn, "dispatch")
    at_cok = fixes_at(conn, "handover", awb=AWB)
    r, _ = scan(world, conn, "handover", awb="123-12345675", fixes=at_cok)
    assert r.status_code == 422 and r.json()["code"] == "unknown_airline"
    assert conn.execute("SELECT awb_number FROM shipments").fetchone()["awb_number"] is None


def test_failed_scan_safeguard_sends_the_delivered_shipment_to_review(world, conn):
    from app.verifier import service as vs
    for kind in ("dispatch", "handover", "collection", "delivery"):
        assert scan(world, conn, kind)[0].status_code == 200
    report, vid = vs.run(conn, "shp_demo", "test")      # handover seconds after dispatch: S7
    conn.commit()
    assert report.checks["scan_guards"] == "review"
    assert any("S7" in f.detail for f in report.findings)
    assert state(conn) == "MANUAL_REVIEW"


def test_admin_runs_final_verification_from_the_page(world, conn):
    for kind in ("dispatch", "handover", "collection", "delivery"):
        scan(world, conn, kind)
    c = as_user(world["client"], "usr_importer")
    r = c.post("/ui/shipments/shp_demo/verify", follow_redirects=False)
    assert "err=" in r.headers["location"] and state(conn) == "DELIVERED"
    as_user(c, "usr_admin")
    assert "Run final verification" in c.get("/shipments/shp_demo").text
    r = c.post("/ui/shipments/shp_demo/verify", follow_redirects=False)
    assert "manual+review" in r.headers["location"] or "manual%20review" in r.headers["location"]
    assert state(conn) == "MANUAL_REVIEW"



# --- review fixes ---------------------------------------------------------------------------

def test_only_the_assigned_forwarder_can_hand_over(world, conn):
    scan(world, conn, "dispatch")
    conn.execute("INSERT INTO users (id, email, party, org_id) VALUES ('usr_fwd2',"
                 " 'other@forwarder.test', 'forwarder', 'fwd_other')")
    conn.commit()
    c, _ = phone_for(world, "usr_fwd2")
    r = c.post("/scans/challenge", json={"shipment_id": "shp_demo", "kind": "handover"})
    assert r.status_code == 403 and r.json()["code"] == "wrong_party"
    assert c.get("/scan/shp_demo").status_code == 404            # not their shipment
    conn.execute("UPDATE shipments SET forwarder_id = NULL")
    conn.commit()
    c, _ = phone_for(world, "usr_forwarder")
    r = c.post("/scans/challenge", json={"shipment_id": "shp_demo", "kind": "handover"})
    assert r.status_code == 409 and r.json()["code"] == "no_forwarder"


def test_forked_logger_record_cannot_become_a_scan_head(world, conn):
    """A second, validly signed record at an already stored seq is refused (forked log)."""
    from app import chain
    c, phone = phone_for(world, "usr_exporter")
    code = c.post("/scans/challenge", json={"shipment_id": "shp_demo",
                                            "kind": "dispatch"}).json()["code"]
    envs = world["lg"].envelopes("shp_demo")
    last = envs[-1]["record"]
    fork = chain.seal({**last, "type": "checkpoint", "challenge_code": code,
                       "temp_mC": last["temp_mC"]}, world["lg"]._key())      # same seq as stored
    photo = camera_jpeg()
    bundle = {"shipment_id": "shp_demo", "kind": "dispatch", "code": code,
              "photo_sha256": hashlib.sha256(photo).hexdigest(), "scanner_device_id": phone.id,
              "location": {"source": "device_gps", "fixes": fixes_at(conn, "dispatch")},
              "logger": fork, "awb_number": None, "seal_number": None}
    r = c.post("/scans", data={"bundle": canonical(bundle).decode(),
                               "bundle_sig": phone.sign(canonical(bundle))},
               files={"photo": ("s.jpg", photo, "image/jpeg")})
    assert r.status_code == 409 and r.json()["code"] == "logger_conflict"
    assert count(conn, "checkpoints") == 0 and state(conn) == "DEPOSIT_PAID"


def test_mailbox_shows_only_your_own_mail(world, conn):
    scan(world, conn, "dispatch")
    anon = TestClient(app)
    assert anon.get("/outbox", follow_redirects=False).status_code == 303
    imp = as_user(TestClient(app), "usr_importer").get("/outbox").text
    assert "importer@demo.coldproof.test" in imp and "exporter@demo.coldproof.test" not in imp
    conn.execute("UPDATE importers SET exporter_id = exporter_id")    # no-op, keep conn alive
    other = as_user(TestClient(app), "usr_forwarder").get("/outbox").text
    assert "Dispatch scan" not in other


def test_logout_is_post_only(world, conn):
    c = as_user(TestClient(app), "usr_exporter")
    assert c.get("/logout").status_code == 405
    r = c.post("/logout", follow_redirects=False)
    assert r.status_code == 303 and "cp_session" in r.headers.get("set-cookie", "")


def test_near_copy_of_an_earlier_photo_is_flagged(world, conn):
    """G5 perceptual hash: a brightened, re-saved copy has a new SHA-256 but looks the same."""
    from app.demo.replay import reworked_copy
    first = camera_jpeg()
    assert scan(world, conn, "dispatch", photo=first)[0].status_code == 200
    copy = reworked_copy(first)
    assert hashlib.sha256(copy).digest() != hashlib.sha256(first).digest()
    r, _ = scan(world, conn, "handover", photo=copy)
    assert r.status_code == 200
    g = conn.execute("SELECT detail_json FROM guardrail_results WHERE guardrail = 'G5'"
                     " AND result = 'flag'").fetchone()["detail_json"]
    assert g["near_copy_of"] and g["distance_bits"] <= 6


def test_different_photos_are_not_flagged(world, conn):
    for kind in ("dispatch", "handover"):
        assert scan(world, conn, kind)[0].status_code == 200
    assert count(conn, "guardrail_results", "guardrail = 'G5' AND result = 'flag'") == 0


def test_a_file_that_is_not_a_real_image_is_refused(world, conn):
    r, _ = scan(world, conn, "dispatch", photo=b"\xff\xd8\xff\xe0" + os.urandom(800))
    assert r.status_code == 422 and r.json()["code"] == "bad_photo"
    assert count(conn, "checkpoints") == 0


def test_awb_of_another_shipment_cannot_be_borrowed(world, conn):
    """Security review, step 9: one AWB = one consignment (else its airline records are borrowed)."""
    from app.models.shipments import create_shipment
    create_shipment(conn, exporter_id="exp_demo", importer_id="imp_demo",
                    goods_value_minor=800_000, currency="usd", actor="test", shipment_id="shp_x")
    conn.execute("UPDATE shipments SET awb_number = %s WHERE id = 'shp_x'", (AWB,))
    conn.commit()
    scan(world, conn, "dispatch")
    r, _ = scan(world, conn, "handover")
    assert r.status_code == 409 and r.json()["code"] == "awb_in_use"

