"""Labelled demo replay: same scan pipeline, scenario times, labelled, demo shipments only.

End to end per scenario: real money path (fake Stripe) -> replayed scans + logger upload ->
final verification -> rules -> finalised invoice -> paid -> SETTLED.
"""

import dataclasses

import psycopg
import pytest
from fastapi.testclient import TestClient

import app.api as api
from app.demo import replay as rp
from app.main import app
from app.scans import service
from evidence_kit import as_user
from fake_stripe import FakeStripe
from test_ingest import count
from test_money_path import completed_event, paid_deposit, post_event, refs, state


@pytest.fixture
def fake(monkeypatch, tmp_path):
    f = FakeStripe()
    monkeypatch.setattr(api, "exporter_client", lambda conn, sid: f)
    monkeypatch.setattr(api, "platform_client", lambda: f)
    monkeypatch.setenv("LOGGER_HOME", str(tmp_path / "loggers"))
    monkeypatch.setenv("PHOTO_DIR", str(tmp_path / "photos"))
    from app.billing import finalise as F
    from app.carrier import feed as carrier_feed
    for mod in (service, rp, F, carrier_feed):
        monkeypatch.setattr(mod, "settings", dataclasses.replace(mod.settings, demo_mode=True))
    return f


@pytest.fixture
def client(conn, fake):
    return as_user(TestClient(app), "usr_exporter")


def admin(conn):
    return conn.execute("SELECT * FROM users WHERE id = 'usr_admin'").fetchone()


def to_deposit_paid(client, conn, fake):
    s = paid_deposit(client, conn, fake)
    post_event(client, completed_event(s["session_id"], eid="evt_dep"))
    assert state(conn) == "DEPOSIT_PAID"


def replay_and_verify(client, conn, fake, name):
    to_deposit_paid(client, conn, fake)
    as_user(client, "usr_admin")
    r = client.post("/ui/shipments/shp_demo/replay", data={"scenario": name},
                    follow_redirects=False)
    assert r.status_code == 303 and "Replayed" in r.headers["location"], r.headers["location"]
    assert state(conn) == "DELIVERED"
    return client.post("/shipments/shp_demo/verify").json()


def test_case_a_replay_runs_the_whole_flow_to_settled(client, conn, fake):
    v = replay_and_verify(client, conn, fake, "case_a")
    assert v["verdict"] == "pass", v
    f = v["rules"]["facts"]
    assert (f["discount_minor"], f["balance_due_minor"], f["tier"]) == (64_000, 496_000, 2)
    cps = conn.execute("SELECT * FROM checkpoints ORDER BY chain_seq").fetchall()
    assert [c["kind"] for c in cps] == ["dispatch", "handover", "collection", "delivery"]
    assert all(c["replay"] and c["location_source"] == "simulated" for c in cps)
    assert all(c["geofence_json"]["result"] == "pass" for c in cps)
    g3 = conn.execute("SELECT detail_json FROM guardrail_results WHERE guardrail = 'G3'"
                      " LIMIT 1").fetchone()["detail_json"]
    assert g3["replay"] is True and g3["wall_clock_ms"] > g3["server_received_ms"]
    # The rest is the normal money path.
    assert client.post("/shipments/shp_demo/finalise?end_window_now=true").status_code == 200
    inv = fake.objects[refs(conn)["invoice_id"]]
    assert inv.total == 496_000 and inv.footer.startswith("DEMO REPLAY")
    fake.pay_invoice(inv.id)
    ev = {"id": "evt_paid", "type": "invoice.paid", "data": {"object": {
        "id": inv.id, "metadata": {"shipment_id": "shp_demo"}}}}
    assert post_event(client, ev).json()["outcome"] == "processed:settled"
    assert state(conn) == "SETTLED"
    html = client.get("/shipments/shp_demo").text
    assert "Demo replay." in html and "replay</span>" in html
    assert count(conn, "audit_log", "action = 'demo.replayed'") == 1


