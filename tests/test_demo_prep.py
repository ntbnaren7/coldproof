"""Step 13: demo prep. Archiving earlier runs (never deleting), staging a fresh run through the
real money path, the exporter's ColdProof bill (Stripe preview reconciled with our meter rows),
and the preflight checks."""

from types import SimpleNamespace

import psycopg
import pytest

from app.billing import platform
from app.demo import preflight, stage
from evidence_kit import as_user
from test_finalise import client, fake  # noqa: F401 (fixtures)


@pytest.fixture
def staged(conn, fake, monkeypatch):
    monkeypatch.setattr(stage, "client_for_exporter", lambda conn, eid: fake)
    return stage.stage(conn, "t1")


def states(conn, prefix):
    return {r["id"]: r["state"] for r in conn.execute(
        "SELECT id, state FROM shipments WHERE id LIKE %s", (prefix + "%",))}


def test_stage_failure_leaves_the_old_run_untouched(conn, fake, monkeypatch):
    class Broken:
        def __getattr__(self, name):
            raise RuntimeError("stripe down")
    monkeypatch.setattr(stage, "client_for_exporter", lambda conn, eid: Broken())
    with pytest.raises(RuntimeError):
        stage.stage(conn, "t9")
    conn.rollback()
    assert conn.execute("SELECT archived_at FROM shipments WHERE id = 'shp_demo'"
                        ).fetchone()["archived_at"] is None
    assert not states(conn, "shp_t9_")


def test_stage_archives_old_runs_and_builds_a_fresh_set(conn, staged):
    assert staged["archived"] == ["shp_demo"]
    assert states(conn, "shp_t1_") == {
        "shp_t1_a": "DRAFT", "shp_t1_a_backup": "ACCEPTED", "shp_t1_b": "ACCEPTED",
        "shp_t1_tamper": "ACCEPTED", "shp_t1_forged": "ACCEPTED"}
    # real money path: terms frozen + hashed, quote finalised, the importer accepted that hash
    for sid in ("shp_t1_b", "shp_t1_tamper"):
        s = conn.execute("SELECT s.*, t.canonical_hash FROM shipments s JOIN terms t"
                         " ON t.id = s.terms_id WHERE s.id = %s", (sid,)).fetchone()
        assert s["is_demo"] and s["archived_at"] is None and len(s["canonical_hash"]) == 64
    acts = [r["action"] for r in conn.execute("SELECT action FROM audit_log WHERE shipment_id"
                                              " = 'shp_demo' ORDER BY seq")]
    assert acts[-1] == "shipment.archived"
    from app import audit
    assert audit.verify_chain(conn).ok
    with pytest.raises(SystemExit):
        stage.stage(conn, "t1")                                   # a tag is used once


def test_archived_runs_leave_the_lists_but_stay_reachable(client, conn, staged):
    as_user(client, "usr_admin")
    table = client.get("/ui/shipments").text
    assert "shp_t1_b" in table and ">shp_demo<" not in table
    page = client.get("/shipments/shp_demo")
    assert page.status_code == 200 and "Archived demo run" in page.text
    tok = conn.execute("SELECT evidence_token FROM shipments WHERE id = 'shp_demo'"
                       ).fetchone()["evidence_token"]
    client.cookies.clear()
    assert client.get(f"/e/{tok}").status_code == 200           # shared link keeps working


def test_archive_rules_in_the_database(conn, staged):
    with pytest.raises(psycopg.errors.RaiseException, match="stays archived"):
        conn.execute("UPDATE shipments SET archived_at = NULL WHERE id = 'shp_demo'")
    conn.rollback()
    from app.models.shipments import create_shipment
    tpl = conn.execute("SELECT * FROM shipments WHERE id = 'shp_demo'").fetchone()
    create_shipment(conn, exporter_id=tpl["exporter_id"], importer_id=tpl["importer_id"],
                    goods_value_minor=800_000, currency="usd", actor="test",
                    lane_id=tpl["lane_id"], shipment_id="shp_real", is_demo=False)
    conn.commit()
    with pytest.raises(psycopg.errors.RaiseException, match="only demo"):
        conn.execute("UPDATE shipments SET archived_at = now() WHERE id = 'shp_real'")
    conn.rollback()


# --- the exporter's ColdProof bill ------------------------------------------------------------

class StubPlatform:
    """Stripe platform client: one active subscription and an invoice preview."""

    def __init__(self, settled=2, packs=1):
        line = lambda d, q, a: SimpleNamespace(description=d, quantity=q, amount=a)  # noqa: E731
        preview = SimpleNamespace(total=settled * 2500 + packs * 1000, currency="usd",
                                  period_start=1764547200, period_end=1767225600,
                                  lines=SimpleNamespace(data=[
                                      line(f"{settled} × ColdProof - shipments settled", settled,
                                           settled * 2500),
                                      line(f"{packs} × ColdProof - claim packs sent", packs,
                                           packs * 1000)]))
        self.v1 = SimpleNamespace(
            prices=SimpleNamespace(list=lambda params: SimpleNamespace(data=[])),
            subscriptions=SimpleNamespace(list=lambda params: SimpleNamespace(
                data=[SimpleNamespace(id="sub_1", status="active")])),
            invoices=SimpleNamespace(create_preview=lambda params: preview))


