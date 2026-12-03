"""Step 4: device registration, pairing, ingest and verification over HTTP + the database."""

import copy
import json
import os

import psycopg
import pytest
from fastapi.testclient import TestClient

from app import audit, chain
from app.main import app
from evidence_kit import attach_terms, gen, record_scans, reseal
from logger_sim.device import Logger


@pytest.fixture
def client(conn):
    from evidence_kit import as_user
    return as_user(TestClient(app), "usr_admin")      # device + verify APIs are admin-only


@pytest.fixture
def lg(tmp_path):
    lg = Logger("lg-0007", base=tmp_path)
    lg.init()
    return lg


def register(client, lg):
    return client.post("/devices", json={"device_id": lg.device_id,
                                         "public_key_pem": lg.public_key()})


def pair(client, lg, sid="shp_demo", position="core"):
    return client.post(f"/shipments/{sid}/devices",
                       json={"device_id": lg.device_id, "position": position})


def upload(client, lg, envs, sid="shp_demo"):
    # json.dumps escapes lone surrogates (\\ud800), as a hostile client could send them.
    return client.post("/ingest/readings", headers={"Content-Type": "application/json"},
                       content=json.dumps({"device_id": lg.device_id, "shipment_id": sid,
                                           "envelopes": envs}))


@pytest.fixture
def ready(client, lg):
    assert register(client, lg).status_code == 201
    assert pair(client, lg).status_code == 201
    return lg


def count(conn, table, where="TRUE", args=()):
    return conn.execute(f"SELECT count(*) AS n FROM {table} WHERE {where}", args).fetchone()["n"]


# --- devices -------------------------------------------------------------------------------

def test_register_device_is_idempotent_and_audited(client, conn, lg):
    r = register(client, lg)
    assert r.status_code == 201 and r.json() == {"device_id": "lg-0007", "status": "active",
                                                 "created": True}
    again = register(client, lg)
    assert again.status_code == 200 and again.json()["created"] is False
    row = conn.execute("SELECT * FROM devices WHERE id = 'lg-0007'").fetchone()
    assert "PRIVATE" not in row["public_key_pem"]
    assert count(conn, "audit_log", "action = 'device.registered'") == 1


def test_register_rejects_a_different_key_for_the_same_id(client, lg, tmp_path):
    register(client, lg)
    other = Logger("lg-0007", base=tmp_path / "other")
    other.init()
    assert register(client, other).status_code == 409


@pytest.mark.parametrize("device_id, key, status", [
    ("lg|0007", None, 422),
    ("lg-0007", "not a key", 422),
    ("lg-0007", "ed25519", 422),
])
def test_register_validation(client, lg, device_id, key, status):
    if key == "ed25519":
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ed25519
        key = ed25519.Ed25519PrivateKey.generate().public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()
    r = client.post("/devices", json={"device_id": device_id,
                                      "public_key_pem": key or lg.public_key()})
    assert r.status_code == status


def test_private_key_is_refused(client, lg):
    r = client.post("/devices", json={"device_id": "lg-0007",
                                      "public_key_pem": lg.key_path.read_text()})
    assert r.status_code == 422


def test_revocation_is_final(client, conn, owner_conn, ready):
    r = client.post("/devices/lg-0007/revoke", json={"reason": "logger reported stolen"})
    assert r.json()["status"] == "revoked"
    with pytest.raises(psycopg.errors.RaiseException):
        owner_conn.execute("UPDATE devices SET status = 'active' WHERE id = 'lg-0007'")
    with pytest.raises(psycopg.errors.RaiseException):
        owner_conn.execute("DELETE FROM devices WHERE id = 'lg-0007'")


# --- pairing -------------------------------------------------------------------------------

def test_pair_rules(client, conn, lg, tmp_path):
    assert pair(client, lg).status_code == 404                     # not registered
    register(client, lg)
    assert client.post("/shipments/shp_nope/devices",
                       json={"device_id": "lg-0007"}).status_code == 404
    assert pair(client, lg).status_code == 201
    assert pair(client, lg).status_code == 201                     # idempotent
    assert pair(client, lg, position="top").status_code == 409     # already core
    lg2 = Logger("lg-0008", base=tmp_path)
    lg2.init()
    register(client, lg2)
    assert pair(client, lg2).status_code == 409                    # core is taken
    assert pair(client, lg2, position="top").status_code == 201
    assert count(conn, "audit_log", "action = 'device.paired'") == 2