def test_case_b_replay_keeps_5600_and_opens_airline_claim(client, conn, fake):
    v = replay_and_verify(client, conn, fake, "case_b")
    assert v["verdict"] == "pass" and v["rules"]["facts"]["balance_due_minor"] == 560_000
    assert count(conn, "claims", "against = 'airline' AND bearer = 'importer'") == 1


def test_clean_replay_has_no_adjustment(client, conn, fake):
    v = replay_and_verify(client, conn, fake, "clean")
    assert v["verdict"] == "pass" and v["rules"]["facts"]["discount_minor"] == 0


def test_tampered_replay_goes_to_manual_review(client, conn, fake):
    v = replay_and_verify(client, conn, fake, "tampered")
    assert v["verdict"] != "pass" and state(conn) == "MANUAL_REVIEW"
    assert count(conn, "adjustments") == 0


def test_replay_needs_admin_demo_mode_and_a_demo_shipment(client, conn, fake, monkeypatch):
    to_deposit_paid(client, conn, fake)
    for who in ("usr_exporter", "usr_importer"):
        u = conn.execute("SELECT * FROM users WHERE id = %s", (who,)).fetchone()
        with pytest.raises(rp.ReplayError) as e:
            rp.replay(conn, u, "shp_demo", "case_a")
        assert e.value.status == 403
    with pytest.raises(rp.ReplayError):
        rp.replay(conn, admin(conn), "shp_demo", "../../etc/passwd")
    monkeypatch.setattr(rp, "settings", dataclasses.replace(rp.settings, demo_mode=False))
    with pytest.raises(rp.ReplayError) as e:
        rp.replay(conn, admin(conn), "shp_demo", "case_a")
    assert e.value.status == 403 and count(conn, "checkpoints") == 0


def test_replay_refused_on_a_real_shipment(client, conn, fake):
    from app.models.shipments import create_shipment
    create_shipment(conn, exporter_id="exp_demo", importer_id="imp_demo",
                    goods_value_minor=800_000, currency="usd", actor="test",
                    shipment_id="shp_real")
    conn.commit()
    with pytest.raises(rp.ReplayError) as e:
        rp.replay(conn, admin(conn), "shp_real", "case_a")
    assert "demo shipments" in e.value.message


def test_db_refuses_replay_label_on_a_real_shipment(conn, owner_conn):
    from app.models.shipments import create_shipment
    create_shipment(conn, exporter_id="exp_demo", importer_id="imp_demo",
                    goods_value_minor=800_000, currency="usd", actor="test",
                    shipment_id="shp_real")
    conn.commit()
    with pytest.raises(psycopg.errors.RaiseException):
        conn.execute("INSERT INTO checkpoints (id, shipment_id, kind, chain_seq, chain_head,"
                     " logger_ts, challenge_code, replay) VALUES ('chk_x', 'shp_real',"
                     " 'dispatch', 1, 'h', 1, 'c', true)")
    conn.rollback()


def test_replay_time_cannot_be_used_on_a_live_location_or_in_the_future(client, conn, fake):
    to_deposit_paid(client, conn, fake)
    with pytest.raises(service.ScanRejected) as e:
        service._submit(conn, admin(conn), '{"shipment_id":"shp_demo","kind":"dispatch",'
                        '"code":"ABCDEF","photo_sha256":"' + "0" * 64 + '","scanner_device_id":'
                        '"x","location":{"source":"device_gps","fixes":[]},"logger":{},'
                        '"awb_number":null,"seal_number":null}', "sig", b"", None,
                        replay_ts=1)
    assert e.value.code == "bad_replay"


def test_replay_after_scans_started_is_refused(client, conn, fake):
    to_deposit_paid(client, conn, fake)
    rp.replay(conn, admin(conn), "shp_demo", "clean")
    with pytest.raises(rp.ReplayError) as e:
        rp.replay(conn, admin(conn), "shp_demo", "clean")
    assert e.value.status == 409
