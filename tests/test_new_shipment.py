"""New shipment from registered places, companies and lanes only (after step 13).

A shipment can start only where every scan has an approved place; a combination missing any of
them is listed with its reasons and refused on the server, whatever the form sends."""

import pytest

from app.billing import stripe_client
from app.models import new_shipment as ns
from evidence_kit import as_user
from test_finalise import client, fake  # noqa: F401 (fixtures)

READY = "lane_cok_dxb_seafood|exp_demo|imp_demo"


@pytest.fixture(autouse=True)
def stripe_connected(conn):
    """The exporter has a (test) Stripe key on file, as after onboarding."""
    stripe_client.store_exporter_key(conn, "exp_demo", "rk_test_abc123")
    conn.commit()


def user(conn, uid):
    return conn.execute("SELECT * FROM users WHERE id = %s", (uid,)).fetchone()


def flash_text(r) -> str:
    from urllib.parse import parse_qs, urlparse
    q = parse_qs(urlparse(r.headers["location"]).query)
    return (q.get("ok") or q.get("err") or [""])[0]


def test_only_fully_registered_lanes_are_ready(conn):
    opts = {o["key"]: o for o in ns.options(conn, user(conn, "usr_exporter"))}
    assert opts[READY]["ready"] and opts[READY]["why"] == []
    blocked = [o for o in opts.values() if not o["ready"]]
    assert blocked and all(o["why"] for o in blocked)
    nbo = opts["lane_nbo_ams_flowers|exp_demo|imp_demo"]["why"]
    assert "payments are not switched on for this lane" in nbo
    assert any("does not ship from KE" in w for w in nbo)


def test_exporter_starts_a_draft_on_the_registered_lane(client, conn):
    as_user(client, "usr_exporter")
    page = client.get("/shipments/new")
    assert page.status_code == 200 and READY in page.text and "Not ready yet" in page.text
    r = client.post("/ui/shipments/new", data={"choice": READY, "goods_value": "8,250.50"},
                    follow_redirects=False)
    assert r.status_code == 303 and "Shipment started" in flash_text(r)
    sid = r.headers["location"].split("/shipments/")[1].split("?")[0]
    s = conn.execute("SELECT * FROM shipments WHERE id = %s", (sid,)).fetchone()
    assert s["state"] == "DRAFT" and s["lane_id"] == "lane_cok_dxb_seafood"
    assert (s["exporter_id"], s["importer_id"]) == ("exp_demo", "imp_demo")
    assert s["goods_value_minor"] == 825_050 and s["currency"] == "usd"
    assert (s["origin_iata"], s["dest_iata"]) == ("COK", "DXB") and s["forwarder_id"] == "fwd_demo"
    assert s["awb_number"] is None and len(s["evidence_token"]) >= 40
    act = conn.execute("SELECT actor, action FROM audit_log WHERE shipment_id = %s", (sid,)
                       ).fetchone()
    assert act["action"] == "shipment.created" and act["actor"] == "user:usr_exporter"
    from app import audit
    assert audit.verify_chain(conn).ok
    assert sid in client.get("/ui/shipments").text


def test_the_server_refuses_what_the_form_does_not_offer(client, conn):
    as_user(client, "usr_exporter")
    before = conn.execute("SELECT count(*) n FROM shipments").fetchone()["n"]
    cases = {
        "lane_nbo_ams_flowers|exp_demo|imp_demo": "not ready",           # missing places
        "lane_cok_dxb_seafood|exp_other|imp_demo": "choose a lane",      # another exporter
        "lane_cok_dxb_seafood|exp_demo|imp_nobody": "choose a lane",     # unknown importer
        "anything": "choose a lane",
    }
    for key, why in cases.items():
        r = client.post("/ui/shipments/new", data={"choice": key, "goods_value": "8000"},
                        follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"].startswith("/shipments/new")
        assert why in flash_text(r), key
    for bad in ("0", "-5", "abc", "1000000.01", "8000.123"):
        r = client.post("/ui/shipments/new", data={"choice": READY, "goods_value": bad},
                        follow_redirects=False)
        assert r.headers["location"].startswith("/shipments/new"), bad
    assert conn.execute("SELECT count(*) n FROM shipments").fetchone()["n"] == before


def test_only_exporters_and_admins_start_shipments(client, conn):
    for who in ("usr_importer", "usr_forwarder"):
        as_user(client, who)
        r = client.get("/shipments/new", follow_redirects=False)
        assert r.status_code == 303 and "/login" in r.headers["location"]
        r = client.post("/ui/shipments/new", data={"choice": READY, "goods_value": "8000"},
                        follow_redirects=False)
        assert "only an exporter or an admin" in flash_text(r)
        assert "New shipment</a>" not in client.get("/shipments").text
    as_user(client, "usr_admin")
    assert "New shipment</a>" in client.get("/shipments").text
    r = client.post("/ui/shipments/new", data={"choice": READY, "goods_value": "8000"},
                    follow_redirects=False)
    assert "Shipment started" in flash_text(r)


def test_an_unapproved_place_blocks_the_lane(client, conn, owner_conn):
    owner_conn.execute("UPDATE places SET verified_at = NULL WHERE id = 'plc_demo_packhouse'")
    owner_conn.commit()
    opts = {o["key"]: o for o in ns.options(conn, user(conn, "usr_exporter"))}
    assert not opts[READY]["ready"]
    assert any("no approved packhouse" in w for w in opts[READY]["why"])
    as_user(client, "usr_exporter")
    assert "No lane is ready" in client.get("/shipments/new").text


def test_no_connected_stripe_account_blocks_the_lane(conn):
    conn.execute("UPDATE exporters SET stripe_restricted_key_enc = NULL WHERE id = 'exp_demo'")
    conn.commit()
    opts = {o["key"]: o for o in ns.options(conn, user(conn, "usr_exporter"))}
    assert opts[READY]["why"] == ["Kayal Coast Seafoods (demo) has no Stripe account connected"]