def test_pairing_closes_at_dispatch(client, conn, owner_conn, lg):
    register(client, lg)
    conn.execute("UPDATE shipments SET state = 'IN_EXPORTER_LEG' WHERE id = 'shp_demo'")
    conn.commit()
    assert pair(client, lg).status_code == 409
    with pytest.raises(psycopg.errors.RaiseException):            # the DB refuses it too
        owner_conn.execute("INSERT INTO shipment_devices VALUES ('shp_demo', 'lg-0007', 'core')")


def test_revoked_device_cannot_be_paired(client, lg):
    register(client, lg)
    client.post("/devices/lg-0007/revoke", json={"reason": "test"})
    assert pair(client, lg).status_code == 409


# --- ingest --------------------------------------------------------------------------------

def test_clean_upload_is_stored_once(client, conn, ready):
    envs = gen(ready, "clean")
    r = upload(client, ready, envs)
    assert r.status_code == 200, r.text
    assert r.json() == {"stored": len(envs), "duplicates": 0, "conflicts": [],
                        "head_seq": len(envs) - 1}
    again = upload(client, ready, envs)
    assert again.json()["stored"] == 0 and again.json()["duplicates"] == len(envs)
    assert count(conn, "readings") == len(envs)
    assert count(conn, "audit_log", "action = 'readings.ingested'") == 1
    assert audit.verify_chain(conn).ok


def test_incremental_upload(client, conn, ready):
    envs = gen(ready, "clean")
    assert upload(client, ready, envs[:50]).json()["stored"] == 50
    assert upload(client, ready, envs).json()["stored"] == len(envs) - 50
    row = conn.execute("SELECT raw_bytes FROM readings WHERE seq = 7").fetchone()
    assert chain.record_hash(json.loads(bytes(row["raw_bytes"]))["record"]) == \
        envs[7]["hash"]


def test_tampered_upload_is_refused_whole_and_recorded(client, conn, ready):
    envs = gen(ready, "tampered")
    r = upload(client, ready, envs)
    assert r.status_code == 422
    body = r.json()
    # The edit changes the record, so its stored hash no longer matches (checked first).
    assert {p["code"] for p in body["problems"]} == {"bad_hash"}
    assert len(body["problems"]) == 2
    assert count(conn, "readings") == 0                               # nothing stored
    assert count(conn, "ingest_rejections") == 1
    assert count(conn, "audit_log", "action = 'readings.rejected'") == 1


@pytest.mark.parametrize("edit, code", [
    (lambda e: e.update(hash="0" * 64), "bad_hash"),
    # An attacker who edits a reading and recomputes the hash still has no key.
    (lambda e: (e["record"].update(temp_mC=2000), e.update(hash=chain.record_hash(e["record"]))),
     "bad_signature"),
    (lambda e: e["record"].update(shipment_id="shp_other"), "wrong_shipment"),
    (lambda e: e["record"].update(device_id="lg-0008"), "wrong_device"),
    (lambda e: e["record"].update(temp_mC=1.5), "bad_shape"),
    (lambda e: e.update(extra=1), "bad_shape"),
    (lambda e: e["record"].update(challenge_code="\ud800"), "bad_shape"),
])
def test_bad_records_refused(client, conn, ready, edit, code):
    envs = gen(ready, "clean")
    bad = copy.deepcopy(envs)
    edit(bad[3])
    r = upload(client, ready, bad)
    assert r.status_code == 422, r.text
    assert r.json()["problems"][0]["code"] == code
    assert count(conn, "readings") == 0