def meter(conn, ident, kind="shipments_settled"):
    conn.execute("INSERT INTO meter_events (identifier, meter, shipment_id, exporter_id, sent_at)"
                 " VALUES (%s, %s, 'shp_demo', 'exp_demo', now())", (ident, kind))
    conn.commit()


def test_bill_reconciles_stripe_with_our_records(conn):
    conn.execute("UPDATE exporters SET platform_customer_id = 'cus_p' WHERE id = 'exp_demo'")
    meter(conn, "shipments_settled:a")
    meter(conn, "shipments_settled:b")
    meter(conn, "claim_packs_sent:c", "claim_packs_sent")
    b = platform.bill(conn, StubPlatform(2, 1), "exp_demo")
    assert b["error"] is None and b["stripe"]["total"] == 6000
    assert b["stripe"]["counts"] == b["stripe"]["ours"] == b["counts"] == \
        {"shipments_settled": 2, "claim_packs_sent": 1}
    # an event not yet delivered to Stripe is not expected on Stripe's preview
    conn.execute("INSERT INTO meter_events (identifier, meter, shipment_id, exporter_id)"
                 " VALUES ('shipments_settled:z', 'shipments_settled', 'shp_demo', 'exp_demo')")
    conn.commit()
    b = platform.bill(conn, StubPlatform(2, 1), "exp_demo")
    assert b["stripe"]["ours"]["shipments_settled"] == 2 and b["unsent"] == 1
    off = platform.bill(conn, StubPlatform(3, 1), "exp_demo")     # Stripe counted one more
    assert off["stripe"]["counts"]["shipments_settled"] == 3 != off["stripe"]["ours"][
        "shipments_settled"]


def test_bill_without_stripe_still_lists_what_we_recorded(conn):
    meter(conn, "shipments_settled:a")
    b = platform.bill(conn, None, "exp_demo")
    assert b["stripe"] is None and "not configured" in b["error"]
    assert b["counts"]["shipments_settled"] == 1


def test_billing_page_for_exporter_and_admin_only(client, conn, monkeypatch):
    import app.billing.stripe_client as sc
    monkeypatch.setattr(sc, "platform_client", lambda: StubPlatform(1, 0))
    conn.execute("UPDATE exporters SET platform_customer_id = 'cus_p' WHERE id = 'exp_demo'")
    meter(conn, "shipments_settled:a")
    as_user(client, "usr_exporter")
    html = client.get("/billing").text
    assert "Your ColdProof bill" in html and "$25.00" in html and "Yes, 1" in html
    as_user(client, "usr_admin")
    assert client.get("/billing").status_code == 200
    for who in ("usr_importer", "usr_forwarder"):
        as_user(client, who)
        r = client.get("/billing", follow_redirects=False)
        assert r.status_code == 303 and "/login" in r.headers["location"]


# --- preflight ------------------------------------------------------------------------------------

def test_preflight_demo_run_check(conn, staged):
    level, msg = preflight._run(conn)
    assert level == "FAIL" and "shp_t1_b is ACCEPTED" in msg and "pays the deposit" in msg
    conn.execute("UPDATE shipments SET state = 'DEPOSIT_PAID' WHERE id LIKE 'shp_t1_%'"
                 " AND id <> 'shp_t1_a'")
    conn.commit()
    level, msg = preflight._run(conn)
    assert level == "PASS" and "run t1 ready" in msg
    # found in the dry run: a rehearsed _a is a warning (backups still work), a used backup fails
    conn.execute("UPDATE shipments SET state = 'DEPOSIT_PAID' WHERE id = 'shp_t1_a'")
    conn.commit()
    level, msg = preflight._run(conn)
    assert level == "WARN" and "shp_t1_a is already DEPOSIT_PAID" in msg
    conn.execute("UPDATE shipments SET state = 'IN_REVIEW_WINDOW' WHERE id = 'shp_t1_b'")
    conn.commit()
    level, msg = preflight._run(conn)
    assert level == "FAIL" and "shp_t1_b is IN_REVIEW_WINDOW" in msg and "stage again" in msg


def test_preflight_fails_an_incomplete_run(conn, fake, monkeypatch):
    """A stage that died half way must never read as READY."""
    monkeypatch.setattr(stage, "client_for_exporter", lambda conn, eid: fake)
    real = stage.to_accepted
    def flaky(conn, sid):
        if sid.endswith("_forged"):
            raise RuntimeError("stripe hiccup")
        real(conn, sid)
    monkeypatch.setattr(stage, "to_accepted", flaky)
    with pytest.raises(RuntimeError):
        stage.stage(conn, "t2")
    conn.rollback()
    conn.execute("UPDATE shipments SET state = 'DEPOSIT_PAID' WHERE id LIKE 'shp_t2_%'"
                 " AND id NOT IN ('shp_t2_a', 'shp_t2_forged')")
    conn.commit()
    level, msg = preflight._run(conn)
    assert level == "FAIL" and "shp_t2_forged is DRAFT" in msg


def test_preflight_never_crashes_and_reports_every_check(conn, monkeypatch):
    monkeypatch.setenv("APP_BASE_URL", "http://localhost:8000")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "...")
    res = preflight.run(conn)
    assert [r[0] for r in res] == [c[0] for c in preflight.CHECKS]
    by = {r[0]: r for r in res}
    assert by["Address"][1] == "WARN" and by["AI"][1] == "WARN"
    assert by["Database"][1] == "PASS" and by["Ledger"][1] == "PASS"
    assert all(r[1] in ("PASS", "WARN", "FAIL") for r in res)
