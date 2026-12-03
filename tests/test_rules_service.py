"""Step 5: rules on a verified shipment, end to end through HTTP + the database."""

import psycopg
import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.rules import terms as T
from evidence_kit import attach_terms, gen, record_scans
from logger_sim.device import Logger
from test_ingest import count, pair, register, upload


@pytest.fixture
def client(conn):
    from evidence_kit import as_user
    return as_user(TestClient(app), "usr_admin")


@pytest.fixture
def lg(tmp_path, client):
    lg = Logger("lg-0007", base=tmp_path)
    lg.init()
    assert register(client, lg).status_code == 201
    assert pair(client, lg).status_code == 201
    return lg


def deliver(client, conn, lg, scenario_name, terms=None):
    envs = gen(lg, scenario_name)
    assert upload(client, lg, envs).status_code == 200
    if terms is not False:
        attach_terms(conn, terms or T.worked_example())
    record_scans(conn, envs)
    return client.post("/shipments/shp_demo/verify").json()


def state(conn):
    return conn.execute("SELECT state FROM shipments WHERE id = 'shp_demo'").fetchone()["state"]


def test_case_a_end_to_end_worked_example(client, conn, lg):
    r = deliver(client, conn, lg, "case_a")
    assert r["verdict"] == "pass" and r["rules"]["applied"], r["rules"]
    f = r["rules"]["facts"]
    assert (f["discount_minor"], f["balance_due_minor"], f["tier"]) == (64_000, 496_000, 2)
    adj = conn.execute("SELECT * FROM adjustments").fetchone()
    assert adj["discount_minor"] == 64_000 and adj["balance_minor"] == 496_000
    assert adj["terms_hash"] and adj["verification_id"] == r["verification_id"]
    legs = {x["leg"]: x for x in conn.execute("SELECT * FROM legs")}
    assert legs["exporter"]["measured_mdm"] == 199_500 and legs["exporter"]["counted_s"] == 5700
    assert legs["exporter"]["start_checkpoint_id"] == "chk_dispatch"
    assert count(conn, "claims") == 0
    assert state(conn) == "IN_REVIEW_WINDOW"
    assert count(conn, "audit_log", "action = 'rules.applied'") == 1
    html = client.get("/shipments/shp_demo").text
    assert "Settlement" in html and "$4,960.00" in html and "$640.00" in html


def test_case_b_fca_opens_claim_for_importer(client, conn, lg):
    r = deliver(client, conn, lg, "case_b")
    f = r["rules"]["facts"]
    assert f["discount_minor"] == 0 and f["balance_due_minor"] == 560_000
    c = conn.execute("SELECT * FROM claims").fetchone()
    assert (c["leg"], c["bearer"], c["against"], c["status"]) == ("carrier", "importer",
                                                                  "airline", "OPEN")
    assert c["awb_number"] == "176-12345675" and c["measured_mdm"] == 199_500
    delivered = conn.execute("SELECT server_received_at FROM checkpoints"
                             " WHERE kind = 'delivery'").fetchone()["server_received_at"]
    assert (c["deadline_at"] - delivered).days == 14


def test_rules_are_recorded_once(client, conn, lg):
    deliver(client, conn, lg, "case_a")
    again = client.post("/shipments/shp_demo/rules").json()
    assert again["applied"] and again["created"] is False
    assert count(conn, "adjustments") == 1 and count(conn, "legs") == 3
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute("UPDATE adjustments SET discount_minor = 0")


def test_no_terms_means_no_pricing(client, conn, lg):
    r = deliver(client, conn, lg, "case_a", terms=False)
    assert r["verdict"] == "pass"
    assert r["rules"] == {"applied": False, "reason": "no terms attached"}
    # Never stuck in VERIFIED: a refusal hands the shipment to a person (G14).
    assert state(conn) == "MANUAL_REVIEW" and count(conn, "adjustments") == 0
    assert count(conn, "audit_log", "action = 'rules.refused'") == 1


def test_unaccepted_terms_refused(client, conn, lg):
    envs = gen(lg, "case_a")
    upload(client, lg, envs)
    attach_terms(conn, T.worked_example(), accepted=False)
    record_scans(conn, envs)
    r = client.post("/shipments/shp_demo/verify").json()
    assert r["rules"]["applied"] is False and "accepted" in r["rules"]["reason"]


def test_edited_terms_body_refused(client, conn, owner_conn, lg):
    envs = gen(lg, "case_a")
    upload(client, lg, envs)
    attach_terms(conn, T.worked_example())
    owner_conn.execute("ALTER TABLE terms DISABLE TRIGGER terms_frozen")
    try:    # an insider lowers the tiers after acceptance
        owner_conn.execute("UPDATE terms SET body_json = jsonb_set(body_json, '{cap_bp}', '0')")
    finally:
        owner_conn.execute("ALTER TABLE terms ENABLE TRIGGER terms_frozen")
    record_scans(conn, envs)
    r = client.post("/shipments/shp_demo/verify").json()
    assert r["rules"]["applied"] is False and "no longer matches its hash" in r["rules"]["reason"]


def test_evidence_changed_after_verification_refused(client, conn, owner_conn, lg):
    from app.verifier import service as vs
    envs = gen(lg, "case_a")
    upload(client, lg, envs)
    attach_terms(conn, T.worked_example())
    record_scans(conn, envs)
    vs.run(conn, "shp_demo", "test")                           # VERIFIED, rules not run yet
    conn.commit()
    owner_conn.execute("ALTER TABLE readings DISABLE TRIGGER readings_append_only")
    try:
        owner_conn.execute("DELETE FROM readings WHERE temp_mc > 6000")
    finally:
        owner_conn.execute("ALTER TABLE readings ENABLE TRIGGER readings_append_only")
    r = client.post("/shipments/shp_demo/rules")
    assert r.status_code == 409 and "changed since it was verified" in r.json()["reason"]
    assert count(conn, "adjustments") == 0 and state(conn) == "MANUAL_REVIEW"


def test_deposit_above_adjusted_total_goes_to_manual_review(client, conn, lg):
    r = deliver(client, conn, lg, "case_a", terms=T.worked_example(deposit_pct_bp=9500))
    assert r["rules"]["facts"]["needs_manual_review"] is True
    assert state(conn) == "MANUAL_REVIEW"