def test_upload_gatekeeping(client, conn, lg, tmp_path):
    envs = gen(lg, "clean")
    # One generic 403 for unknown device / unknown shipment / unpaired: no id enumeration.
    first = upload(client, lg, envs)
    assert first.status_code == 403                                     # device unknown
    register(client, lg)
    assert upload(client, lg, envs).json() == first.json()             # not paired
    assert upload(client, lg, envs, sid="shp_nope").json() == first.json()
    pair(client, lg)
    client.post("/devices/lg-0007/revoke", json={"reason": "test"})
    assert upload(client, lg, envs).status_code == 403                 # revoked
    assert upload(client, lg, []).status_code == 422
    assert client.post("/ingest/readings", json={"device_id": "lg/../x", "shipment_id": "shp_demo",
                                                 "envelopes": envs}).status_code == 422
    assert count(conn, "readings") == 0


def test_equivocation_is_kept_as_a_conflict(client, conn, ready):
    envs = gen(ready, "clean")
    upload(client, ready, envs)
    other = copy.deepcopy(envs)
    other[14] = reseal(envs[14], ready, temp_mC=envs[14]["record"]["temp_mC"] + 100)
    r = upload(client, ready, other)
    assert r.status_code == 200 and r.json()["conflicts"] == [14]
    assert count(conn, "reading_conflicts") == 1
    assert upload(client, ready, other).json()["conflicts"] == []      # recorded once


def test_readings_are_append_only_for_the_app(client, conn, ready):
    upload(client, ready, gen(ready, "clean"))
    for sql in ("UPDATE readings SET temp_mc = 0", "DELETE FROM readings"):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute(sql)
        conn.rollback()


def test_ingest_open_but_admin_paths_closed_with_password(client, ready, monkeypatch):
    monkeypatch.setenv("DASHBOARD_PASSWORD", "s3cret")
    envs = gen(ready, "clean")
    assert upload(client, ready, envs).status_code == 200
    assert client.post("/devices", json={"device_id": "x", "public_key_pem": "y"}).status_code == 401
    assert client.post("/shipments/shp_demo/verify").status_code == 401


# --- verification --------------------------------------------------------------------------

def test_preview_does_not_store_or_transition(client, conn, ready):
    upload(client, ready, gen(ready, "clean"))
    r = client.post("/shipments/shp_demo/verify").json()
    assert r["verification_id"] is None and r["verdict"] == "pending" and r["final"] is False
    assert count(conn, "verifications") == 0
    assert conn.execute("SELECT state FROM shipments WHERE id='shp_demo'").fetchone()["state"] \
        == "DRAFT"


def test_clean_delivered_shipment_verifies(client, conn, ready):
    from app.rules.terms import worked_example
    envs = gen(ready, "case_a")
    upload(client, ready, envs)
    attach_terms(conn, worked_example())
    record_scans(conn, envs)
    r = client.post("/shipments/shp_demo/verify").json()
    assert r["verdict"] == "pass", r["findings"]
    assert r["verification_id"].startswith("ver_")
    v = conn.execute("SELECT * FROM verifications").fetchone()
    assert v["verdict"] == "pass" and v["input_hash"] == r["input_hash"]
    # verify_pass -> VERIFIED, then rules (terms attached) -> IN_REVIEW_WINDOW
    assert conn.execute("SELECT state FROM shipments WHERE id='shp_demo'").fetchone()["state"] \
        == "IN_REVIEW_WINDOW"
    assert count(conn, "audit_log", "action = 'verification.run'") == 1
    assert audit.verify_chain(conn).ok
    with pytest.raises(psycopg.errors.InsufficientPrivilege):          # runs are append-only
        conn.execute("UPDATE verifications SET verdict = 'fail'")


def test_insider_edit_after_ingest_goes_to_manual_review(client, conn, owner_conn, ready):
    envs = gen(ready, "case_a")
    upload(client, ready, envs)
    record_scans(conn, envs)
    owner_conn.execute("ALTER TABLE readings DISABLE TRIGGER readings_append_only")
    try:
        owner_conn.execute("UPDATE readings SET temp_mc = 3000 WHERE temp_mc > 6000")
    finally:
        owner_conn.execute("ALTER TABLE readings ENABLE TRIGGER readings_append_only")
    r = client.post("/shipments/shp_demo/verify").json()
    assert r["verdict"] == "fail"
    assert r["checks"]["stored_copy"] == "fail"
    assert conn.execute("SELECT state FROM shipments WHERE id='shp_demo'").fetchone()["state"] \
        == "MANUAL_REVIEW"


def test_insider_delete_after_ingest_is_caught_by_the_ledger(client, conn, owner_conn, ready):
    envs = gen(ready, "case_a")
    upload(client, ready, envs)
    record_scans(conn, envs)
    owner_conn.execute("ALTER TABLE readings DISABLE TRIGGER readings_append_only")
    try:
        owner_conn.execute("DELETE FROM readings WHERE temp_mc > 6000")    # hide the warm spell
    finally:
        owner_conn.execute("ALTER TABLE readings ENABLE TRIGGER readings_append_only")
    r = client.post("/shipments/shp_demo/verify").json()
    assert r["verdict"] == "fail" and r["checks"]["stored_copy"] == "fail"


def test_evidence_api_and_page(client, conn, ready):
    envs = gen(ready, "case_a")
    upload(client, ready, envs)
    d = client.get("/api/shipments/shp_demo/evidence").json()
    dev = d["devices"][0]
    assert dev["device_id"] == "lg-0007"
    assert len(dev["readings"]) + len(dev["checkpoints"]) == len(envs)
    assert max(t for _, t, _ in dev["readings"]) == 6300
    assert d["range_mC"] is None                       # no frozen terms yet: no guessed band
    assert d["report"]["verdict"] == "pending"
    html = client.get("/shipments/shp_demo").text
    assert 'id="temp-chart"' in html and "lg-0007" in html
    assert client.get("/api/shipments/shp_nope/evidence").status_code == 404


def test_logger_cli_register_signs_in_as_admin(tmp_path, monkeypatch, client, conn):
    """The CLI signs in as the admin, then posts only the PUBLIC key."""
    from logger_sim import logger as cli
    sent = []

    class FakeOpener:
        def open(self, req, timeout=None):
            sent.append((req.full_url, json.loads(req.data)))

            class R:
                def read(self):
                    return b'{"created": true}'
                def __enter__(self):
                    return self
                def __exit__(self, *a):
                    return False
            return R()
    seen = {}

    def fake_session(base, hdr, email, pw):
        seen.update(base=base, email=email, pw=pw, gate="Authorization" in hdr)
        return FakeOpener()
    monkeypatch.setattr(cli, "_admin_session", fake_session)
    monkeypatch.setenv("LOGGER_HOME", str(tmp_path))
    assert cli.main(["init", "--device", "lg-0100"]) == 0
    assert cli.main(["register", "--device", "lg-0100", "--url", "http://x/", "--password", "pw",
                     "--admin-password", "apw"]) == 0
    assert seen == {"base": "http://x", "email": "admin@demo.coldproof.test", "pw": "apw",
                    "gate": True}
    url, payload = sent[-1]
    assert url == "http://x/devices" and "PRIVATE" not in payload["public_key_pem"]
    assert os.path.exists(tmp_path / "keys" / "lg-0100.key.pem")
    monkeypatch.setattr(cli, "_admin_session", lambda *a: None)       # sign-in failed
    assert cli.main(["register", "--device", "lg-0100", "--url", "http://x/"]) == 1


def test_admin_apis_need_the_right_signed_in_user(conn, lg):
    from evidence_kit import as_user
    anon = TestClient(app)
    body = {"device_id": "lg-0007", "public_key_pem": lg.public_key()}
    assert anon.post("/devices", json=body).status_code == 401
    assert as_user(TestClient(app), "usr_exporter").post("/devices", json=body).status_code == 403
    admin = as_user(TestClient(app), "usr_admin")
    assert admin.post("/devices", json=body).status_code == 201
    imp = as_user(TestClient(app), "usr_importer")
    assert imp.post("/shipments/shp_demo/devices", json={"device_id": "lg-0007"}).status_code \
        == 403                                        # only the exporter pairs
    assert imp.post("/devices/lg-0007/revoke", json={"reason": "x"}).status_code == 403
    assert imp.post("/shipments/shp_demo/verify").status_code == 403
    assert imp.post("/shipments/shp_demo/rules").status_code == 403
    exp = as_user(TestClient(app), "usr_exporter")
    assert exp.post("/shipments/shp_demo/devices", json={"device_id": "lg-0007"}).status_code \
        == 201
    assert anon.get("/admin/audit/verify").status_code == 401

def test_repeated_rejection_recorded_once(client, conn, ready):
    envs = gen(ready, "tampered")
    for _ in range(3):
        assert upload(client, ready, envs).status_code == 422
    assert count(conn, "ingest_rejections") == 1
    assert count(conn, "audit_log", "action = 'readings.rejected'") == 1


def test_hostile_batch_stops_early(client, ready):
    envs = gen(ready, "clean")
    for e in envs:
        e["sig"] = "AAAA"
    r = upload(client, ready, envs)
    assert r.status_code == 422 and len(r.json()["problems"]) == 20


def test_oversized_upload_refused_before_parsing(client, ready):
    r = client.post("/ingest/readings", headers={"Content-Type": "application/json"},
                    content=b"[" + b" " * (9 * 1024 * 1024) + b"]")
    assert r.status_code == 413


def test_evidence_closed_after_verification(client, conn, ready):
    envs = gen(ready, "clean")
    upload(client, ready, envs[:100])
    record_scans(conn, [e for e in envs[:100]] + [e for e in envs[100:]
                                                  if e["record"]["type"] == "checkpoint"])
    conn.execute("UPDATE shipments SET state = 'VERIFIED' WHERE id = 'shp_demo'")
    conn.commit()
    assert upload(client, ready, envs).status_code == 409


def test_broken_audit_ledger_fails_verification(client, conn, owner_conn, ready):
    envs = gen(ready, "case_a")
    upload(client, ready, envs)
    record_scans(conn, envs)
    owner_conn.execute("ALTER TABLE audit_log DISABLE TRIGGER audit_log_append_only")
    try:   # an insider removes the ledger's record of the upload along with the rows
        owner_conn.execute("DELETE FROM audit_log WHERE action = 'readings.ingested'")
    finally:
        owner_conn.execute("ALTER TABLE audit_log ENABLE TRIGGER audit_log_append_only")
    r = client.post("/shipments/shp_demo/verify").json()
    assert r["verdict"] == "fail"
    # Removing the newest entries leaves a valid prefix, so the hash chain alone cannot see it;
    # stored rows with no ingest entry can.
    assert any("no ingest entry" in f["detail"] for f in r["findings"])


def test_ledger_edit_breaks_the_hash_chain_and_fails(client, conn, owner_conn, ready):
    envs = gen(ready, "case_a")
    upload(client, ready, envs)
    record_scans(conn, envs)
    owner_conn.execute("ALTER TABLE audit_log DISABLE TRIGGER audit_log_append_only")
    try:
        owner_conn.execute("UPDATE audit_log SET actor = 'someone-else' WHERE seq = 1")
    finally:
        owner_conn.execute("ALTER TABLE audit_log ENABLE TRIGGER audit_log_append_only")
    r = client.post("/shipments/shp_demo/verify").json()
    assert r["verdict"] == "fail"
    assert any("ledger hash chain" in f["detail"] for f in r["findings"])


def test_junk_from_outsiders_leaves_no_trace(client, conn, ready):
    """Nothing signed by the logger in it: refused without writing a rejection record."""
    r = upload(client, ready, [{}] * 5)
    assert r.status_code == 422
    assert count(conn, "ingest_rejections") == 0
    assert count(conn, "audit_log", "action = 'readings.rejected'") == 0


def test_concurrent_style_reregistration_is_idempotent(client, conn, lg):
    from app.ingest import readings as ing
    register(client, lg)
    row, created = ing.register_device(conn, "lg-0007", lg.public_key(), "test")
    assert created is False


def test_huge_ts_is_refused_not_a_500(client, conn, ready):
    envs = gen(ready, "clean")
    envs[-1] = reseal(envs[-1], ready, ts=2**63)
    r = upload(client, ready, envs)
    assert r.status_code == 422
